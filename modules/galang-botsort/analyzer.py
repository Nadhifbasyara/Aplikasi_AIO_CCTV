"""Modul dari run_trackerbytrack.py (Galang, Des 2026) — analitik kafe.

YOLO11m + ByteTrack, hitung pengunjung unik, timer zona antre & zona meja (dwell) per orang, dan
klasifikasi aktivitas per orang (diam, makan, minum, telepon, menulis/laptop) dengan voting.

Logika mengikuti skrip asli; perbedaan karena kontrak modul (docs/kontrak-modul.md):
- Deteksi YOLO dijalankan HOST (bobot yolo11m, conf 0,45, iou 0,55, kelas orang — module.yaml);
  modul menjalankan ByteTrack Ultralytics di atasnya, setara `model.track(persist=True,
  tracker="custom_bytetrack.yaml")`.
- Zona digambar di editor zona aplikasi dengan peran `antre` / `meja` (skrip asli: klik poligon
  di jendela OpenCV). Boleh lebih dari satu zona per peran. Titik acuan = kaki (tengah bawah kotak).
- Timer bertambah sebesar selisih waktu antar-frame yang diproses (skrip asli: 1/FPS video; sama
  bila frame datang teratur), sehingga tetap benar bila aplikasi melewati frame atau FPS kamera
  yang dilaporkan host keliru.
- `track_buffer` di custom_bytetrack.yaml berarti frame pada 30 FPS (perilaku `model.track`);
  di sini diubah ke detik lalu ke frame pada FPS yang benar-benar diterima modul (diukur dari
  selisih `ts`, diperbarui berkala), aturan kontrak §5.4.
- Kotak & label digambar host dari `labels` (frame tidak boleh ditulis).
- Laporan akhir per orang (skrip asli: dicetak saat program selesai) dikirim sebagai event
  `kunjungan_selesai` saat kunjungannya berakhir, atau saat kamera dihentikan.
- Heatmap (tidak ada di skrip asli): titik kaki tiap orang diakumulasi per sel 8 piksel dan
  dikirim lewat `ModuleResult.heat` untuk widget heatmap dashboard & laporan.
- Model klasifikasi aktivitas dimuat modul sendiri dari `cls_model`. Bila filenya belum ada,
  klasifikasi dimatikan dan semua orang berlabel aktivitas bawaan ("diam").

Tambahan di atas skrip Galang (semua bisa dimatikan lewat parameter) — mengatasi ID tracker yang
berganti saat orang tertutup, yang membuat total pengunjung membengkak dan timer mulai dari 0:
1. Gerbang minimal terlihat: ID tracker baru jadi pengunjung bila terlihat > `min_frames` frame
   (aturan Galang) DAN ≥ `min_seen_s` detik.
2. Re-ID penampilan (`reid`): ciri penampilan tiap orang dihitung model Re-ID (yolo26n-reid) dan
   dicocokkan dengan galeri pengunjung ≤ `reid_memory_s` lalu (kosinus ≥ `reid_threshold`).
3. Pengenalan ulang dari posisi (`pos_match`): track baru yang diam ≥ `POS_CONFIRM_S` di tempat
   pengunjung yang baru hilang (≤ `POS_WINDOW_S` lalu, jarak ≤ `POS_NEAR` × tinggi badan, ukuran
   mirip, penampilan ≥ `POS_SIM_MIN`) dianggap orang yang sama. Cocok untuk orang yang duduk.
4. Durasi bersambung: timer antre, meja, dan aktivitas disimpan per PENGUNJUNG, bukan per ID
   tracker. Bila orang yang sama dikenali ulang dalam `resume_s`, semua timer melanjutkan nilai
   sebelumnya (waktu selama tertutup tidak ditambahkan ke timer zona/aktivitas).
Pencocokan (2–3) dicoba tiap frame sejak track baru muncul, jadi ID & timer lama langsung kembali.
5. Ingatan bertahan saat restart (kontrak v1.1 `suspend`/`resume`): saat kamera/aplikasi ditutup,
   pengunjung yang masih ada (timer & aktivitas), galeri Re-ID, posisi terakhir, dan penomoran ID
   disimpan host. Bila dibuka lagi dalam `restart_memory_s`, waktu mati dianggap seperti orangnya
   tertutup sebentar: orang yang sama dikenali ulang dan semua timernya berlanjut, tanpa dihitung
   pengunjung baru. Bila lebih lama, kunjungan lama dilaporkan selesai pada waktu terakhir
   terlihat; galeri Re-ID tetap dipakai sampai `reid_memory_s`.
ID di overlay & event = ID PENGUNJUNG (stabil), bukan ID track tracker.
"""
from __future__ import annotations

import datetime
import logging
import os
import threading
from collections import Counter, deque
from dataclasses import dataclass, field

import cv2
import numpy as np
import supervision as sv
import torch
import yaml
from ultralytics.engine.results import Boxes
from ultralytics.trackers.basetrack import BaseTrack
from ultralytics.trackers.byte_tracker import BYTETracker
from ultralytics.utils import IterableSimpleNamespace

from aio_cctv.modules.api import AnalyticsModule, CameraContext, Event, Metric, ModuleResult

log = logging.getLogger(__name__)
_ID_LOCK = threading.Lock()

# Samakan dengan nama subfolder dataset klasifikasi Galang (dataset_kafe_cls/train/)
DAFTAR_AKTIVITAS = ["diam", "makan", "minum", "telepon", "menulis_laptop"]
DEFAULT_ACT = "diam"
FPS_YAML = 30.0             # track_buffer di yaml dihitung pada 30 FPS (perilaku model.track)


class _CameraByteTrack(BYTETracker):
    """BYTETracker dengan penghitung ID sendiri per kamera.

    Ultralytics menyimpan penghitung ID di `BaseTrack._count` (satu untuk seluruh proses) dan
    tracker baru me-reset-nya ke 0, sehingga ID kamera lain bertabrakan. Penghitung ditukar
    masuk/keluar di bawah lock, jadi penomoran tiap kamera tetap 1, 2, 3, … seperti skrip asli.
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


@dataclass
class _Stat:
    """Timer & aktivitas satu orang (per ID tracker sebelum dikonfirmasi, lalu per pengunjung)."""
    buffer_size: int
    frames: int = 0
    queue: float = 0.0
    dwell: float = 0.0
    acts: dict = field(default_factory=lambda: {a: 0.0 for a in DAFTAR_AKTIVITAS})
    buffer: deque = None
    current: str = DEFAULT_ACT
    last_seen: float = 0.0

    def __post_init__(self):
        self.buffer = deque(maxlen=self.buffer_size)

    def merge(self, other: _Stat) -> None:
        """Lanjutkan dengan timer milik track baru (orang yang sama dikenali ulang)."""
        self.frames += other.frames
        self.queue += other.queue
        self.dwell += other.dwell
        for a, v in other.acts.items():
            self.acts[a] = self.acts.get(a, 0.0) + v
        self.buffer.extend(other.buffer)
        if self.buffer:
            self.current = Counter(self.buffer).most_common(1)[0][0]
        self.last_seen = max(self.last_seen, other.last_seen)


def _near(a: np.ndarray, b: np.ndarray, frac: float = 0.5) -> bool:
    """Dua kotak xyxy di tempat yang sama: pusat berjarak ≤ frac × tinggi badan, ukuran mirip."""
    ha, hb = a[3] - a[1], b[3] - b[1]
    if ha <= 0 or hb <= 0 or not 0.6 <= ha / hb <= 1 / 0.6:
        return False
    ca = np.array([(a[0] + a[2]) / 2, (a[1] + a[3]) / 2])
    cb = np.array([(b[0] + b[2]) / 2, (b[1] + b[3]) / 2])
    return float(np.linalg.norm(ca - cb)) <= frac * max(ha, hb)


class CafeActivityModule(AnalyticsModule):
    CELL = 8               # ukuran sel heatmap (piksel)
    POS_CONFIRM_S = 1.0    # track baru harus diam di tempat itu selama ini sebelum dicocokkan posisi
    POS_SIM_MIN = 0.45     # di bawah ini penampilan berbeda → bukan orang yang sama
    POS_WINDOW_S = 15.0    # pencocokan posisi hanya untuk orang yang hilang ≤ ini (tertutup sebentar)
    POS_NEAR = 0.4         # jarak pusat maks, × tinggi badan
    FEAT_ALPHA = 0.9       # EMA ciri penampilan per track (sama dengan BoT-SORT)

    def __init__(self, ctx: CameraContext):
        super().__init__(ctx)
        p = ctx.params
        fps = ctx.fps or 10.0
        self.dt = min(1.0 / fps, 0.2)             # frame pertama; berikutnya dari selisih ts
        with open(os.path.join(ctx.module_dir, p["tracker_cfg"])) as fh:
            cfg = yaml.safe_load(fh)
        buffer_s = cfg.get("track_buffer", 30) / FPS_YAML
        cfg["track_buffer"] = max(1, round(buffer_s * fps))
        self.tracker = _CameraByteTrack(IterableSimpleNamespace(**cfg))
        self.buffer_s = buffer_s
        self.lost_s = buffer_s + 1.0              # ID tracker dianggap hilang setelah selama ini
        self.prev_ts: float | None = None
        self.fps_est = fps                        # FPS terukur dari ts (EMA)

        self.min_box_h = p["min_box_h"]
        self.min_frames = p["min_frames"]
        self.min_seen_s = p["min_seen_s"]
        self.cls_every = max(1, p["cls_interval_frames"])
        self.cls_conf = p["cls_conf"]
        self.cls_buffer = p["cls_buffer"]
        self.wh = ctx.frame_wh
        self.antre = [ctx.to_pixels(r.points) for r in ctx.zones() if r.role == "antre"]
        self.meja = [ctx.to_pixels(r.points) for r in ctx.zones() if r.role == "meja"]
        dev = "cuda:0" if torch.cuda.is_available() else "cpu"

        self.cls_model = None
        path = os.path.normpath(os.path.join(ctx.module_dir, p["cls_model"]))
        if os.path.exists(path):
            from ultralytics import YOLO
            self.cls_model = YOLO(path)
        else:
            log.warning("model klasifikasi aktivitas %s tidak ada; aktivitas = '%s'",
                        path, DEFAULT_ACT)
        self.cls_device = dev

        self.encoder = None
        if p["reid"]:
            rpath = os.path.normpath(os.path.join(ctx.module_dir, p["reid_model"]))
            if os.path.exists(rpath):
                try:
                    from ultralytics.trackers.utils.reid import ReID
                    self.encoder = ReID(rpath, device=dev)
                except Exception as e:  # noqa: BLE001 — onnxruntime tidak ada / GPU bermasalah
                    log.warning("Re-ID gagal dimuat (%s); lanjut tanpa Re-ID", e)
            else:
                log.warning("model Re-ID %s tidak ada; Re-ID dimatikan", rpath)
        self.reid = self.encoder is not None
        self.reid_thr, self.reid_memory_s = p["reid_threshold"], p["reid_memory_s"]
        self.pos_match = bool(p["pos_match"])
        # kunjungan berakhir bila pengunjung tak terlihat selama ini; tanpa pengenalan ulang =
        # saat tracker membuang ID-nya (perilaku skrip Galang)
        self.resume_s = max(self.lost_s, p["resume_s"]) \
            if (self.reid or self.pos_match) else self.lost_s

        w, h = ctx.frame_wh
        self.heat = np.zeros((h // self.CELL + 1, w // self.CELL + 1), dtype=np.float32)
        self.frame_idx = 0
        self.unique: set[int] = set()             # ID pengunjung yang sudah dihitung HARI INI
        self.day = self._today()                  # tanggal lokal milik `unique`
        self.visitors: dict[int, _Stat] = {}      # vid -> timer kunjungan yang masih terbuka
        self.tracks: dict[int, list] = {}         # tid -> [pertama, terakhir, vid, kotak awal,
                                                  #         _Stat sementara]
        self.feat: dict[int, np.ndarray] = {}     # tid -> ciri penampilan (EMA, ternormalisasi)
        self.gallery: dict[int, list] = {}        # vid -> [ciri, terakhir terlihat]
        self.last_box: dict[int, list] = {}       # vid -> [kotak xyxy terakhir, waktu]
        self.restart_memory_s = p["restart_memory_s"]
        self._restore: tuple[dict, float] | None = None   # dari resume(), dipakai frame pertama
        self.next_vid = 1
        self.reid_hits = 0                        # berapa kali track baru dikenali dari penampilan
        self.pos_hits = 0                         # … dari posisi

    # ------------------------------------------------------------ tracker & model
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

    def _classify(self, crops: list[np.ndarray]) -> list[tuple[str, float]]:
        """(label top-1, confidence) per crop; satu panggilan batch untuk semua orang."""
        res = self.cls_model(crops, imgsz=224, verbose=False, device=self.cls_device)
        return [(r.names[int(r.probs.top1)], float(r.probs.top1conf)) for r in res]

    def _embed(self, frame, boxes: dict[int, np.ndarray]) -> dict[int, np.ndarray]:
        """Ciri penampilan mentah per track (satu batch Re-ID)."""
        tids = list(boxes)
        xyxy = np.array([boxes[t] for t in tids], np.float32)
        xywh = np.column_stack([(xyxy[:, 0] + xyxy[:, 2]) / 2, (xyxy[:, 1] + xyxy[:, 3]) / 2,
                                xyxy[:, 2] - xyxy[:, 0], xyxy[:, 3] - xyxy[:, 1]])
        return {t: f for t, f in zip(tids, self.encoder(frame, xywh), strict=True)
                if f is not None}

    def _update_feats(self, frame, boxes: dict[int, np.ndarray]) -> None:
        if not self.reid or not boxes:
            return
        for tid, f in self._embed(frame, boxes).items():
            f = f / (np.linalg.norm(f) or 1.0)
            if tid in self.feat:
                f = self.FEAT_ALPHA * self.feat[tid] + (1 - self.FEAT_ALPHA) * f
                f = f / (np.linalg.norm(f) or 1.0)
            self.feat[tid] = f

    # ------------------------------------------------------------ pengenalan ulang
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

    def _match_pos(self, st: list, box: np.ndarray, feat: np.ndarray | None,
                   busy: set[int], ts: float) -> int | None:
        """Pengunjung yang baru hilang di tempat track baru ini diam (docstring modul §3)."""
        if not self.pos_match or ts - st[0] < self.POS_CONFIRM_S or \
                not _near(st[3], box, self.POS_NEAR):
            return None
        best, best_gap = None, None
        for vid, (vbox, last) in self.last_box.items():
            gap = ts - last
            if vid in busy or gap > min(self.resume_s, self.POS_WINDOW_S) or \
                    not _near(vbox, box, self.POS_NEAR):
                continue
            if feat is not None and vid in self.gallery and \
                    float(np.dot(feat, self.gallery[vid][0])) < self.POS_SIM_MIN:
                continue
            if best_gap is None or gap < best_gap:   # yang paling baru hilang
                best, best_gap = vid, gap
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

    # ------------------------------------------------------------ laporan
    @staticmethod
    def _inside(polys: list[np.ndarray], pt: tuple[int, int]) -> bool:
        return any(cv2.pointPolygonTest(poly, pt, False) >= 0 for poly in polys)

    @staticmethod
    def _summary(vid: int, s: _Stat) -> Event:
        data = {"antre_s": round(s.queue, 2), "meja_s": round(s.dwell, 2)}
        data |= {f"{a}_s": round(s.acts.get(a, 0.0), 2) for a in DAFTAR_AKTIVITAS}
        data["aktivitas_utama"] = max(s.acts, key=s.acts.get) if s.acts else DEFAULT_ACT
        return Event("kunjungan_selesai", s.last_seen, None, vid, data)

    # ------------------------------------------------------------ utama
    @staticmethod
    def _today() -> str:
        """Tanggal lokal (jam dinding). `ts` frame monotonic, jadi tidak bisa dipakai."""
        return datetime.date.today().isoformat()  # noqa: DTZ011 — hari lokal disengaja

    def _roll_day(self) -> None:
        """Total pengunjung dan nomor ID dihitung per hari: lewat tengah malam → mulai lagi."""
        today = self._today()
        if today != self.day:
            self.day = today
            self._new_day()

    def _new_day(self) -> None:
        """Total ke 0 dan ID mulai dari 1. Orang yang masih terlacak dari kemarin memakai ID
        lamanya sampai pergi (nomor itu dilewati, lihat `_new_vid`); ingatan Re-ID/posisi orang
        yang sudah pergi dibuang supaya pengunjung hari ini tidak dikenali sebagai nomor lama."""
        self.unique.clear()
        self.next_vid = 1
        carried = set(self.visitors) | {st[2] for st in self.tracks.values() if st[2] is not None}
        self.gallery = {v: g for v, g in self.gallery.items() if v in carried}
        self.last_box = {v: b for v, b in self.last_box.items() if v in carried}

    def _new_vid(self) -> int:
        """Nomor ID berikutnya yang tidak sedang dipakai orang yang masih terlacak/diingat."""
        used = set(self.visitors) | set(self.gallery) | \
            {st[2] for st in self.tracks.values() if st[2] is not None}
        while self.next_vid in used:
            self.next_vid += 1
        vid, self.next_vid = self.next_vid, self.next_vid + 1
        return vid

    def _clock(self, ts: float) -> None:
        """Langkah waktu frame ini + penyesuaian buffer ByteTrack ke FPS terukur."""
        if self.prev_ts is not None and 0 < ts - self.prev_ts:
            gap = ts - self.prev_ts
            self.dt = min(gap, 1.0)               # jeda panjang (kamera putus) tidak ditambahkan
            if gap < 1.0:
                self.fps_est = 0.95 * self.fps_est + 0.05 / gap
                if self.frame_idx % 50 == 0:
                    self.tracker.max_frames_lost = max(1, round(self.buffer_s * self.fps_est))
        self.prev_ts = ts

    # ------------------------------------------------------------ ingatan antar-sesi
    def suspend(self, ts: float) -> dict:
        """Status JSON; semua waktu relatif terhadap `ts` (umur dalam detik)."""
        return {
            "v": 1, "next_vid": self.next_vid, "unique": sorted(self.unique), "day": self.day,
            "reid_hits": self.reid_hits, "pos_hits": self.pos_hits,
            "visitors": {str(v): {"age": ts - s.last_seen, "frames": s.frames, "queue": s.queue,
                                  "dwell": s.dwell, "acts": s.acts, "buffer": list(s.buffer),
                                  "current": s.current}
                         for v, s in self.visitors.items()},
            "gallery": {str(v): [g.tolist(), ts - last] for v, (g, last) in self.gallery.items()},
            "last_box": {str(v): [b.tolist(), ts - last]
                         for v, (b, last) in self.last_box.items()},
        }

    def resume(self, state: dict, gap_s: float) -> None:
        if state.get("v") != 1:
            raise ValueError(f"format ingatan tidak dikenal: {state.get('v')}")
        self._restore = (state, gap_s)

    def _apply_restore(self, ts: float) -> list[Event]:
        """Pasang ingatan sesi sebelumnya pada domain waktu sesi ini (frame pertama)."""
        state, gap = self._restore
        self._restore = None
        short = gap <= self.restart_memory_s       # mati sebentar = seperti tertutup sebentar
        saved_day = state.get("day") or (            # format lama: tanggal dari lama jeda
            datetime.datetime.now() - datetime.timedelta(seconds=gap)).date().isoformat()  # noqa: DTZ005
        same_day = saved_day == self._today()      # ingatan kemarin: total & ID tidak lanjut
        if same_day:
            self.next_vid = max(self.next_vid, int(state["next_vid"]))
            self.unique |= {int(v) for v in state["unique"]}
        self.reid_hits += int(state.get("reid_hits", 0))
        self.pos_hits += int(state.get("pos_hits", 0))
        events = []
        for key, d in state["visitors"].items():
            s = _Stat(self.cls_buffer)
            s.frames, s.queue, s.dwell = int(d["frames"]), float(d["queue"]), float(d["dwell"])
            s.acts = {a: float(d["acts"].get(a, 0.0)) for a in DAFTAR_AKTIVITAS}
            s.buffer.extend(d["buffer"])
            s.current = d["current"] if d["current"] in s.acts else DEFAULT_ACT
            if short:
                s.last_seen = ts - float(d["age"])
                self.visitors[int(key)] = s
            else:                                  # kunjungan lama: laporkan, jangan lanjutkan
                s.last_seen = ts - gap - float(d["age"])
                events.append(self._summary(int(key), s))
        for key, (g, age) in state["gallery"].items():
            last = ts - float(age) - (0.0 if short else gap)
            if ts - last <= self.reid_memory_s:
                g = np.asarray(g, np.float32)
                self.gallery[int(key)] = [g / (np.linalg.norm(g) or 1.0), last]
        if short:
            for key, (b, age) in state["last_box"].items():
                self.last_box[int(key)] = [np.asarray(b, np.float32), ts - float(age)]
        if not same_day:
            self._new_day()
        return events

    def process(self, frame, detections, ts: float) -> ModuleResult:
        self.frame_idx += 1
        self._clock(ts)
        self._roll_day()
        tracks = self._track(frame, detections)
        events: list[Event] = self._apply_restore(ts) if self._restore else []
        labels: dict[int, str] = {}
        h_img, w_img = frame.shape[:2]
        cls_frame = self.frame_idx % self.cls_every == 0

        keep = np.zeros(len(tracks), bool)
        boxes: dict[int, np.ndarray] = {}
        for i, (box, tid) in enumerate(zip(tracks.xyxy, tracks.tracker_id if len(tracks) else [],
                                           strict=False)):
            if box[3] - box[1] >= self.min_box_h:   # abaikan deteksi terlalu kecil
                keep[i] = True
                boxes[int(tid)] = box

        # ciri penampilan: track belum dikonfirmasi tiap frame (agar langsung dikenali ulang),
        # pengunjung terkonfirmasi tiap frame klasifikasi (memperbarui galeri)
        self._update_feats(frame, {t: b for t, b in boxes.items()
                                   if cls_frame or t not in self.tracks
                                   or self.tracks[t][2] is None})

        # ID pengunjung yang masih dipegang track lain (aktif, atau baru hilang dan mungkin
        # dilanjutkan tracker) tidak boleh diambil track baru
        busy = {st[2] for t, st in self.tracks.items()
                if st[2] is not None and ts - st[1] <= self.lost_s and t not in boxes}
        busy |= {self.tracks[t][2] for t in boxes if t in self.tracks and self.tracks[t][2]}

        todo = []                                 # (stat, crop) untuk klasifikasi frame ini
        shown: list[tuple[int, int | None, _Stat]] = []
        for tid, box in boxes.items():
            st = self.tracks.setdefault(tid, [ts, ts, None, box.copy(), _Stat(self.cls_buffer)])
            st[1] = ts
            feat = self.feat.get(tid)
            if st[2] is None:                     # orang lama dengan ID track baru?
                vid = self._match(feat, busy, ts) if self.reid else None
                if vid is None:
                    vid = self._match_pos(st, box, feat, busy, ts)
                    if vid is not None:
                        self.pos_hits += 1
                else:
                    self.reid_hits += 1
                if vid is not None:
                    if vid in self.visitors:      # kunjungan masih terbuka → timer disambung
                        self.visitors[vid].merge(st[4])
                    else:
                        self.visitors[vid] = st[4]
                    st[2], st[4] = vid, None
                    busy.add(vid)
            if st[2] is None and st[4].frames >= self.min_frames and \
                    ts - st[0] >= self.min_seen_s:
                vid = self._new_vid()
                self.unique.add(vid)
                events.append(Event("pengunjung_baru", ts, None, vid, {}))
                self.visitors[vid] = st[4]
                st[2], st[4] = vid, None
                busy.add(vid)

            vid = st[2]
            s = self.visitors[vid] if vid is not None else st[4]
            s.frames += 1
            s.last_seen = ts
            x1, y1, x2, y2 = map(int, box)
            foot = (int((x1 + x2) / 2), int(y2))
            if self._inside(self.antre, foot):
                s.queue += self.dt
            if self._inside(self.meja, foot):
                s.dwell += self.dt
            if vid is not None:
                self._remember(vid, feat, ts)
                self.last_box[vid] = [box.copy(), ts]
            # klasifikasi periodik dengan crop ketat (pad 5%) agar konteks sekitar tak dominan
            if self.cls_model is not None and cls_frame:
                px, py = int((x2 - x1) * 0.05), int((y2 - y1) * 0.05)
                crop = frame[max(0, y1 - py):min(h_img, y2 + py),
                             max(0, x1 - px):min(w_img, x2 + px)]
                if crop.size > 0:
                    todo.append((s, crop))
            shown.append((tid, vid, s))

        if todo:
            for (s, _), (label, conf) in zip(todo, self._classify([c for _, c in todo]),
                                             strict=True):
                ok = conf >= self.cls_conf and label in s.acts
                s.buffer.append(label if ok else DEFAULT_ACT)
                s.current = Counter(s.buffer).most_common(1)[0][0]

        for tid, vid, s in shown:
            s.acts[s.current] += self.dt
            name = vid if vid is not None else "…"
            labels[tid] = (f"ID:{name} | {s.current} ({s.acts[s.current]:.1f}s) | "
                           f"Q:{s.queue:.1f}s D:{s.dwell:.1f}s")

        # ---- bersih-bersih: track yang dibuang tracker, kunjungan yang selesai, galeri lama
        for tid, st in list(self.tracks.items()):
            if ts - st[1] > self.lost_s:
                del self.tracks[tid]
                self.feat.pop(tid, None)
        for vid, s in list(self.visitors.items()):
            if ts - s.last_seen > self.resume_s:  # hilang lebih lama dari jendela sambung
                events.append(self._summary(vid, s))
                del self.visitors[vid]
        for vid in [v for v, (_, last) in self.gallery.items() if ts - last > self.reid_memory_s]:
            del self.gallery[vid]
        for vid in [v for v, (_, last) in self.last_box.items() if ts - last > self.resume_s]:
            del self.last_box[vid]

        tracks = tracks[keep] if len(tracks) else tracks
        feet = [(int((b[0] + b[2]) / 2), int(b[3])) for b in tracks.xyxy] if len(tracks) else []
        if feet:
            pts = np.array(feet)
            ys = np.clip(pts[:, 1] // self.CELL, 0, self.heat.shape[0] - 1)
            xs = np.clip(pts[:, 0] // self.CELL, 0, self.heat.shape[1] - 1)
            np.add.at(self.heat, (ys, xs), 1.0)
        metrics = [Metric("people_count", float(len(tracks))),
                   Metric("total_pengunjung", float(len(self.unique))),
                   Metric("orang_antre", float(sum(self._inside(self.antre, f) for f in feet))),
                   Metric("orang_meja", float(sum(self._inside(self.meja, f) for f in feet)))]
        return ModuleResult(tracks, metrics, events, labels, heat=self.heat)

    def close(self, ts: float) -> list[Event]:
        out = [self._summary(v, s) for v, s in sorted(self.visitors.items())]
        self.visitors.clear()
        return out
