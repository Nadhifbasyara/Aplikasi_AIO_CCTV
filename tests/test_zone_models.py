import pytest
from pydantic import ValidationError

from aio_cctv.zones.models import Profile, SourceConfig, Zone, to_normalized, to_pixels


def test_roundtrip(tmp_path):
    p = Profile(profile_id="t", source=SourceConfig(uri="x.mp4"),
                zones=[Zone(id="z1", name="A", polygon=[(0, 0), (1, 0), (1, 1)])])
    f = tmp_path / "p.json"
    p.save(f)
    assert Profile.load(f) == p


def test_polygon_min_points():
    with pytest.raises(ValidationError):
        Zone(id="z", name="x", polygon=[(0, 0), (1, 1)])


def test_out_of_range():
    with pytest.raises(ValidationError):
        Zone(id="z", name="x", polygon=[(0, 0), (1.2, 0), (1, 1)])


def test_pixel_conversion_is_resolution_independent():
    norm = to_normalized([(0, 0), (1279, 719)], 1280, 720)
    assert to_pixels(norm, 640, 360).tolist() == [[0, 0], [639, 359]]


def test_error_messages_never_carry_camera_passwords():
    """Pesan error PyAV/ffprobe memuat URL lengkap; semua jalur tampil/log wajib menyamarkan."""
    from aio_cctv.gui.utils import friendly_error
    from aio_cctv.sources.url_builder import mask
    raw = "Server returned 400 Bad Request: 'rtsp://ceits:R4has1a%21@10.0.0.1:8554/live'"
    assert "R4has1a" not in mask(raw) and "rtsp://ceits:****@10.0.0.1" in mask(raw)
    assert "R4has1a" not in friendly_error(raw)


def test_dvr_channel_urls_and_masking():
    from aio_cctv.gui.camera_manager import CameraConfig, build_source_uri
    from aio_cctv.sources.url_builder import build_url, has_channels, mask

    assert has_channels("hikvision") and has_channels("dahua") and not has_channels("tapo")
    assert build_url("hikvision", "192.0.2.10", "u", "p", "main", channel=12).endswith(
        "/Streaming/Channels/1201")
    assert build_url("hikvision", "192.0.2.10", "u", "p", "sub", channel=3).endswith(
        "/Streaming/Channels/302")
    assert "channel=4&subtype=1" in build_url("dahua", "192.0.2.10", "u", "p", "sub", channel=4)
    assert "channel=2&stream=0" in build_url("xmeye", "192.0.2.10", "u", "rahasia", "main",
                                             channel=2)
    assert build_url("tapo", "192.0.2.10", "u", "p", "sub", channel=5).endswith("/stream2")
    assert build_url("ezviz", "192.0.2.10", "admin", "ABCDEF", "main") == \
        "rtsp://admin:ABCDEF@192.0.2.10:554/h264/ch1/main/av_stream"
    assert build_url("ezviz", "192.0.2.10", "admin", "x", "sub").endswith("/h264/ch1/sub/av_stream")
    assert not has_channels("ezviz")
    cam = CameraConfig("uji-dvr", "DVR CH2", "dahua", host="192.0.2.10", user="admin", channel=2)
    uri = build_source_uri(cam, "rahasia")
    assert "channel=2" in uri and "rahasia" not in mask(uri)
    # cameras.json lama tanpa kunci channel/device tetap terbaca
    assert CameraConfig("uji-lama", "Lama", "hikvision").channel == 1


def test_onvif_stream_pick_and_port_fallback(monkeypatch):
    """ONVIF: kredensial dibuang dari URI, main/sub memilih profil, port dicoba berurutan."""
    import pytest

    from aio_cctv.sources import discovery as d

    assert d.strip_credentials("rtsp://admin:X@192.0.2.5:554/ch1/main") == \
        "rtsp://192.0.2.5:554/ch1/main"
    uris = [{"profile": "sub", "uri": "rtsp://h/s", "resolution": (640, 360)},
            {"profile": "main", "uri": "rtsp://h/m", "resolution": (1920, 1080)}]
    assert d.pick_stream(uris, "main")["profile"] == "main"
    assert d.pick_stream(uris, "sub")["profile"] == "sub"

    tried = []

    def fake(host, port, user, password, **_):
        tried.append(port)
        if port != 8000:
            raise ConnectionError("Connection refused")
        return uris
    monkeypatch.setattr(d, "onvif_stream_uris", fake)
    res = d.onvif_find_stream("192.0.2.5", "admin", "x", [80, 80, 8000, 2020])
    assert res["port"] == 8000 and tried == [80, 8000]

    modes = []

    def denied(host, port, user, password, **opts):
        modes.append(opts)
        raise RuntimeError("Sender not Authorized")
    monkeypatch.setattr(d, "onvif_stream_uris", denied)
    with pytest.raises(RuntimeError, match="menolak login.*Detail"):
        d.onvif_find_stream("192.0.2.5", "admin", "salah", [80])
    assert len(modes) == len(d.AUTH_MODES)               # semua cara login dicoba

    def digest_only(host, port, user, password, **opts):
        if not opts.get("http_digest"):
            raise RuntimeError("HTTP 401 Unauthorized")
        return uris
    monkeypatch.setattr(d, "onvif_stream_uris", digest_only)
    assert d.onvif_find_stream("192.0.2.5", "admin", "x", [80])["auth"] == "http-digest"
