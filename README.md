# OpenMower Vision Dataset Logger

This is a first-pass implementation for collecting training data:

- mower-side Python service:
  - subscribes to an MQTT pose topic
  - captures a still image with `fswebcam`
  - uploads `{x, y, heading, image}` to the server

- server:
  - FastAPI API
  - SQLite database
  - image files stored on disk

## Server

```bash
cd server
docker compose up -d --build
curl http://localhost:8000/health
```

Or without Docker:

```bash
cd server
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
uvicorn app:app --host 0.0.0.0 --port 8000
```

## Mower client

```bash
sudo apt update
sudo apt install -y fswebcam python3-pip mosquitto-clients
cd mower_client
pip3 install -r requirements.txt
cp config.yaml config.local.yaml
nano config.local.yaml
python3 mower_capture_uploader.py --config config.local.yaml
```

Discover MQTT topics:

```bash
mosquitto_sub -h 127.0.0.1 -t '#' -v
```

Install as a service:

```bash
sudo mkdir -p /opt/openmower-vision-capture
sudo cp mower_capture_uploader.py config.local.yaml /opt/openmower-vision-capture/
sudo cp openmower-vision-capture.service /etc/systemd/system/
sudo mv /opt/openmower-vision-capture/config.local.yaml /opt/openmower-vision-capture/config.yaml
sudo systemctl daemon-reload
sudo systemctl enable --now openmower-vision-capture
journalctl -u openmower-vision-capture -f
```

## Important notes

- For training, collect images only when RTK/GPS pose is valid.
- Keep the camera rigidly mounted. Any change in camera pose invalidates the dataset unless you track it.
- Configure `pose_mapping` after inspecting actual OpenMower MQTT payloads.
- If OpenMower exposes ROS topics instead of suitable MQTT pose messages, use `rospy`/ROS bridge instead of MQTT but keep the same upload API.
