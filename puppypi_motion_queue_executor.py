#!/usr/bin/env python3
# coding: utf-8
"""Execute motion actions queued by the PC realtime VLM server.

Run this inside the PuppyPi ROS2 container after puppy_control.launch.py is up.
The PC server converts natural-language text into a queue of small actions; this
script polls that queue and publishes /puppy_control/velocity.
"""

import argparse
import json
import time
import urllib.error
import urllib.request

import rclpy
from puppy_control_msgs.msg import Gait, Pose, Velocity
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

GAIT_CONFIG = {
    "overlap_time": 0.15,
    "swing_time": 0.15,
    "clearance_time": 0.0,
    "z_clearance": 3.0,
}


class PuppyPiMotionExecutor(Node):
    def __init__(self, velocity_topic):
        super().__init__("puppypi_motion_queue_executor")
        self.pose_pub = self.create_publisher(Pose, "/puppy_control/pose", 10)
        self.gait_pub = self.create_publisher(Gait, "/puppy_control/gait", 10)
        self.vel_pub = self.create_publisher(Velocity, velocity_topic, 10)
        self.publish_default_pose_gait()

    def publish_default_pose_gait(self):
        self.pose_pub.publish(Pose(**DEFAULT_POSE))
        self.gait_pub.publish(Gait(**GAIT_CONFIG))
        time.sleep(0.2)

    def publish_velocity(self, x, yaw):
        self.vel_pub.publish(Velocity(x=float(x), y=0.0, yaw_rate=float(yaw)))

    def stop(self, repeat=3):
        for _ in range(max(1, repeat)):
            self.publish_velocity(0.0, 0.0)
            rclpy.spin_once(self, timeout_sec=0.0)
            time.sleep(0.05)

    def subscriber_count(self):
        return self.count_subscribers(self.vel_pub.topic_name)


def clamp(value, lo, hi):
    return max(lo, min(hi, value))


def fetch_json(url, timeout_sec):
    with urllib.request.urlopen(url, timeout=timeout_sec) as resp:
        return json.loads(resp.read().decode("utf-8"))


def action_to_velocity(action, args):
    name = action.get("action", "idle")
    x = float(action.get("x", 0.0) or 0.0)
    yaw = float(action.get("yaw", 0.0) or 0.0)
    x = clamp(x, -abs(args.max_forward_speed), abs(args.max_forward_speed))
    yaw = clamp(yaw, -abs(args.max_yaw_rate), abs(args.max_yaw_rate))
    if name in ("idle", "hold", "stop"):
        return 0.0, 0.0
    return x, yaw


def execute_action(node, action, args):
    duration = float(action.get("duration_sec", 0.0) or 0.0)
    duration = clamp(duration, 0.0, args.max_action_sec)
    x, yaw = action_to_velocity(action, args)
    name = action.get("action", "unknown")

    if args.debug:
        print(
            "[MOTION_EXEC] command={cmd} index={idx} action={name} x={x:+.2f} yaw={yaw:+.3f} "
            "duration={duration:.2f}s text={text}".format(
                cmd=action.get("command_id"),
                idx=action.get("index"),
                name=name,
                x=x,
                yaw=yaw,
                duration=duration,
                text=action.get("source_text", ""),
            )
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


def build_parser():
    parser = argparse.ArgumentParser(description="PuppyPi queued motion executor")
    parser.add_argument("--pc-url", default="http://192.168.0.187:8787/api/motion/next")
    parser.add_argument("--poll-sec", type=float, default=0.2)
    parser.add_argument("--fetch-timeout-sec", type=float, default=1.0)
    parser.add_argument("--publish-hz", type=float, default=10.0)
    parser.add_argument("--stop-gap-sec", type=float, default=0.15)
    parser.add_argument("--max-forward-speed", type=float, default=15.0)
    parser.add_argument("--max-yaw-rate", type=float, default=0.45)
    parser.add_argument("--max-action-sec", type=float, default=30.0)
    parser.add_argument("--velocity-topic", default="/puppy_control/velocity")
    parser.add_argument("--dry-run", type=int, default=0, choices=[0, 1])
    parser.add_argument("--debug", type=int, default=1, choices=[0, 1])
    return parser


def main():
    args = build_parser().parse_args()
    rclpy.init()
    node = PuppyPiMotionExecutor(args.velocity_topic)
    try:
        print("[INFO] PuppyPi motion queue executor started")
        print("[INFO] pc_url=%s dry_run=%s" % (args.pc_url, args.dry_run))
        print("[INFO] velocity subscribers:", node.subscriber_count())
        while rclpy.ok():
            try:
                data = fetch_json(args.pc_url, args.fetch_timeout_sec)
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                if args.debug:
                    print("[WARN] fetch motion action failed:", exc)
                node.stop(repeat=1)
                time.sleep(args.poll_sec)
                continue

            if not data.get("has_action"):
                time.sleep(args.poll_sec)
                continue
            execute_action(node, data.get("action", {}), args)

    except KeyboardInterrupt:
        print("\n[INFO] interrupted")
    finally:
        node.stop()
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main()
