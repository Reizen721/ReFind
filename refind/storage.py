"""SQLite index and immutable JPEG evidence, scoped to a single input mode."""

from contextlib import contextmanager
from datetime import datetime, timezone
from io import BytesIO
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from uuid import uuid4

import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

from .geometry import default_calibration, validate_calibration


MAX_ITEMS = 5
MAX_PHOTOS = 5
MAX_PHOTO_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 16_000_000
ZONES = {"left", "center", "right"}


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _text(value, field, length, *, empty=False):
    if not isinstance(value, str):
        raise ValueError(f"{field}格式错误")
    value = value.strip()
    if len(value) > length or (not value and not empty):
        raise ValueError(f"{field}长度应为 {0 if empty else 1} 至 {length} 个字符")
    return value


def _utc(value):
    if not isinstance(value, str):
        raise ValueError("拍摄时间需要带时区的 ISO 时间")
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.utcoffset() is None:
        raise ValueError("拍摄时间缺少时区")
    return stamp.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _jpeg(image, *, reference=False):
    if reference:
        image.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
    stream = BytesIO()
    image.convert("RGB").save(stream, format="JPEG", quality=91)
    return stream.getvalue()


def _reference(data):
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_PHOTO_BYTES:
        raise ValueError("每张参考图应在 8 MiB 以内")
    try:
        with Image.open(BytesIO(data)) as image:
            if image.width * image.height > MAX_PIXELS:
                raise ValueError("参考图超过 1600 万像素")
            return _jpeg(ImageOps.exif_transpose(image), reference=True)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError("参考图无法解码") from exc


def _frame_jpeg(image):
    if (not isinstance(image, np.ndarray) or image.dtype != np.uint8
            or image.ndim != 3 or image.shape[2] != 3
            or not 0 < image.shape[0] * image.shape[1] <= MAX_PIXELS):
        raise ValueError("关键帧应为有效的 uint8 BGR 图像")
    return _jpeg(Image.fromarray(image[:, :, ::-1]))


SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, aliases TEXT NOT NULL,
    description TEXT NOT NULL, photos TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS calibration (
    version INTEGER PRIMARY KEY, settings TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS frames (
    id TEXT PRIMARY KEY, run_id TEXT NOT NULL, frame_id INTEGER NOT NULL,
    source TEXT NOT NULL, captured_at TEXT NOT NULL, scene_version INTEGER NOT NULL,
    calibration_version INTEGER NOT NULL REFERENCES calibration(version),
    picture TEXT NOT NULL UNIQUE, latency_ms REAL NOT NULL,
    UNIQUE(run_id, source, frame_id, scene_version, calibration_version)
);
CREATE TABLE IF NOT EXISTS observations (
    frame TEXT NOT NULL REFERENCES frames(id), item_id TEXT NOT NULL REFERENCES items(id),
    status TEXT NOT NULL, zone TEXT, reason TEXT NOT NULL,
    PRIMARY KEY (frame,item_id)
);
CREATE INDEX IF NOT EXISTS recent_frames ON frames(captured_at DESC);
CREATE INDEX IF NOT EXISTS item_observations ON observations(item_id, status);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL
);
"""


class Store:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.images = self.root / "images"
        self.db_path = self.root / "refind.sqlite3"
        self.run_id = uuid4().hex
        for name in ("references", "evidence"):
            (self.images / name).mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            initial = {**default_calibration(), "version": 1}
            db.execute("INSERT OR IGNORE INTO calibration VALUES (?, ?, ?)",
                       (1, _json(initial), datetime.now(timezone.utc).isoformat()))

    @contextmanager
    def _db(self, write=False):
        db = sqlite3.connect(self.db_path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @contextmanager
    def _writing(self):
        """Index and publish together. No partially encoded JPEG is ever served."""
        created = []
        try:
            with self._db(write=True) as db:
                yield db, created
        except BaseException:
            for path in created:
                path.unlink(missing_ok=True)
            raise

    def _publish(self, subfolder, data, created):
        rel = f"{subfolder}/{uuid4().hex}.jpg"
        dest = self.images / rel
        # The staging location is on the same volume, outside the static mount.
        with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as temp:
            stage = Path(temp.name)
            try:
                temp.write(data)
                temp.flush()
                os.fsync(temp.fileno())
            except BaseException:
                temp.close()
                stage.unlink(missing_ok=True)
                raise
        try:
            os.replace(stage, dest)
        finally:
            stage.unlink(missing_ok=True)
        created.append(dest)
        return rel

    def photo_url(self, path):
        rel = Path(path).resolve().relative_to(self.images)
        return "/media/" + rel.as_posix()

    def _item(self, row):
        return {"id": row["id"], "name": row["name"], "aliases": json.loads(row["aliases"]),
                "description": row["description"],
                "photos": [str(self.images / p) for p in json.loads(row["photos"])]}

    def items(self):
        with self._db() as db:
            return [self._item(r) for r in db.execute("SELECT * FROM items ORDER BY rowid")]

    def add_item(self, item):
        """Import trusted local reference paths; file uploads use save_item()."""
        paths = item["photos"]
        if not isinstance(paths, (tuple, list)) or not 1 <= len(paths) <= MAX_PHOTOS:
            raise ValueError("每件物品请提供 1 至 5 张参考图")
        raw = []
        for path in paths:
            with Path(path).open("rb") as stream:
                raw.append(stream.read(MAX_PHOTO_BYTES + 1))
        return self._save_item(item["id"], item["name"], item.get("aliases", []),
                               item.get("description", ""), raw)

    def save_item(self, name, aliases, description, photos):
        return self._save_item(uuid4().hex, name, aliases, description, photos)

    def _save_item(self, item_id, name, aliases, description, photos):
        if not isinstance(item_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", item_id):
            raise ValueError("物品 ID 只能使用字母、数字、下划线或短横线")
        name = _text(name, "名称", 100)
        description = _text(description, "描述", 800, empty=True)
        if not isinstance(aliases, (list, tuple)) or len(aliases) > 16:
            raise ValueError("每件物品最多支持 16 个别名")
        aliases = list(dict.fromkeys(_text(a, "别名", 100) for a in aliases))
        if not isinstance(photos, (list, tuple)) or not 1 <= len(photos) <= MAX_PHOTOS:
            raise ValueError("每件物品请提供 1 至 5 张参考图")
        images = [_reference(p) for p in photos]
        with self._writing() as (db, created):
            if db.execute("SELECT 1 FROM items WHERE id=?", (item_id,)).fetchone():
                raise ValueError("此物品 ID 已登记")
            if db.execute("SELECT COUNT(*) FROM items").fetchone()[0] >= MAX_ITEMS:
                raise ValueError("这张桌面的五个物品名额已满")
            rels = [self._publish("references", raw, created) for raw in images]
            db.execute("INSERT INTO items VALUES (?, ?, ?, ?, ?)",
                       (item_id, name, _json(aliases), description, _json(rels)))
            row = db.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
        return self._item(row)

    @staticmethod
    def _cal(db):
        row = db.execute("SELECT settings FROM calibration ORDER BY version DESC LIMIT 1").fetchone()
        return json.loads(row[0])

    def calibration(self):
        with self._db() as db:
            return self._cal(db)

    def set_calibration(self, cal):
        if not isinstance(cal, dict):
            raise ValueError("标定格式错误")
        with self._db(write=True) as db:
            current = self._cal(db)
            # Read-modify-write forms can submit the version they were edited against.
            if "version" in cal and cal["version"] != current["version"]:
                raise ValueError("标定已更新，请重新载入")
            merged = {**current, **cal}
            if isinstance(cal.get("angles"), dict):
                merged["angles"] = {**current["angles"], **cal["angles"]}
            merged = validate_calibration(merged)
            merged["version"] = current["version"] + 1
            db.execute("INSERT INTO calibration VALUES (?, ?, ?)",
                       (merged["version"], _json(merged), datetime.now(timezone.utc).isoformat()))
        return merged

    @staticmethod
    def _observations(rows):
        result = []
        ids = set()
        for row in rows:
            item_id = _text(row["item_id"], "物品 ID", 80)
            status, zone = row["status"], row.get("zone")
            if item_id in ids or status not in ("visible", "uncertain", "absent"):
                raise ValueError("重复或无效的物品观察")
            if (status == "visible" and zone not in ZONES
                    or status == "absent" and zone is not None
                    or zone is not None and zone not in ZONES):
                raise ValueError("观察区域与可见状态不一致")
            ids.add(item_id)
            result.append({"item_id": item_id, "status": status, "zone": zone,
                           "reason": _text(row.get("reason") or "", "观察说明", 1000, empty=True)})
        return result

    def _evidence(self, db, row):
        evidence = dict(row)
        evidence["evidence_url"] = "/media/" + evidence.pop("picture")
        records = db.execute(
            "SELECT item_id, status, zone, reason FROM observations WHERE frame=? ORDER BY rowid",
            (row["id"],))
        evidence["observations"] = [dict(r) for r in records]
        return evidence

    def commit(self, image, meta, observations, latency_ms):
        observations = self._observations(observations)
        captured = _utc(meta["captured_at"])
        source = _text(meta["source"], "图像来源", 200)
        latency_ms = float(latency_ms)
        if not math.isfinite(latency_ms) or latency_ms < 0:
            raise ValueError("识别耗时无效")
        for key in ("frame_id", "scene_version", "calibration_version"):
            if type(meta.get(key)) is not int or meta[key] < 0:
                raise ValueError(f"无效的 {key}")
        identity = (self.run_id, source, meta["frame_id"], meta["scene_version"], meta["calibration_version"])
        data = _frame_jpeg(image)
        with self._writing() as (db, created):
            if self._cal(db)["version"] != meta["calibration_version"]:
                raise ValueError("拍摄时的标定版本已经失效")
            existing = db.execute(
                "SELECT * FROM frames WHERE run_id=? AND source=? AND frame_id=? "
                "AND scene_version=? AND calibration_version=?", identity).fetchone()
            if existing is not None:
                frame = self._evidence(db, existing)
                if (frame["captured_at"] != captured or frame["observations"] != observations
                        or (self.images / existing["picture"]).read_bytes() != data):
                    raise ValueError("帧编号与已保存的证据冲突")
                return frame
            registered = {r[0] for r in db.execute("SELECT id FROM items")}
            if any(r["item_id"] not in registered for r in observations):
                raise ValueError("观察包含未登记的物品")
            rel = self._publish("evidence", data, created)
            evidence_id = uuid4().hex
            db.execute(
                "INSERT INTO frames (id,run_id,source,frame_id,scene_version,calibration_version,"
                "captured_at,picture,latency_ms) VALUES (?,?,?,?,?,?,?,?,?)",
                (evidence_id, *identity, captured, rel, latency_ms))
            db.executemany(
                "INSERT INTO observations VALUES (?, ?, ?, ?, ?)",
                [(evidence_id, r["item_id"], r["status"], r["zone"], r["reason"]) for r in observations])
            row = db.execute("SELECT * FROM frames WHERE id=?", (evidence_id,)).fetchone()
            return self._evidence(db, row)

    def last_seen(self, item_id):
        with self._db() as db:
            row = db.execute(
                "SELECT f.*, o.item_id, o.zone, o.status FROM frames f "
                "JOIN observations o ON o.frame=f.id WHERE o.item_id=? AND o.status='visible' "
                "ORDER BY f.captured_at DESC, f.rowid DESC LIMIT 1", (item_id,)).fetchone()
            return self._evidence(db, row) if row is not None else None

    def timeline(self, limit=30):
        limit = min(100, max(0, int(limit)))
        with self._db() as db:
            rows = db.execute("SELECT * FROM frames ORDER BY captured_at DESC, rowid DESC LIMIT ?", (limit,))
            return [self._evidence(db, row) for row in rows]

    def record_event(self, kind, detail):
        with self._db(write=True) as db:
            db.execute("INSERT INTO events(created_at,kind,detail) VALUES (?,?,?)",
                       (datetime.now(timezone.utc).isoformat(), _text(kind, "事件名", 80), _json(detail)))
