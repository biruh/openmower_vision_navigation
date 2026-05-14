#!/usr/bin/env python3
"""
Mower-side data collector:
- subscribes to MQTT pose/location messages from OpenMower
- captures still images from a USB camera using fswebcam
- uploads image + pose JSON to a remote collection server

Run:
  python3 mower_capture_uploader.py --config config.yaml
"""

import argparse
import json
import logging
import os
import queue
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

import paho.mqtt.client as mqtt
import requests
import yaml


@dataclass
class LatestPose:
    lock: threading.Lock = field(default_factory=threading.Lock)
    pose: Optional[Dict[str, Any]] = None
    last_seen: float = 0.0

    def update(self, pose: Dict[str, Any]) -> None:
        with self.lock:
            self.pose = pose
            self.last_seen = time.time()

    def get(self) -> tuple[Optional[Dict[str, Any]], float]:
        with self.lock:
            return self.pose, self.last_seen


def extract_by_path(data: Dict[str, Any], path: str) -> Any:
    cur: Any = data
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


def parse_pose(payload: bytes, mapping: Dict[str, str]) -> Optional[Dict[str, Any]]:
    """
    Expects JSON MQTT payload by default. Configure paths in YAML, e.g.
      x: pose.x
      y: pose.y
      heading: pose.heading
      gps_ok: status.gps_ok
    """
    try:
        data = json.loads(payload.decode("utf-8"))
    except Exception:
        logging.warning("Ignoring non-JSON MQTT payload: %r", payload[:200])
        return None

    pose = {}
    for out_key, in_path in mapping.items():
        value = extract_by_path(data, in_path)
        pose[out_key] = value

    if pose.get("x") is None or pose.get("y") is None or pose.get("heading") is None:
        logging.warning("Pose missing x/y/heading after mapping. Payload=%s mapped=%s", data, pose)
        return None

    try:
        pose["x"] = float(pose["x"])
        pose["y"] = float(pose["y"])
        pose["heading"] = float(pose["heading"])
    except Exception:
        logging.warning("Pose x/y/heading not numeric: %s", pose)
        return None

    return pose


def capture_image_fswebcam(device: str, resolution: str, skip_frames: int, output_dir: Path) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    img_path = output_dir / f"openmower_{int(time.time() * 1000)}.jpg"
    cmd = [
        "fswebcam",
        "-d", device,
        "-r", resolution,
        "--jpeg", "90",
        "-S", str(skip_frames),
        "--no-banner",
        str(img_path),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return img_path


def upload_sample(server_url: str, mower_id: str, pose: Dict[str, Any], image_path: Path, timeout_s: int) -> bool:
    metadata = {
        "mower_id": mower_id,
        "timestamp_unix": time.time(),
        "pose": pose,
    }

    with image_path.open("rb") as f:
        files = {"image": (image_path.name, f, "image/jpeg")}
        data = {"metadata": json.dumps(metadata)}
        r = requests.post(f"{server_url.rstrip('/')}/samples", data=data, files=files, timeout=timeout_s)

    if 200 <= r.status_code < 300:
        logging.info("Uploaded %s pose=%s", image_path.name, pose)
        return True

    logging.error("Upload failed status=%s body=%s", r.status_code, r.text[:500])
    return False


def mqtt_thread(cfg: Dict[str, Any], latest_pose: LatestPose) -> None:
    mqtt_cfg = cfg["mqtt"]
    mapping = cfg["pose_mapping"]

    def on_connect(client, userdata, flags, rc, properties=None):
        if rc == 0:
            logging.info("Connected to MQTT broker")
            client.subscribe(mqtt_cfg["pose_topic"])
            logging.info("Subscribed to %s", mqtt_cfg["pose_topic"])
        else:
            logging.error("MQTT connect failed rc=%s", rc)

    def on_message(client, userdata, msg):
        pose = parse_pose(msg.payload, mapping)
        if pose:
            latest_pose.update(pose)

    client = mqtt.Client()
    if mqtt_cfg.get("username"):
        client.username_pw_set(mqtt_cfg["username"], mqtt_cfg.get("password"))

    client.on_connect = on_connect
    client.on_message = on_message
    client.connect(mqtt_cfg["host"], int(mqtt_cfg.get("port", 1883)), keepalive=30)
    client.loop_forever()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config.yaml")
    args = parser.parse_args()

    cfg = yaml.safe_load(Path(args.config).read_text())

    logging.basicConfig(
        level=getattr(logging, cfg.get("log_level", "INFO")),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    latest_pose = LatestPose()
    t = threading.Thread(target=mqtt_thread, args=(cfg, latest_pose), daemon=True)
    t.start()

    capture_cfg = cfg["capture"]
    upload_cfg = cfg["upload"]
    output_dir = Path(capture_cfg.get("temp_dir", "/tmp/openmower_vision_samples"))

    logging.info("Starting capture loop")
    while True:
        time.sleep(float(capture_cfg["interval_seconds"]))

        pose, last_seen = latest_pose.get()
        if not pose:
            logging.info("No pose received yet; skipping capture")
            continue

        max_pose_age = float(capture_cfg.get("max_pose_age_seconds", 2.0))
        if time.time() - last_seen > max_pose_age:
            logging.info("Latest pose is stale; skipping capture")
            continue

        # Training data should be collected only when normal GPS/RTK is valid.
        gps_ok_field = capture_cfg.get("gps_ok_field", "gps_ok")
        gps_ok_required = bool(capture_cfg.get("require_gps_ok", True))
        if gps_ok_required and gps_ok_field in pose and not bool(pose[gps_ok_field]):
            logging.info("GPS not OK in pose; skipping training capture")
            continue

        try:
            img = capture_image_fswebcam(
                device=capture_cfg.get("device", "/dev/video0"),
                resolution=capture_cfg.get("resolution", "1280x720"),
                skip_frames=int(capture_cfg.get("skip_frames", 5)),
                output_dir=output_dir,
            )
            ok = upload_sample(
                server_url=upload_cfg["server_url"],
                mower_id=upload_cfg.get("mower_id", "openmower-1"),
                pose=pose,
                image_path=img,
                timeout_s=int(upload_cfg.get("timeout_seconds", 15)),
            )
            if ok and capture_cfg.get("delete_after_upload", True):
                img.unlink(missing_ok=True)
        except subprocess.CalledProcessError as e:
            logging.error("fswebcam failed: %s", e.stderr.decode("utf-8", errors="ignore")[:1000])
        except Exception:
            logging.exception("Capture/upload loop failed")


if __name__ == "__main__":
    main()
