#!/usr/bin/env python3
# coding: utf-8
"""Execute normal queued motion plus YOLO visual approach tasks on PuppyPi.

Run inside the PuppyPi ROS2 container after puppy_control.launch.py is up.
This script keeps the existing motion queue behavior, and adds a second queue
for tasks such as "walk to the bottle/person" using YOLO detections from PC.
"""

from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.parse
import urllib.request

import rclpy
from puppy_control_msgs.msg import Gait, Pose, Velocity
from puppy_control_msgs.srv import SetRunActionName
from rclpy.node import Node


DEFAULT_POSE = {
    "stance_x": 0.0,
    "stance_y": 0.0,
    "x_shift": -0.5,
    "height": -10.0,
    "roll": 0.0,
    "pitch": 0.0,
    "yaw": 0.0,
    "run_time": 500,
}

BEND_POSE = {
    "stance_x": 0.0,
    "stance_y": 0.0,
    "x_shift": 0.5,
    "height": -10.0,
    "roll": 0.0,
    "pitch": -0.35,
    "yaw": 0.0,
    "run_time": 500,
}

GAIT_CONFIG = {
    "overlap_time": 0.15,
    "swing_time": 0.15,
    "clearance_time": 0.0,
    "z_clearance": 3.0,
}

TARGET_STOP_AREA = {
    "person": 0.24,
    "red_object": 0.14,
    "bottle": 0.16,
    "cup": 0.16,
    "chair": 0.28,
}


class PuppyPiVisualMotionExecutor(Node):
    def __init__(self, velocity_topic):
        super().__init__("puppypi_visual_motion_executor")
        self.pose_pub = self.create_publisher(Pose, "/puppy_control/pose", 10)
        self.gait_pub = self.create_publisher(Gait, "/puppy_control/gait", 10)
        self.vel_pub = self.create_publisher(Velocity, velocity_topic, 10)
        self.action_group_client = self.create_client(SetRunActionName, "/puppy_control/runActionGroup")
        self.publish_default_pose_gait()

    def publish_default_pose_gait(self):
        self.publish_pose(DEFAULT_POSE)
        self.gait_pub.publish(Gait(**GAIT_CONFIG))
        time.sleep(0.2)

    def publish_pose(self, pose):
        self.pose_pub.publish(Pose(**pose))

    def bend_down(self, run_time_ms=500, settle_sec=0.6):
        pose = dict(BEND_POSE)
        pose["run_time"] = int(run_time_ms)
        self.publish_pose(pose)
        rclpy.spin_once(self, timeout_sec=0.0)
        time.sleep(max(0.0, settle_sec))

    def stand_pose(self, run_time_ms=500, settle_sec=0.3):
        pose = dict(DEFAULT_POSE)
        pose["run_time"] = int(run_time_ms)
        self.publish_pose(pose)
        rclpy.spin_once(self, timeout_sec=0.0)
        time.sleep(max(0.0, settle_sec))

    def publish_velocity(self, x, yaw):
        self.vel_pub.publish(Velocity(x=float(x), y=0.0, yaw_rate=float(yaw)))

    def stop(self, repeat=3):
        for _ in range(max(1, repeat)):
            self.publish_velocity(0.0, 0.0)
            rclpy.spin_once(self, timeout_sec=0.0)
            time.sleep(0.05)

    def subscriber_count(self):
        return self.count_subscribers(self.vel_pub.topic_name)

    def run_action_group(self, name, wait=True, timeout_sec=20.0):
        if not self.action_group_client.wait_for_service(timeout_sec=2.0):
            self.get_logger().error("/puppy_control/runActionGroup service unavailable")
            print("[ACTION_GROUP] service unavailable: /puppy_control/runActionGroup", flush=True)
            return False
        req = SetRunActionName.Request()
        req.name = str(name)
        req.wait = bool(wait)
        future = self.action_group_client.call_async(req)
        end_time = time.time() + timeout_sec
        while rclpy.ok() and time.time() < end_time:
            rclpy.spin_once(self, timeout_sec=0.05)
            if future.done():
                result = future.result()
                success = bool(result is None or getattr(result, "success", True))
                message = "" if result is None else str(getattr(result, "message", "") or "")
                print(
                    "[ACTION_GROUP] name=%s success=%s message=%s" % (name, int(success), message),
                    flush=True,
                )
                return success
        self.get_logger().error("runActionGroup timeout: %s" % name)
        print("[ACTION_GROUP] timeout: %s" % name, flush=True)
        return False


def clamp(value, lo, hi):
    return max(lo, min(hi, value))


def fetch_json(url, timeout_sec):
    with urllib.request.urlopen(url, timeout=timeout_sec) as resp:
        return json.loads(resp.read().decode("utf-8"))


def build_target_url(base_url, target_label):
    separator = "&" if "?" in base_url else "?"
    return base_url + separator + "target=" + urllib.parse.quote(str(target_label or ""))


def vision_url_for(target_label, args):
    label = str(target_label or "").lower()
    if label in {"red_object", "red", "红色物体", "红色小物体"} and args.red_vision_url:
        return args.red_vision_url
    if label == "person" and args.person_vision_url:
        return args.person_vision_url
    return args.vision_url


def fetch_next_action(url, timeout_sec):
    data = fetch_json(url, timeout_sec)
    if data.get("has_action"):
        return data.get("action", {})
    return None


def action_to_velocity(action, args):
    name = action.get("action", "idle")
    x = float(action.get("x", 0.0) or 0.0)
    yaw = float(action.get("yaw", 0.0) or 0.0)
    x = clamp(x, -abs(args.max_forward_speed), abs(args.max_forward_speed))
    yaw = clamp(yaw, -abs(args.max_yaw_rate), abs(args.max_yaw_rate))
    if name in ("idle", "hold", "stop"):
        return 0.0, 0.0
    return x, yaw


def execute_simple_action(node, action, args):
    duration = float(action.get("duration_sec", 0.0) or 0.0)
    duration = clamp(duration, 0.0, args.max_action_sec)
    x, yaw = action_to_velocity(action, args)
    name = action.get("action", "unknown")

    if args.debug:
        print(
            "[MOTION_EXEC] command={cmd} action={name} x={x:+.2f} yaw={yaw:+.3f} "
            "duration={duration:.2f}s text={text}".format(
                cmd=action.get("command_id"),
                name=name,
                x=x,
                yaw=yaw,
                duration=duration,
                text=action.get("source_text", ""),
            ),
            flush=True,
        )

    if args.dry_run:
        time.sleep(duration)
        return

    if duration <= 0.0 or name in ("idle", "hold", "stop"):
        node.stop(repeat=2)
        return

    interval = 1.0 / max(args.publish_hz, 1.0)
    end_time = time.time() + duration
    while rclpy.ok() and time.time() < end_time:
        node.publish_velocity(x, yaw)
        rclpy.spin_once(node, timeout_sec=0.0)
        time.sleep(interval)
    node.stop(repeat=2)
    if args.stop_gap_sec > 0:
        time.sleep(args.stop_gap_sec)


def stop_area_for(target_label, args):
    if is_red_label(target_label) and args.red_stop_area > 0:
        return args.red_stop_area
    if args.visual_stop_area > 0:
        return args.visual_stop_area
    return TARGET_STOP_AREA.get(str(target_label or "").lower(), args.default_visual_stop_area)


def is_red_label(target_label):
    return str(target_label or "").lower() in {"red_object", "red", "红色物体", "红色小物体"}


def red_or_generic(red_value, generic_value):
    return red_value if red_value and red_value > 0 else generic_value


def execute_visual_approach(node, action, args):
    target_label = str(action.get("target_label", "") or "bottle")
    target_alias = str(action.get("target_alias", "") or target_label)
    target_url = build_target_url(vision_url_for(target_label, args), target_label)
    stop_area = stop_area_for(target_label, args)
    start = time.time()
    last_seen = 0.0
    red_relocalized = False
    red_bent_near_target = False
    is_red_target = is_red_label(target_label)
    forward_speed = red_or_generic(args.red_forward_speed, args.visual_forward_speed) if is_red_target else args.visual_forward_speed
    yaw_rate = red_or_generic(args.red_yaw_rate, args.visual_yaw_rate) if is_red_target else args.visual_yaw_rate
    center_deadzone = red_or_generic(args.red_center_deadzone, args.center_deadzone) if is_red_target else args.center_deadzone
    forward_center_window = (
        red_or_generic(args.red_forward_center_window, args.forward_center_window)
        if is_red_target else args.forward_center_window
    )
    slow_area = red_or_generic(args.red_slow_area, args.slow_area) if is_red_target else args.slow_area
    near_speed_scale = (
        red_or_generic(args.red_near_speed_scale, args.near_speed_scale)
        if is_red_target else args.near_speed_scale
    )

    if args.debug:
        print(
            "[VISION_APPROACH] start command={cmd} target={target} stop_area={area:.3f} url={url}".format(
                cmd=action.get("command_id"),
                target=target_alias,
                area=stop_area,
                url=target_url,
            ),
            flush=True,
        )

    interval = 1.0 / max(args.publish_hz, 1.0)
    while rclpy.ok() and time.time() - start < args.max_visual_sec:
        try:
            state = fetch_json(target_url, args.fetch_timeout_sec)
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            if args.debug:
                print("[VISION_APPROACH] fetch vision failed:", exc, flush=True)
            node.stop(repeat=1)
            time.sleep(args.poll_sec)
            continue

        target = state.get("target")
        age_ms = state.get("age_ms")
        if not target or (age_ms is not None and float(age_ms) > args.max_vision_age_ms):
            if (
                is_red_target
                and last_seen
                and not red_relocalized
                and time.time() - last_seen >= args.red_relocalize_after_lost_sec
            ):
                print("[VISION_APPROACH] red target lost, bend down and relocalize", flush=True)
                node.stop(repeat=3)
                node.bend_down(args.bend_run_time_ms, args.bend_settle_sec)
                red_relocalized = True
                time.sleep(args.red_relocalize_wait_sec)
                continue
            if args.debug:
                print("[VISION_APPROACH] no fresh target, hold target=%s age=%s" % (target_label, age_ms), flush=True)
            node.stop(repeat=1)
            time.sleep(args.poll_sec)
            continue

        last_seen = time.time()
        cx = float(target.get("cx", 0.5) or 0.5)
        area = float(target.get("area", 0.0) or 0.0)
        score = float(target.get("score", 0.0) or 0.0)
        error = cx - 0.5

        if is_red_target and not red_bent_near_target and area >= args.red_bend_area:
            print(
                "[VISION_APPROACH] red target is near/low, bend down for final localization area=%.3f" % area,
                flush=True,
            )
            node.stop(repeat=3)
            node.bend_down(args.bend_run_time_ms, args.bend_settle_sec)
            red_bent_near_target = True
            time.sleep(args.red_relocalize_wait_sec)
            continue

        centered_for_arrival = abs(error) <= args.arrival_center_deadzone
        if area >= stop_area and centered_for_arrival:
            node.stop(repeat=4)
            print(
                "[VISION_APPROACH] arrived target={target} score={score:.3f} cx={cx:.3f} area={area:.3f}".format(
                    target=target_alias,
                    score=score,
                    cx=cx,
                    area=area,
                ),
                flush=True,
            )
            return True

        turn_scale = clamp(abs(error) / max(args.full_turn_error, 0.01), 0.0, 1.0)
        yaw = 0.0
        if abs(error) > center_deadzone:
            yaw = -yaw_rate * turn_scale if error > 0 else yaw_rate * turn_scale
            yaw = clamp(yaw, -abs(args.max_yaw_rate), abs(args.max_yaw_rate))

        x = 0.0
        if abs(error) <= forward_center_window:
            near_scale = near_speed_scale if area >= slow_area else 1.0
            x = forward_speed * near_scale
            x = clamp(x, 0.0, args.max_forward_speed)

        if args.debug:
            print(
                "[VISION_APPROACH] target={target} score={score:.3f} cx={cx:.3f} err={err:+.3f} "
                "area={area:.3f}/{stop:.3f} centered={centered} x={x:+.2f} yaw={yaw:+.3f}".format(
                    target=target_alias,
                    score=score,
                    cx=cx,
                    err=error,
                    area=area,
                    stop=stop_area,
                    centered=1 if centered_for_arrival else 0,
                    x=x,
                    yaw=yaw,
                ),
                flush=True,
            )

        if not args.dry_run:
            node.publish_velocity(x, yaw)
            rclpy.spin_once(node, timeout_sec=0.0)
        time.sleep(interval)

        if last_seen and time.time() - last_seen > args.lost_timeout_sec:
            node.stop(repeat=3)
            return False

    node.stop(repeat=4)
    print("[VISION_APPROACH] timeout target=%s" % target_alias, flush=True)
    return False


def align_red_target_for_grab(node, args):
    target_url = build_target_url(vision_url_for("red_object", args), "red_object")
    stable_frames = 0
    start = time.time()
    interval = 1.0 / max(args.publish_hz, 1.0)

    print(
        "[PICK_RED_ALIGN] start center_deadzone=%.3f stable_frames=%d"
        % (args.red_grab_center_deadzone, args.red_grab_stable_frames),
        flush=True,
    )

    while rclpy.ok() and time.time() - start < args.red_final_align_sec:
        try:
            state = fetch_json(target_url, args.fetch_timeout_sec)
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            if args.debug:
                print("[PICK_RED_ALIGN] fetch red vision failed:", exc, flush=True)
            node.stop(repeat=1)
            time.sleep(args.poll_sec)
            continue

        target = state.get("target")
        age_ms = state.get("age_ms")
        if not target or (age_ms is not None and float(age_ms) > args.max_vision_age_ms):
            print("[PICK_RED_ALIGN] no fresh red target age=%s" % age_ms, flush=True)
            stable_frames = 0
            node.stop(repeat=1)
            time.sleep(args.poll_sec)
            continue

        cx = float(target.get("cx", 0.5) or 0.5)
        area = float(target.get("area", 0.0) or 0.0)
        error = cx - 0.5
        centered = abs(error) <= args.red_grab_center_deadzone
        if centered:
            stable_frames += 1
            node.stop(repeat=1)
        else:
            stable_frames = 0
            turn_scale = clamp(abs(error) / max(args.red_grab_full_turn_error, 0.01), 0.25, 1.0)
            yaw = -args.red_grab_yaw_rate * turn_scale if error > 0 else args.red_grab_yaw_rate * turn_scale
            yaw = clamp(yaw, -abs(args.max_yaw_rate), abs(args.max_yaw_rate))
            if not args.dry_run:
                node.publish_velocity(0.0, yaw)
                rclpy.spin_once(node, timeout_sec=0.0)

        if args.debug:
            print(
                "[PICK_RED_ALIGN] cx={cx:.3f} err={err:+.3f} area={area:.3f} centered={centered} stable={stable}".format(
                    cx=cx,
                    err=error,
                    area=area,
                    centered=1 if centered else 0,
                    stable=stable_frames,
                ),
                flush=True,
            )

        if stable_frames >= args.red_grab_stable_frames:
            node.stop(repeat=4)
            print("[PICK_RED_ALIGN] aligned", flush=True)
            return True

        time.sleep(interval)

    node.stop(repeat=4)
    print("[PICK_RED_ALIGN] timeout", flush=True)
    return False


def execute_pick_red_object(node, action, args):
    if args.debug:
        print("[PICK_RED] start command=%s text=%s" % (action.get("command_id"), action.get("source_text", "")), flush=True)

    red_action = dict(action)
    red_action.update({"action": "vision_approach", "target_label": "red_object", "target_alias": "红色物体"})
    if not execute_visual_approach(node, red_action, args):
        print("[PICK_RED] failed before grab: red object not reached", flush=True)
        return

    node.stop(repeat=4)
    node.bend_down(args.bend_run_time_ms, args.bend_settle_sec)
    aligned = align_red_target_for_grab(node, args)
    if not aligned and not args.grab_even_if_align_fails:
        print("[PICK_RED] skip grab because final alignment failed", flush=True)
        node.stand_pose(args.stand_run_time_ms, args.stand_settle_sec)
        return
    time.sleep(args.pre_grab_pause_sec)
    print("[PICK_RED] running grab action group: %s" % args.grab_action, flush=True)
    grab_ok = True
    if not args.dry_run:
        grab_ok = node.run_action_group(args.grab_action, wait=True, timeout_sec=args.action_group_timeout_sec)
    if not grab_ok:
        print("[PICK_RED] grab action failed, stop pick flow", flush=True)
        node.stop(repeat=4)
        node.stand_pose(args.stand_run_time_ms, args.stand_settle_sec)
        return
    time.sleep(args.post_grab_pause_sec)
    node.stand_pose(args.stand_run_time_ms, args.stand_settle_sec)

    if action.get("return_to_person"):
        person_action = dict(action)
        person_action.update({"action": "vision_approach", "target_label": "person", "target_alias": "人"})
        reached_person = execute_visual_approach(node, person_action, args)
        if not reached_person and args.return_fallback_sec > 0:
            print("[PICK_RED] person not reached, fallback backward %.1fs" % args.return_fallback_sec, flush=True)
            fallback = {
                "action": "backward",
                "x": -abs(args.return_fallback_speed),
                "yaw": 0.0,
                "duration_sec": args.return_fallback_sec,
                "source_text": "fallback return after grab",
            }
            execute_simple_action(node, fallback, args)
    elif args.return_fallback_sec > 0:
        print("[PICK_RED] return_to_person disabled, fallback backward %.1fs" % args.return_fallback_sec, flush=True)
        fallback = {
            "action": "backward",
            "x": -abs(args.return_fallback_speed),
            "yaw": 0.0,
            "duration_sec": args.return_fallback_sec,
            "source_text": "fallback return after grab",
        }
        execute_simple_action(node, fallback, args)

    node.stop(repeat=4)
    time.sleep(args.pre_place_pause_sec)
    print("[PICK_RED] running place action group: %s" % args.place_action, flush=True)
    if not args.dry_run:
        node.run_action_group(args.place_action, wait=True, timeout_sec=args.action_group_timeout_sec)
    node.stop(repeat=4)
    print("[PICK_RED] done", flush=True)


def execute_action_group_action(node, action, args):
    action_group_name = str(action.get("action_group_name") or args.greeting_action or "").strip()
    if not action_group_name:
        print("[ACTION_GROUP_TASK] missing action_group_name", flush=True)
        node.stop(repeat=2)
        return

    if args.debug:
        print(
            "[ACTION_GROUP_TASK] command=%s group=%s text=%s"
            % (action.get("command_id"), action_group_name, action.get("source_text", "")),
            flush=True,
        )

    if args.dry_run:
        time.sleep(1.0)
        return

    node.stop(repeat=4)
    node.run_action_group(action_group_name, wait=True, timeout_sec=args.action_group_timeout_sec)
    node.stop(repeat=4)


def execute_action(node, action, args):
    if action.get("action") == "pick_red_object":
        execute_pick_red_object(node, action, args)
    elif action.get("action") == "action_group":
        execute_action_group_action(node, action, args)
    elif action.get("action") == "vision_approach":
        execute_visual_approach(node, action, args)
    else:
        execute_simple_action(node, action, args)


def build_parser():
    parser = argparse.ArgumentParser(description="PuppyPi motion + visual approach executor")
    parser.add_argument("--motion-url", default="http://192.168.0.187:8787/api/motion/next")
    parser.add_argument("--visual-task-url", default="http://192.168.0.187:8790/api/visual_motion/next")
    parser.add_argument("--vision-url", default="http://192.168.0.187:8890/latest_vision_state")
    parser.add_argument("--red-vision-url", default="http://192.168.0.187:8891/latest_vision_state")
    parser.add_argument("--person-vision-url", default="http://192.168.0.187:8890/latest_vision_state")
    parser.add_argument("--poll-sec", type=float, default=0.2)
    parser.add_argument("--fetch-timeout-sec", type=float, default=1.0)
    parser.add_argument("--publish-hz", type=float, default=10.0)
    parser.add_argument("--stop-gap-sec", type=float, default=0.15)
    parser.add_argument("--max-forward-speed", type=float, default=15.0)
    parser.add_argument("--max-yaw-rate", type=float, default=0.45)
    parser.add_argument("--max-action-sec", type=float, default=30.0)
    parser.add_argument("--visual-forward-speed", type=float, default=6.0)
    parser.add_argument("--visual-yaw-rate", type=float, default=0.25)
    parser.add_argument("--center-deadzone", type=float, default=0.08)
    parser.add_argument("--arrival-center-deadzone", type=float, default=0.16)
    parser.add_argument("--forward-center-window", type=float, default=0.18)
    parser.add_argument("--full-turn-error", type=float, default=0.35)
    parser.add_argument("--slow-area", type=float, default=0.10)
    parser.add_argument("--near-speed-scale", type=float, default=0.45)
    parser.add_argument("--visual-stop-area", type=float, default=0.0, help="Override target stop area; 0 uses per-label defaults")
    parser.add_argument("--default-visual-stop-area", type=float, default=0.16)
    parser.add_argument("--red-forward-speed", type=float, default=0.0, help="Red object approach speed; 0 inherits --visual-forward-speed")
    parser.add_argument("--red-yaw-rate", type=float, default=0.0, help="Red object approach yaw rate; 0 inherits --visual-yaw-rate")
    parser.add_argument("--red-stop-area", type=float, default=0.0, help="Red object stop area; 0 falls back to --visual-stop-area or default")
    parser.add_argument("--red-center-deadzone", type=float, default=0.0, help="Red object center deadzone; 0 inherits --center-deadzone")
    parser.add_argument("--red-forward-center-window", type=float, default=0.0, help="Red object forward window; 0 inherits --forward-center-window")
    parser.add_argument("--red-slow-area", type=float, default=0.0, help="Red object slow-down area; 0 inherits --slow-area")
    parser.add_argument("--red-near-speed-scale", type=float, default=0.0, help="Red object near speed scale; 0 inherits --near-speed-scale")
    parser.add_argument("--max-visual-sec", type=float, default=20.0)
    parser.add_argument("--max-vision-age-ms", type=float, default=1500.0)
    parser.add_argument("--lost-timeout-sec", type=float, default=2.0)
    parser.add_argument("--red-bend-area", type=float, default=0.055)
    parser.add_argument("--red-relocalize-after-lost-sec", type=float, default=0.35)
    parser.add_argument("--red-relocalize-wait-sec", type=float, default=0.25)
    parser.add_argument("--bend-run-time-ms", type=int, default=500)
    parser.add_argument("--bend-settle-sec", type=float, default=0.6)
    parser.add_argument("--stand-run-time-ms", type=int, default=500)
    parser.add_argument("--stand-settle-sec", type=float, default=0.3)
    parser.add_argument("--red-final-align-sec", type=float, default=5.0)
    parser.add_argument("--red-grab-center-deadzone", type=float, default=0.06)
    parser.add_argument("--red-grab-yaw-rate", type=float, default=0.12)
    parser.add_argument("--red-grab-full-turn-error", type=float, default=0.20)
    parser.add_argument("--red-grab-stable-frames", type=int, default=4)
    parser.add_argument("--grab-even-if-align-fails", type=int, default=0, choices=[0, 1])
    parser.add_argument("--grab-action", default="grab.d6a")
    parser.add_argument("--place-action", default="place.d6a")
    parser.add_argument("--greeting-action", default="wave.d6ac")
    parser.add_argument("--action-group-timeout-sec", type=float, default=20.0)
    parser.add_argument("--pre-grab-pause-sec", type=float, default=0.5)
    parser.add_argument("--post-grab-pause-sec", type=float, default=0.8)
    parser.add_argument("--pre-place-pause-sec", type=float, default=0.5)
    parser.add_argument("--return-fallback-sec", type=float, default=1.2)
    parser.add_argument("--return-fallback-speed", type=float, default=5.0)
    parser.add_argument("--velocity-topic", default="/puppy_control/velocity")
    parser.add_argument("--dry-run", type=int, default=0, choices=[0, 1])
    parser.add_argument("--debug", type=int, default=1, choices=[0, 1])
    return parser


def main():
    args = build_parser().parse_args()
    rclpy.init()
    node = PuppyPiVisualMotionExecutor(args.velocity_topic)
    try:
        print("[INFO] PuppyPi visual motion executor started", flush=True)
        print("[INFO] motion_url=%s" % args.motion_url, flush=True)
        print("[INFO] visual_task_url=%s" % args.visual_task_url, flush=True)
        print("[INFO] vision_url=%s" % args.vision_url, flush=True)
        print("[INFO] red_vision_url=%s" % args.red_vision_url, flush=True)
        print("[INFO] person_vision_url=%s" % args.person_vision_url, flush=True)
        print("[INFO] velocity subscribers:", node.subscriber_count(), flush=True)
        while rclpy.ok():
            action = None
            try:
                action = fetch_next_action(args.motion_url, args.fetch_timeout_sec)
                if action is None:
                    action = fetch_next_action(args.visual_task_url, args.fetch_timeout_sec)
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                if args.debug:
                    print("[WARN] fetch action failed:", exc, flush=True)
                node.stop(repeat=1)
                time.sleep(args.poll_sec)
                continue

            if not action:
                time.sleep(args.poll_sec)
                continue
            execute_action(node, action, args)

    except KeyboardInterrupt:
        print("\n[INFO] interrupted", flush=True)
    finally:
        node.stop()
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main()
