"""Modul dari run_trackebotsort.py (Galang) — BoT-SORT + hitung pengunjung & durasi per ID.

Perbedaan dengan skrip asli (karena kontrak modul):
- Deteksi YOLO dijalankan HOST (bobot/conf/iou/kelas sama, lihat module.yaml); modul hanya
  menjalankan tracker BoT-SORT Ultralytics di atas deteksi tersebut. Hasil tracking setara
  `model.track(persist=True, tracker="custom_botsort.yaml")`.
- Waktu memakai `ts` dari sumber video, bukan time.time(), supaya hasil bisa diulang.
- Kotak & label digambar host dari `labels` (frame tidak boleh ditulis).
- Laporan akhir (durasi tiap ID) dikirim sebagai event `kunjungan_selesai`.

Tambahan (Des 2026) — mengatasi ID berganti-ganti (10 orang terhitung ±100 pengunjung):
1. Pengunjung baru baru dihitung setelah track terlihat ≥ `min_seen_s` (track sekejap/kedip
   tidak lagi jadi pengunjung).
2. Re-identifikasi penampilan (`reid`): BoT-SORT memakai model Re-ID orang (yolo26n-reid) dan
   track baru dicocokkan dengan galeri pengunjung yang terlihat ≤ `reid_memory_s` lalu. Bila
   kemiripan kosinus ≥ `reid_threshold`, track itu dianggap pengunjung lama (ID pengunjung
   tetap, durasi kunjungan disambung), bukan pengunjung baru.
ID di overlay & event = ID PENGUNJUNG (stabil), bukan ID track tracker.
"""
from __future__ import annotations

import logging
import os
import threading

import numpy as np
import supervision as sv
import torch
import yaml
from ultralytics.engine.results import Boxes
from ultralytics.trackers.basetrack import BaseTrack
from ultralytics.trackers.bot_sort import BOTSORT
from ultralytics.utils import IterableSimpleNamespace

from aio_cctv.modules.api import AnalyticsModule, CameraContext, Event, Metric, ModuleResult

_ID_LOCK = threading.Lock()
log = logging.getLogger(__name__)


class _CameraBotSort(BOTSORT):
    """BOTSORT dengan penghitung ID sendiri per kamera.

    Ultralytics menyimpan penghitung ID di variabel kelas `BaseTrack._count` (satu untuk seluruh
    proses), dan tracker baru me-reset-nya ke 0. Di aplikasi multi-kamera itu membuat ID kamera
    lain bertabrakan saat sebuah kamera dinyalakan. Di sini penghitung ditukar masuk/keluar
    di bawah lock, sehingga penomoran tiap kamera tetap 1, 2, 3, … persis seperti skrip asli.
    """

    def __init__(self, args):
        self._count = 0
        with _ID_LOCK:
            saved = BaseTrack._count
            super().__init__(args)                # memanggil reset_id() → BaseTrack._count = 0
            BaseTrack._count = saved

    def update(self, results, img=None, feats=None, **kw):
        with _ID_LOCK:
            saved, BaseTrack._count = BaseTrack._count, self._count
            try:
                return super().update(results, img, feats, **kw)
            finally:
                self._count, BaseTrack._count = BaseTrack._count, saved

    def reset_id(self):
        self._count = 0


def _heat(w: int, h: int, cell: int = 8) -> np.ndarray:
    return np.zeros((h // cell + 1, w // cell + 1), dtype=np.float32)


class BotSortVisitorModule(AnalyticsModule):
    CELL = 8

    def __init__(self, ctx: CameraContext):
        super().__init__(ctx)
        p = ctx.params
        with open(os.path.join(ctx.module_dir, "custom_botsort.yaml")) as fh:
            cfg = yaml.safe_load(fh)
        # track_buffer dalam FRAME → hitung dari FPS efektif (aturan kontrak §5.4)
        cfg["track_buffer"] = max(1, round((ctx.fps or 10) * p["lost_track_seconds"]))
        cfg["with_reid"] = False
        reid_path = os.path.normpath(os.path.join(ctx.module_dir, p["reid_model"]))
        if p["reid"]:
            if os.path.exists(reid_path):
                cfg["with_reid"], cfg["model"] = True, reid_path
                # indeks GPU eksplisit: onnxruntime menolak device_id kosong lalu jatuh ke CPU
                if torch.cuda.is_available():
                    cfg["device"] = "cuda:0"
            else:
                log.warning("model Re-ID %s tidak ada; Re-ID dimatikan", reid_path)
        try:
            self.tracker = _CameraBotSort(IterableSimpleNamespace(**cfg))
        except Exception as e:  # noqa: BLE001 — onnxruntime tidak ada / GPU bermasalah
            log.warning("Re-ID gagal dimuat (%s); lanjut tanpa Re-ID", e)
            cfg["with_reid"] = False
            self.tracker = _CameraBotSort(IterableSimpleNamespace(**cfg))
        self.reid = bool(cfg["with_reid"])
        self.grace_s, self.min_visit_s = p["grace_s"], p["min_visit_s"]
        self.min_seen_s = p["min_seen_s"]
        self.reid_thr, self.reid_memory_s = p["reid_threshold"], p["reid_memory_s"]
        self.wh = ctx.frame_wh
        self.unique: set[int] = set()             # ID pengunjung yang sudah dihitung
        self.visits: dict[int, list[float]] = {}  # vid -> [masuk, terakhir terlihat]
        self.tracks: dict[int, list] = {}         # tid -> [pertama, terakhir, vid | None]
        self.gallery: dict[int, list] = {}        # vid -> [fitur ternormalisasi, terakhir]
        self.next_vid = 1
        self.reid_hits = 0                        # berapa kali track baru dikenali ulang
        self.heat = _heat(*ctx.frame_wh, self.CELL)

    def _track(self, frame, det: sv.Detections) -> sv.Detections:
        w, h = self.wh
        if len(det):
            cls = det.class_id if det.class_id is not None else np.zeros(len(det))
            data = np.column_stack([det.xyxy, det.confidence, cls]).astype(np.float32)
        else:
            data = np.zeros((0, 6), np.float32)
        out = self.tracker.update(Boxes(data, (h, w)), frame)
        if not len(out):
            return sv.Detections.empty()
        idx = out[:, 7].astype(int)               # indeks deteksi asal
        tracks = det[idx]
        tracks.xyxy = out[:, :4].astype(np.float32)
        tracks.tracker_id = out[:, 4].astype(int)
        return tracks

    def _visit_event(self, tid: int, start: float, end: float) -> Event:
        return Event("kunjungan_selesai", end, None, tid,
                     {"start": start, "end": end, "duration_s": end - start})

    # ------------------------------------------------------------ Re-ID
    def _features(self) -> dict[int, np.ndarray]:
        """Fitur penampilan (EMA, ternormalisasi) tiap track aktif dari BoT-SORT."""
        if not self.reid:
            return {}
        out = {}
        for t in self.tracker.tracked_stracks:
            f = getattr(t, "smooth_feat", None)
            if f is not None and np.linalg.norm(f) > 0:
                out[int(t.track_id)] = f / np.linalg.norm(f)
        return out

    def _match(self, feat: np.ndarray | None, busy: set[int], ts: float) -> int | None:
        """Pengunjung di galeri yang paling mirip (dan sedang tidak dipakai track lain)."""
        if feat is None:
            return None
        best, best_sim = None, self.reid_thr
        for vid, (g, last) in self.gallery.items():
            if vid in busy or ts - last > self.reid_memory_s:
                continue
            sim = float(np.dot(feat, g))
            if sim >= best_sim:
                best, best_sim = vid, sim
        return best

    def _remember(self, vid: int, feat: np.ndarray | None, ts: float) -> None:
        if feat is None:
            if vid in self.gallery:
                self.gallery[vid][1] = ts
            return
        if vid in self.gallery:                   # rata-rata bergerak: tahan perubahan pose
            g = 0.9 * self.gallery[vid][0] + 0.1 * feat
            self.gallery[vid] = [g / np.linalg.norm(g), ts]
        else:
            self.gallery[vid] = [feat, ts]

    # ------------------------------------------------------------ utama
    def process(self, frame, detections, ts: float) -> ModuleResult:
        tracks = self._track(frame, detections)
        events: list[Event] = []
        labels: dict[int, str] = {}
        feats = self._features()
        tids = [int(t) for t in (tracks.tracker_id if len(tracks) else [])]
        busy = {st[2] for t, st in self.tracks.items()
                if st[2] is not None and ts - st[1] <= self.grace_s and t not in tids}
        busy |= {self.tracks[t][2] for t in tids if t in self.tracks and self.tracks[t][2]}
        for tid in tids:
            st = self.tracks.setdefault(tid, [ts, ts, None])
            st[1] = ts
            if st[2] is None and ts - st[0] >= self.min_seen_s:
                vid = self._match(feats.get(tid), busy, ts) if self.reid else None
                if vid is not None:               # orang lama dengan ID track baru
                    self.reid_hits += 1
                else:
                    vid, self.next_vid = self.next_vid, self.next_vid + 1
                    self.unique.add(vid)
                    events.append(Event("pengunjung_baru", ts, None, vid, {}))
                st[2] = vid
                busy.add(vid)
            vid = st[2]
            if vid is None:                       # belum cukup lama terlihat
                labels[tid] = f"ID: … | {ts - st[0]:.1f}s"
                continue
            self._remember(vid, feats.get(tid), ts)
            if vid in self.visits:
                self.visits[vid][1] = ts
            else:
                self.visits[vid] = [st[0], ts]
            labels[tid] = f"ID: {vid} | {ts - self.visits[vid][0]:.1f}s"

        for tid, st in list(self.tracks.items()):  # track lama yang sudah tidak dipakai
            if ts - st[1] > max(self.grace_s, 1.0) + 1.0:
                del self.tracks[tid]
        for vid in [v for v, (_, last) in self.gallery.items() if ts - last > self.reid_memory_s]:
            del self.gallery[vid]
        for vid, (start, last) in list(self.visits.items()):
            if ts - last > self.grace_s:          # pengunjung hilang lebih lama dari jeda → selesai
                del self.visits[vid]
                if last - start >= self.min_visit_s:
                    events.append(self._visit_event(vid, start, last))

        if len(tracks):
            pts = tracks.get_anchors_coordinates(sv.Position.BOTTOM_CENTER)
            ys = np.clip((pts[:, 1] // self.CELL).astype(int), 0, self.heat.shape[0] - 1)
            xs = np.clip((pts[:, 0] // self.CELL).astype(int), 0, self.heat.shape[1] - 1)
            np.add.at(self.heat, (ys, xs), 1.0)

        metrics = [Metric("people_count", float(len(tracks))),
                   Metric("total_pengunjung", float(len(self.unique)))]
        return ModuleResult(tracks, metrics, events, labels, heat=self.heat)

    def close(self, ts: float) -> list[Event]:
        out = [self._visit_event(t, s, e) for t, (s, e) in self.visits.items()
               if e - s >= self.min_visit_s]
        self.visits.clear()
        return out
