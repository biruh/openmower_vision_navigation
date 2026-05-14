#!/usr/bin/env python3
"""
Small FastAPI server for OpenMower vision pose dataset collection.

Run:
  uvicorn app:app --host 0.0.0.0 --port 8000

POST /samples with multipart:
  metadata: JSON string with mower_id, timestamp_unix, pose
  image: JPEG file
"""

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import create_engine, text

DATA_DIR = Path(os.environ.get("DATA_DIR", "./data"))
IMAGE_DIR = DATA_DIR / "images"
DB_PATH = DATA_DIR / "samples.sqlite3"

DATA_DIR.mkdir(parents=True, exist_ok=True)
IMAGE_DIR.mkdir(parents=True, exist_ok=True)

engine = create_engine(f"sqlite:///{DB_PATH}", future=True)

app = FastAPI(title="OpenMower Vision Dataset Collector")


def init_db() -> None:
    with engine.begin() as conn:
        conn.execute(text("""
        CREATE TABLE IF NOT EXISTS samples (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            mower_id TEXT NOT NULL,
            received_unix REAL NOT NULL,
            captured_unix REAL,
            x REAL NOT NULL,
            y REAL NOT NULL,
            heading REAL NOT NULL,
            gps_ok INTEGER,
            image_path TEXT NOT NULL,
            image_sha256 TEXT NOT NULL,
            raw_metadata TEXT NOT NULL
        )
        """))
        conn.execute(text("CREATE INDEX IF NOT EXISTS idx_samples_mower_time ON samples(mower_id, captured_unix)"))


init_db()


@app.get("/health")
def health():
    return {"ok": True}


@app.post("/samples")
async def create_sample(metadata: str = Form(...), image: UploadFile = File(...)):
    try:
        meta = json.loads(metadata)
        pose = meta["pose"]
        mower_id = str(meta.get("mower_id", "unknown"))
        captured_unix = float(meta.get("timestamp_unix", time.time()))
        x = float(pose["x"])
        y = float(pose["y"])
        heading = float(pose["heading"])
        gps_ok = pose.get("gps_ok", None)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad metadata: {e}")

    content = await image.read()
    if not content:
        raise HTTPException(status_code=400, detail="Empty image")

    digest = hashlib.sha256(content).hexdigest()
    safe_name = f"{mower_id}_{int(captured_unix * 1000)}_{digest[:12]}.jpg"
    out_path = IMAGE_DIR / safe_name
    out_path.write_bytes(content)

    with engine.begin() as conn:
        result = conn.execute(
            text("""
            INSERT INTO samples
              (mower_id, received_unix, captured_unix, x, y, heading, gps_ok, image_path, image_sha256, raw_metadata)
            VALUES
              (:mower_id, :received_unix, :captured_unix, :x, :y, :heading, :gps_ok, :image_path, :image_sha256, :raw_metadata)
            """),
            {
                "mower_id": mower_id,
                "received_unix": time.time(),
                "captured_unix": captured_unix,
                "x": x,
                "y": y,
                "heading": heading,
                "gps_ok": None if gps_ok is None else int(bool(gps_ok)),
                "image_path": str(out_path),
                "image_sha256": digest,
                "raw_metadata": json.dumps(meta, sort_keys=True),
            },
        )
        sample_id = result.lastrowid

    return {"ok": True, "id": sample_id, "image": str(out_path)}


@app.get("/samples")
def list_samples(limit: int = 50, mower_id: Optional[str] = None):
    limit = max(1, min(limit, 500))
    where = ""
    params = {"limit": limit}
    if mower_id:
        where = "WHERE mower_id = :mower_id"
        params["mower_id"] = mower_id

    with engine.begin() as conn:
        rows = conn.execute(
            text(f"""
            SELECT id, mower_id, received_unix, captured_unix, x, y, heading, gps_ok, image_path, image_sha256
            FROM samples
            {where}
            ORDER BY id DESC
            LIMIT :limit
            """),
            params,
        ).mappings().all()

    return {"samples": [dict(r) for r in rows]}


@app.get("/samples/{sample_id}/image")
def get_image(sample_id: int):
    with engine.begin() as conn:
        row = conn.execute(
            text("SELECT image_path FROM samples WHERE id = :id"),
            {"id": sample_id},
        ).mappings().first()

    if not row:
        raise HTTPException(status_code=404, detail="Sample not found")

    path = Path(row["image_path"])
    if not path.exists():
        raise HTTPException(status_code=404, detail="Image file missing")

    return FileResponse(path)
