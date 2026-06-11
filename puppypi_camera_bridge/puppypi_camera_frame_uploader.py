#!/usr/bin/env python3
"""Capture PuppyPi camera frames and upload them to a PC receiver.

The preferred capture backend is OpenCV because it works with most USB/UVC
cameras. If OpenCV is unavailable, this script falls back to common Raspberry Pi
capture commands and uploads the captured JPEG file.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path


def now_ms() -> int:
    return int(time.time() * 1000)


def post_jpeg(url: str, data: bytes, timeout_sec: float) -> str:
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "image/jpeg",
            "Content-Length": str(len(data)),
        },
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        return resp.read().decode("utf-8", errors="replace")


def parse_camera_device(device: int | str) -> int | str:
    """OpenCV needs integer camera indexes, not the string "0"."""
    if isinstance(device, int):
        return device
    text = str(device).strip()
    if text.isdigit():
        return int(text)
    return text


class OpenCVCamera:
    def __init__(self, device: int | str, width: int, height: int, jpeg_quality: int):
        import cv2  # type: ignore

        self.cv2 = cv2
        device = parse_camera_device(device)
        self.cap = cv2.VideoCapture(device)
        if not self.cap.isOpened():
            raise RuntimeError(f"OpenCV cannot open camera: {device}")
        self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
        self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
        self.jpeg_quality = int(jpeg_quality)

    def capture_jpeg(self) -> bytes:
        ok, frame = self.cap.read()
        if not ok or frame is None:
            raise RuntimeError("OpenCV failed to read frame")
        ok, encoded = self.cv2.imencode(
            ".jpg",
            frame,
            [int(self.cv2.IMWRITE_JPEG_QUALITY), self.jpeg_quality],
        )
        if not ok:
            raise RuntimeError("OpenCV failed to encode JPEG")
        return encoded.tobytes()

    def close(self) -> None:
        self.cap.release()


class CommandCamera:
    def __init__(self, device: str, width: int, height: int):
        self.device = device
        self.width = width
        self.height = height
        self.temp_dir = tempfile.TemporaryDirectory(prefix="puppypi_camera_")
        self.image_path = Path(self.temp_dir.name) / "frame.jpg"

        self.command = self._select_command()
        if self.command is None:
            raise RuntimeError(
                "No camera backend found. Install python3-opencv, fswebcam, or libcamera-apps."
            )

    def _select_command(self) -> list[str] | None:
        if shutil.which("libcamera-still"):
            return [
                "libcamera-still",
                "-n",
                "--width",
                str(self.width),
                "--height",
                str(self.height),
                "-o",
                str(self.image_path),
                "--timeout",
                "1",
            ]
        if shutil.which("fswebcam"):
            return [
                "fswebcam",
                "-d",
                self.device,
                "-r",
                f"{self.width}x{self.height}",
                "--no-banner",
                str(self.image_path),
            ]
        if shutil.which("raspistill"):
            return [
                "raspistill",
                "-w",
                str(self.width),
                "-h",
                str(self.height),
                "-o",
                str(self.image_path),
                "-t",
                "1",
            ]
        return None

    def capture_jpeg(self) -> bytes:
        assert self.command is not None
        proc = subprocess.run(
            self.command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"capture command failed: {err}")
        return self.image_path.read_bytes()

    def close(self) -> None:
        self.temp_dir.cleanup()


def build_camera(args: argparse.Namespace):
    if args.backend in {"auto", "opencv"}:
        try:
            print("[PUPPYPI_CAMERA] trying OpenCV backend", flush=True)
            return OpenCVCamera(args.input_device, args.width, args.height, args.jpeg_quality)
        except Exception as exc:
            if args.backend == "opencv":
                raise
            print(f"[PUPPYPI_CAMERA] OpenCV unavailable: {exc}", flush=True)

    print("[PUPPYPI_CAMERA] trying command capture backend", flush=True)
    return CommandCamera(args.command_device, args.width, args.height)


def main() -> None:
    parser = argparse.ArgumentParser(description="Upload PuppyPi camera frames to PC")
    parser.add_argument("--pc-url", required=True, help="Example: http://PC_IP:8877/frame")
    parser.add_argument("--input-device", default=0, help="OpenCV device index or path")
    parser.add_argument("--command-device", default="/dev/video0", help="Device for fswebcam")
    parser.add_argument("--backend", choices=["auto", "opencv", "command"], default="auto")
    parser.add_argument("--width", type=int, default=640)
    parser.add_argument("--height", type=int, default=480)
    parser.add_argument("--fps", type=float, default=2.0)
    parser.add_argument("--jpeg-quality", type=int, default=75)
    parser.add_argument("--timeout-sec", type=float, default=5.0)
    parser.add_argument("--max-frames", type=int, default=0, help="0 means run forever")
    parser.add_argument("--debug", type=int, choices=[0, 1], default=1)
    args = parser.parse_args()

    if args.fps <= 0:
        raise ValueError("--fps must be > 0")

    upload_url = args.pc_url
    sep = "&" if "?" in upload_url else "?"
    upload_url = f"{upload_url}{sep}filename=puppypi_camera.jpg"

    print("[PUPPYPI_CAMERA] uploader started")
    print(f"[PUPPYPI_CAMERA] target={upload_url}")
    print(f"[PUPPYPI_CAMERA] size={args.width}x{args.height} fps={args.fps}")

    camera = build_camera(args)
    interval = 1.0 / args.fps
    frame_id = 0
    sent_bytes = 0
    stat_t0 = time.time()

    try:
        while True:
            loop_t0 = time.time()
            frame_id += 1
            jpeg = camera.capture_jpeg()
            response = post_jpeg(upload_url, jpeg, args.timeout_sec)
            sent_bytes += len(jpeg)

            if args.debug:
                print(
                    f"[PUPPYPI_CAMERA] frame={frame_id} bytes={len(jpeg)} response={response[:120]}",
                    flush=True,
                )

            elapsed = time.time() - stat_t0
            if elapsed >= 5.0:
                mbps = sent_bytes * 8 / elapsed / 1_000_000
                print(f"[PUPPYPI_CAMERA] stat fps={frame_id / elapsed:.2f} mbps={mbps:.2f}")

            if args.max_frames and frame_id >= args.max_frames:
                break

            sleep_sec = interval - (time.time() - loop_t0)
            if sleep_sec > 0:
                time.sleep(sleep_sec)
    except KeyboardInterrupt:
        print("\n[PUPPYPI_CAMERA] stopped by user")
    finally:
        camera.close()


if __name__ == "__main__":
    main()
