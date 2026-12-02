"""Ingatan modul antar-sesi (kontrak v1.1): status dari `suspend()` disimpan per kamera dan
diberikan ke `resume()` saat kamera live dijalankan lagi.

Satu berkas JSON per kamera di APP_DIR/module_state/. Berkas dipakai sekali (dihapus saat
dimuat) dan hanya untuk modul + versi yang sama; status lebih tua dari MAX_AGE_S dibuang.
Isinya tidak memuat citra (aturan kontrak), tetapi bisa memuat vektor ciri Re-ID — tetap lokal.
"""
from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path

from aio_cctv.core.paths import APP_DIR

log = logging.getLogger(__name__)

STATE_DIR = APP_DIR / "module_state"
MAX_AGE_S = 7 * 24 * 3600


def _path(cam_id: str, base: Path | None = None) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", cam_id)
    return (base or STATE_DIR) / f"{safe}.json"


def save(cam_id: str, module_id: str, version: str, state: dict,
         base: Path | None = None, now: float | None = None) -> None:
    path = _path(cam_id, base)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"module_id": module_id, "version": version,
                                   "saved_at": time.time() if now is None else now,
                                   "state": state}))
        tmp.replace(path)                     # atomik: tidak ada berkas setengah jadi
    except OSError:
        log.exception("gagal menyimpan ingatan modul kamera %s", cam_id)


def load(cam_id: str, module_id: str, version: str, base: Path | None = None,
         now: float | None = None) -> tuple[dict, float] | None:
    """(status, detik sejak disimpan) atau None. Berkas selalu dihapus setelah dibaca."""
    path = _path(cam_id, base)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        log.warning("ingatan modul kamera %s rusak; diabaikan", cam_id)
        data = None
    path.unlink(missing_ok=True)
    if not data or data.get("module_id") != module_id or data.get("version") != version:
        return None
    gap = max(0.0, (time.time() if now is None else now) - float(data.get("saved_at", 0)))
    if gap > MAX_AGE_S:
        return None
    return data["state"], gap
