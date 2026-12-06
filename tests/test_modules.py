"""Kontrak host–modul (Fase 6): manifest, registry, host. Tanpa GPU/video — modul uji sintetis."""
import io
import zipfile

import numpy as np
import pytest
import supervision as sv

from aio_cctv.core.paths import BUNDLED_MODULES_DIR
from aio_cctv.modules import registry
from aio_cctv.modules.api import Event, Metric, ModuleResult
from aio_cctv.modules.host import ModuleError, ModuleRunner, build_context, validate_result
from aio_cctv.modules.manifest import load_manifest
from aio_cctv.zones.models import Line, Profile, SourceConfig, Zone

MANIFEST = """\
id: {id}
name: Modul uji
version: 0.1.0
api_version: "{api}"
entrypoint: analyzer:Mod
model: {{weights: w.pt, classes: [person]}}
regions: [{{role: kasir, kind: zone}}]
params:
  ambang: {{type: float, default: 2.5, min: 0, max: 10}}
  aktif:  {{type: bool, default: true}}
  meledak: {{type: bool, default: false}}
metrics: [{{key: hitung, label: Hitung, per_region: true}}]
events: [{{type: ping}}]
"""

ANALYZER = """\
import supervision as sv
from aio_cctv.modules.api import AnalyticsModule, Event, Metric, ModuleResult
from .helper import TAG

class Mod(AnalyticsModule):
    def process(self, frame, detections, ts):
        if self.ctx.params.get("meledak"):
            raise RuntimeError("sengaja")
        frame[0, 0] = 1          # melanggar kontrak: frame read-only
        return ModuleResult(sv.Detections.empty())

    def close(self, ts):
        return [Event("ping", ts, data={"tag": TAG})]
"""


def make_module(root, mid="uji", api="1.0", tag="A", analyzer=ANALYZER):
    d = root / mid
    d.mkdir(parents=True)
    (d / "module.yaml").write_text(MANIFEST.format(id=mid, api=api))
    (d / "analyzer.py").write_text(analyzer)
    (d / "helper.py").write_text(f"TAG = {tag!r}\n")
    (d / "w.pt").write_bytes(b"")              # cukup ada; tes ini tidak memuat model
    return d


def profile():
    return Profile(profile_id="p", source=SourceConfig(uri=""),
                   zones=[Zone(id="z1", name="Kasir", role="kasir",
                               polygon=[(0, 0), (1, 0), (1, 1)])],
                   lines=[Line(id="l1", name="Pintu", p1=(0, 0.5), p2=(1, 0.5))])


# ------------------------------------------------------------------ manifest
def test_baseline_manifest_is_valid():
    m = load_manifest(BUNDLED_MODULES_DIR / "baseline")
    assert m.id == "baseline" and m.model.classes == ["person"]
    assert {"people_count", "zone_count", "line_in", "line_out"} <= m.metric_keys


def test_incompatible_api_major_is_rejected(tmp_path):
    info = registry.inspect(make_module(tmp_path, api="2.0"))
    assert not info.valid and any("api_version" in e for e in info.errors)


def test_missing_weights_reported(tmp_path):
    d = make_module(tmp_path)
    (d / "w.pt").unlink()
    info = registry.inspect(d)
    assert not info.valid and any("bobot" in e for e in info.errors)


def test_params_defaults_coercion_and_bounds(tmp_path):
    m = load_manifest(make_module(tmp_path))
    assert m.resolve_params() == {"ambang": 2.5, "aktif": True, "meledak": False}
    assert m.resolve_params({"ambang": "99", "aktif": "false", "asing": 1}) == \
        {"ambang": 10.0, "aktif": False, "meledak": False}


# ------------------------------------------------------------------ registry
def test_two_modules_with_same_file_names_do_not_clash(tmp_path):
    a = load_manifest(make_module(tmp_path, "mod-a", tag="A"))
    b = load_manifest(make_module(tmp_path, "mod-b", tag="B"))
    ca, cb = registry.load_entrypoint(a), registry.load_entrypoint(b)
    assert ca is not cb
    assert ca(None).close(0)[0].data["tag"] == "A"
    assert cb(None).close(0)[0].data["tag"] == "B"


def test_install_from_zip_and_refuse_duplicate(tmp_path):
    src = make_module(tmp_path / "src", "dari-zip")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for f in src.iterdir():
            z.write(f, f"paket/{f.name}")       # ZIP dengan satu folder induk
    zpath = tmp_path / "m.zip"
    zpath.write_bytes(buf.getvalue())
    dest = tmp_path / "terpasang"
    dest.mkdir()
    info = registry.install(zpath, dest_root=dest)
    assert info.valid and info.path == (dest / "dari-zip").resolve()
    with pytest.raises(FileExistsError):
        registry.install(zpath, dest_root=dest)
    assert registry.install(zpath, replace=True, dest_root=dest).valid


def test_zip_slip_is_rejected(tmp_path):
    zpath = tmp_path / "jahat.zip"
    with zipfile.ZipFile(zpath, "w") as z:
        z.writestr("../../keluar.txt", "x")
    with pytest.raises(ValueError, match="tidak aman"):
        registry.install(zpath, dest_root=tmp_path)


# ------------------------------------------------------------------ host
def test_context_carries_regions_roles_and_params(tmp_path):
    m = load_manifest(make_module(tmp_path))
    ctx = build_context(m, profile(), "cam1", (640, 360), 12.5, {"ambang": 4})
    assert [(r.id, r.kind, r.role) for r in ctx.regions] == \
        [("z1", "zone", "kasir"), ("l1", "line", None)]
    assert ctx.params["ambang"] == 4.0 and ctx.fps == 12.5
    assert ctx.to_pixels([(1.0, 1.0)]).tolist() == [[639, 359]]


def test_frame_is_read_only_for_modules(tmp_path):
    m = load_manifest(make_module(tmp_path))
    runner = ModuleRunner(m, build_context(m, profile(), "c", (8, 8), 10))
    with pytest.raises(ModuleError, match="read-only"):
        runner.process(np.zeros((8, 8, 3), np.uint8), sv.Detections.empty(), 0.0)


def test_module_exception_is_wrapped_with_module_id(tmp_path):
    m = load_manifest(make_module(tmp_path))
    runner = ModuleRunner(m, build_context(m, profile(), "c", (8, 8), 10, {"meledak": True}))
    with pytest.raises(ModuleError) as e:
        runner.process(np.zeros((8, 8, 3), np.uint8), sv.Detections.empty(), 0.0)
    assert e.value.module_id == "uji" and "sengaja" in str(e.value)


def test_validate_result_flags_contract_violations(tmp_path):
    m = load_manifest(make_module(tmp_path))
    res = ModuleResult(sv.Detections.empty(),
                       metrics=[Metric("hitung", 1, "z1"), Metric("asing", 1)],
                       events=[Event("ping", 0, data={"img": np.zeros(3)}),
                               Event("pong", 0)])
    problems = validate_result(m, res)
    assert any("'asing'" in p for p in problems)
    assert any("'pong'" in p for p in problems)
    assert any("JSON" in p for p in problems)
    assert validate_result(m, ModuleResult(sv.Detections.empty(),
                                           metrics=[Metric("hitung", 3, "z1")])) == []


def test_only_user_installed_modules_can_be_uninstalled(tmp_path):
    src = make_module(tmp_path / "src", "hapus-saya")
    root = tmp_path / "user_modules"
    info = registry.install(src, dest_root=root)
    bundled = registry.inspect(BUNDLED_MODULES_DIR / "baseline")
    assert registry.is_removable(info, root) and not registry.is_removable(bundled, root)
    with pytest.raises(PermissionError):
        registry.uninstall(bundled, root)
    registry.uninstall(info, root)
    assert not info.path.exists() and (BUNDLED_MODULES_DIR / "baseline").exists()


def _galang(monkeypatch, zones=(), fps=10, **params):
    """Modul Galang (analitik kafe) tanpa model deteksi; tracker & klasifikasi diganti buatan.

    Frame 200×100, FPS efektif 10 (dt 0,1 dtk). step(ts, {tid: xyxy}, {tid: (label, conf)})."""
    import numpy as np
    import supervision as sv

    from aio_cctv.core.paths import BUNDLED_MODULES_DIR
    from aio_cctv.modules.manifest import load_manifest
    from aio_cctv.pipeline import Pipeline
    from aio_cctv.zones.models import Profile, SourceConfig, Zone

    m = load_manifest(BUNDLED_MODULES_DIR / "galang-botsort")
    prof = Profile(profile_id="p", source=SourceConfig(uri=""),
                   zones=[Zone(id=f"z{i}", name=role, role=role, polygon=poly)
                          for i, (role, poly) in enumerate(zones)])
    pipe = Pipeline(m, prof, (200, 100), fps, camera_id="uji",
                    params={"reid": False, "pos_match": False, **params}, inference="deepstream")
    mod = pipe.module.instance
    state = {"boxes": {}, "cls": {}, "feats": {}}

    def fake_track(frame, det):
        if not state["boxes"]:
            return sv.Detections.empty()
        return sv.Detections(xyxy=np.array(list(state["boxes"].values()), np.float32),
                             tracker_id=np.array(list(state["boxes"])))

    monkeypatch.setattr(mod, "_track", fake_track)
    mod.cls_model = object()                             # aktifkan jalur klasifikasi
    calls = []

    def fake_classify(crops):
        calls.append(len(crops))
        tids = [t for t in state["boxes"] if state["boxes"][t][3] - state["boxes"][t][1]
                >= mod.min_box_h]
        return [state["cls"].get(t, ("diam", 0.9)) for t in tids]

    monkeypatch.setattr(mod, "_classify", fake_classify)
    monkeypatch.setattr(mod, "_embed", lambda frame, boxes: {t: state["feats"][t] for t in boxes
                                                            if t in state["feats"]})
    img = np.zeros((100, 200, 3), np.uint8)
    events = []

    def step(ts, boxes, cls=None, feats=None):
        state["boxes"], state["cls"], state["feats"] = boxes, cls or {}, feats or {}
        res = pipe.step(img, ts, sv.Detections.empty())
        events.extend(res.events)
        return {x.key: x.value for x in res.metrics}, res
    return mod, step, events, calls


BIG = [10, 10, 30, 70]                                   # tinggi 60 px (≥ 50)


def test_galang_unique_after_min_frames_and_ignores_small_boxes(monkeypatch):
    _mod, step, events, _ = _galang(monkeypatch, min_seen_s=0)
    for i in range(10):                                  # tepat 10 frame: belum dihitung
        met, res = step(i * 0.1, {1: BIG, 2: [50, 10, 60, 40]})   # ID 2 tinggi 30 px
    assert met["total_pengunjung"] == 0 and met["people_count"] == 1
    assert 2 not in res.labels and list(res.tracks.tracker_id) == [1]
    met, _ = step(1.0, {1: BIG})                         # frame ke-11 → pengunjung unik
    assert met["total_pengunjung"] == 1
    assert [e.track_id for e in events if e.type == "pengunjung_baru"] == [1]


def test_galang_queue_and_dwell_timers_use_foot_point(monkeypatch):
    zones = [("antre", [(0.0, 0.5), (0.25, 0.5), (0.25, 1.0), (0.0, 1.0)]),   # x 0..50, y 50..100
             ("meja", [(0.5, 0.0), (1.0, 0.0), (1.0, 1.0), (0.5, 1.0)])]       # x 100..200
    _mod, step, _, _ = _galang(monkeypatch, zones=zones)
    for i in range(20):                                  # kaki (20, 70) di zona antre
        met, res = step(i * 0.1, {1: BIG, 2: [130, 10, 150, 70]})
    assert res.labels[1].endswith("Q:2.0s D:0.0s")
    assert res.labels[2].endswith("Q:0.0s D:2.0s")
    assert met["orang_antre"] == 1 and met["orang_meja"] == 1


def test_galang_activity_vote_and_confidence_gate(monkeypatch):
    _mod, step, _, calls = _galang(monkeypatch, cls_interval_frames=5, cls_buffer=3, min_seen_s=0)
    t = 0.0
    for i in range(1, 11):                               # frame 5 & 10: makan yakin
        _, res = step(t, {1: BIG}, {1: ("makan", 0.9)})
        t += 0.1
    assert calls == [1, 1] and "| makan (" in res.labels[1]
    for i in range(11, 21):                              # frame 15 & 20: telepon tak yakin
        _, res = step(t, {1: BIG}, {1: ("telepon", 0.5)})
        t += 0.1
    # buffer [makan, diam, diam] → mayoritas diam
    assert res.labels[1].startswith("ID:1 | diam")


def test_galang_report_event_when_id_lost_and_on_close(monkeypatch):
    zones = [("meja", [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)])]
    mod, step, events, _ = _galang(monkeypatch, zones=zones)
    t = 0.0
    for _ in range(30):
        step(t, {1: BIG, 2: [100, 10, 120, 70]}, {1: ("makan", 0.9), 2: ("minum", 0.9)})
        t += 0.1
    for _ in range(int((mod.lost_s + 0.5) / 0.1)):       # ID 1 hilang, ID 2 tetap
        step(t, {2: [100, 10, 120, 70]}, {2: ("minum", 0.9)})
        t += 0.1
    done = [e for e in events if e.type == "kunjungan_selesai"]
    assert [e.track_id for e in done] == [1]
    assert done[0].data["meja_s"] == 3.0 and done[0].data["aktivitas_utama"] == "makan"
    last = mod.close(t)
    assert [e.track_id for e in last] == [2] and last[0].data["minum_s"] > 3.0


def test_galang_min_seen_gate(monkeypatch):
    _mod, step, _, _ = _galang(monkeypatch, min_seen_s=2.0)
    for i in range(15):                                  # > 10 frame tapi baru 1,4 dtk
        met, res = step(i * 0.1, {1: BIG})
    assert met["total_pengunjung"] == 0 and res.labels[1].startswith("ID:… |")
    for i in range(15, 22):
        met, res = step(i * 0.1, {1: BIG})
    assert met["total_pengunjung"] == 1 and res.labels[1].startswith("ID:1 |")


def _visit_then_hide(monkeypatch, hide_s, resume_s=60.0, **params):
    """Orang A (ID tracker 1) di zona meja 5 dtk sambil makan, lalu hilang hide_s detik."""
    import numpy as np
    zones = [("meja", [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)])]
    mod, step, events, _ = _galang(monkeypatch, zones=zones, min_seen_s=1.0, **params)
    mod.reid, mod.resume_s = True, resume_s
    a = np.array([1.0, 0, 0])
    t = 0.0
    while t < 4.95:
        step(t, {1: BIG}, {1: ("makan", 0.9)}, {1: a})
        t += 0.1
    for _ in range(int(hide_s / 0.1)):
        step(t, {}, {})
        t += 0.1
    return mod, step, events, t


def test_galang_reid_continues_all_timers(monkeypatch):
    """Tertutup 10 dtk, kembali sebagai track 7 → ID 1, timer meja & makan lanjut, bukan baru."""
    import numpy as np
    mod, step, events, t = _visit_then_hide(monkeypatch, 10.0)
    a2 = np.array([0.9, 0.1, 0]) / np.linalg.norm([0.9, 0.1, 0])
    met, res = step(t, {7: BIG}, {7: ("makan", 0.9)}, {7: a2})   # frame PERTAMA track 7
    assert res.labels[7].startswith("ID:1 | makan") and mod.reid_hits == 1
    assert res.labels[7].endswith("D:5.1s")                       # 5,0 dtk + frame ini
    assert met["total_pengunjung"] == 1
    assert not [e for e in events if e.type == "kunjungan_selesai"]


def test_galang_position_match_seated_person(monkeypatch):
    """Penampilan cuma mirip 0,55 (< ambang) tapi duduk lagi di tempat yang sama → ID 1."""
    import numpy as np
    mod, step, _, t = _visit_then_hide(monkeypatch, 6.0, pos_match=True)
    weak = np.array([0.55, np.sqrt(1 - 0.55**2), 0])
    for _ in range(12):
        met, res = step(t, {7: [11, 11, 31, 71]}, {7: ("makan", 0.9)}, {7: weak})
        t += 0.1
    assert res.labels[7].startswith("ID:1 |") and mod.pos_hits == 1
    assert met["total_pengunjung"] == 1


def test_galang_visit_report_after_resume_window(monkeypatch):
    """Hilang lebih lama dari jendela sambung → laporan kunjungan; kembali = ID sama, timer baru."""
    import numpy as np
    _mod, step, events, t = _visit_then_hide(monkeypatch, 4.0, resume_s=3.0)
    done = [e for e in events if e.type == "kunjungan_selesai"]
    assert [e.track_id for e in done] == [1]
    assert done[0].data["meja_s"] == 5.0
    # frame 1–4 "diam" (klasifikasi pertama di frame ke-5, seperti skrip Galang)
    assert done[0].data["diam_s"] == 0.4 and done[0].data["makan_s"] == 4.6
    met, res = step(t, {7: BIG}, {7: ("makan", 0.9)}, {7: np.array([1.0, 0, 0])})
    assert res.labels[7].startswith("ID:1 |") and res.labels[7].endswith("D:0.1s")
    assert met["total_pengunjung"] == 1


def test_galang_timers_follow_real_frame_time_when_host_fps_is_wrong(monkeypatch):
    """Host mengira kamera 1 FPS (DeepStream baru mulai) padahal frame tiap 0,1 dtk:
    timer tetap mengikuti waktu nyata, dan buffer ByteTrack menyesuaikan FPS terukur."""
    zones = [("meja", [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)])]
    mod, step, _, _ = _galang(monkeypatch, zones=zones, fps=1, min_seen_s=0)
    assert mod.tracker.max_frames_lost == 1
    for i in range(100):                                 # 10 dtk nyata
        _, res = step(i * 0.1, {1: BIG})
    d = float(res.labels[1].rsplit("D:", 1)[1].rstrip("s"))
    assert 9.9 <= d <= 10.2
    assert mod.tracker.max_frames_lost >= 7              # ±1 dtk pada ±10 FPS


def test_galang_sends_heatmap_of_foot_points(monkeypatch):
    _mod, step, _, _ = _galang(monkeypatch, min_seen_s=0)
    for i in range(5):
        _, res = step(i * 0.1, {1: BIG, 2: [50, 10, 60, 40]})   # ID 2 terlalu kecil
    assert res.heat is not None and res.heat.sum() == 5
    assert res.heat[70 // 8, 20 // 8] == 5                # kaki (20, 70)


def _restart(monkeypatch, gap_s):
    """Sesi 1: A di meja 5 dtk lalu aplikasi ditutup. Sesi 2 (modul baru) setelah gap_s."""
    import json

    import numpy as np
    zones = [("meja", [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)])]
    mod1, step1, _, _ = _galang(monkeypatch, zones=zones, min_seen_s=1.0)
    mod1.reid = True
    a = np.array([1.0, 0, 0])
    t = 100.0
    while t < 104.95:
        step1(t, {1: BIG}, {1: ("makan", 0.9)}, {1: a})
        t += 0.1
    state = json.loads(json.dumps(mod1.suspend(t)))      # host menyimpan sebagai JSON
    mod2, step2, events2, _ = _galang(monkeypatch, zones=zones, min_seen_s=1.0)
    mod2.reid = True
    mod2.resume(state, gap_s)
    return mod2, step2, events2, a


def test_galang_memory_survives_short_restart(monkeypatch):
    """Dibuka lagi 40 dtk kemudian (ts sumber mulai dari 0 lagi): ID 1, timer lanjut, tidak baru."""
    _mod, step, events, a = _restart(monkeypatch, 40.0)
    met, res = step(0.0, {3: BIG}, {3: ("makan", 0.9)}, {3: a})   # frame pertama sesi 2
    assert res.labels[3].startswith("ID:1 | makan") and res.labels[3].endswith("D:5.1s")
    assert met["total_pengunjung"] == 1 and not events
    for i in range(1, 30):                               # orang lain datang: ID 2, bukan 1
        met, res = step(i * 0.1, {3: BIG, 4: [100, 10, 120, 70]},
                        {3: ("makan", 0.9)}, {3: a, 4: np.array([0, 1.0, 0])})
    assert res.labels[4].startswith("ID:2 |") and met["total_pengunjung"] == 2


def test_galang_long_restart_reports_old_visit(monkeypatch):
    """Dibuka lagi 20 menit kemudian: kunjungan lama dilaporkan pada waktu terakhir terlihat;
    orang yang sama tetap dikenali Re-ID (ID 1, bukan pengunjung baru) dengan timer baru
    selama masih dalam ingatan Re-ID."""
    mod, step, events, a = _restart(monkeypatch, 1200.0)
    mod.reid_memory_s = 3600.0                           # galeri Re-ID masih ingat 20 menit
    met, res = step(50.0, {3: BIG}, {3: ("makan", 0.9)}, {3: a})
    done = [e for e in events if e.type == "kunjungan_selesai"]
    assert [e.track_id for e in done] == [1] and done[0].data["meja_s"] == 5.0
    assert abs(done[0].ts - (50.0 - 1200.0 - 0.1)) < 0.2  # = terakhir terlihat, waktu sesi 2
    assert res.labels[3].startswith("ID:1 |") and res.labels[3].endswith("D:0.1s")
    assert met["total_pengunjung"] == 1


def test_galang_total_resets_at_midnight(monkeypatch):
    """Total pengunjung dihitung per hari; nomor ID tetap berlanjut melewati tengah malam."""
    mod, step, _events, _ = _galang(monkeypatch, min_seen_s=0)
    day = ["2026-12-05"]
    monkeypatch.setattr(mod, "_today", lambda: day[0])
    mod.day = day[0]
    for i in range(12):
        met, _ = step(i * 0.1, {1: BIG})
    assert met["total_pengunjung"] == 1
    day[0] = "2026-12-06"
    met, _ = step(1.2, {1: BIG})                         # orang yang sama, sudah hari baru
    assert met["total_pengunjung"] == 0
    for i in range(13, 25):
        met, res = step(i * 0.1, {1: BIG, 2: [100, 10, 120, 70]})
    assert met["total_pengunjung"] == 1 and res.labels[2].startswith("ID:2 |")
    assert res.labels[1].startswith("ID:1 |")            # orang dari kemarin tetap ID 1


def test_galang_ids_restart_from_one_each_day(monkeypatch):
    """Hari baru, kafe kosong: pengunjung pertama hari itu = ID 1 lagi (bukan ID 4)."""
    mod, step, events, _ = _galang(monkeypatch, min_seen_s=0, resume_s=1.0)
    day = ["2026-12-05"]
    monkeypatch.setattr(mod, "_today", lambda: day[0])
    mod.day = day[0]
    t = 0.0
    for tid in (1, 2, 3):                                # tiga tamu bergantian kemarin
        for _ in range(12):
            step(t, {tid: BIG})
            t += 0.1
        t += 5.0
    step(t, {})                                          # semua sudah pergi
    assert mod.next_vid == 4
    day[0] = "2026-12-06"
    for _ in range(12):
        t += 0.1
        met, res = step(t, {9: BIG})
    assert res.labels[9].startswith("ID:1 |") and met["total_pengunjung"] == 1
    assert [e.track_id for e in events if e.type == "pengunjung_baru"] == [1, 2, 3, 1]


def test_galang_restart_next_day_does_not_carry_total(monkeypatch):
    """Ingatan disimpan kemarin: kunjungan boleh lanjut, tapi total hari ini mulai dari 0."""
    import numpy as np
    mod, step, _events, a = _restart(monkeypatch, 40.0)
    mod._restore[0]["day"] = "2000-01-01"
    met, res = step(0.0, {3: BIG}, {3: ("makan", 0.9)}, {3: a})
    assert res.labels[3].startswith("ID:1 |") and met["total_pengunjung"] == 0
    for i in range(1, 30):                               # tamu baru: ID 2 (1 masih dipakai)
        met, res = step(i * 0.1, {3: BIG, 4: [100, 10, 120, 70]},
                        {3: ("makan", 0.9)}, {3: a, 4: np.array([0, 1.0, 0])})
    assert res.labels[4].startswith("ID:2 |") and met["total_pengunjung"] == 1


def test_baseline_module_without_suspend_falls_back_to_close():
    from aio_cctv.core.paths import BUNDLED_MODULES_DIR
    from aio_cctv.modules.manifest import load_manifest
    from aio_cctv.pipeline import Pipeline
    from aio_cctv.zones.models import Profile, SourceConfig

    m = load_manifest(BUNDLED_MODULES_DIR / "baseline")
    pipe = Pipeline(m, Profile(profile_id="p", source=SourceConfig(uri="")), (64, 48), 10,
                    camera_id="uji", inference="deepstream")
    assert pipe.suspend(1.0) is None
    assert pipe.close(1.0) == []
