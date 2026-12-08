"""Temukan kamera di LAN: ONVIF WS-Discovery lalu fallback scan port 554."""
import ipaddress
import socket
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse


def onvif_discover(timeout: int = 3) -> list[dict]:
    from wsdiscovery import QName
    from wsdiscovery.discovery import ThreadedWSDiscovery as WSDiscovery

    wsd = WSDiscovery()
    wsd.start()
    try:
        nvt = QName("http://www.onvif.org/ver10/network/wsdl", "NetworkVideoTransmitter")
        services = wsd.searchServices(types=[nvt], timeout=timeout)
        found = []
        for s in services:
            for xaddr in s.getXAddrs():
                u = urlparse(xaddr)
                found.append({"host": u.hostname, "onvif_port": u.port or 80, "xaddr": xaddr})
        return found
    finally:
        wsd.stop()


ONVIF_PORTS = (80, 8000, 2020, 8899, 8080)          # port ONVIF yang umum dipakai merek kamera


# cara login ONVIF yang dicoba berurutan; kamera berbeda menerima cara yang berbeda
AUTH_MODES = (
    ("ws-digest", {"adjust_time": True}),        # WS-Security digest, jam disamakan ke kamera
    ("ws-digest-jam-pc", {"adjust_time": False}),  # … tanpa penyesuaian jam
    ("http-digest", {"http_digest": True}),      # HTTP Digest (Hikvision/EZVIZ firmware baru)
    ("ws-teks", {"encrypt": False}),             # WS-Security password teks (kamera lama)
)


def onvif_stream_uris(host: str, port: int, user: str, password: str,
                      timeout: float = 6.0, adjust_time: bool = True, encrypt: bool = True,
                      http_digest: bool = False) -> list[dict]:
    """Minta URL RTSP resmi dari kamera (Media.GetStreamUri) — paling andal bila ONVIF aktif.

    Hasil: [{profile, uri, resolution: (w, h) | None}] tanpa kredensial di URI."""
    from onvif import ONVIFCamera
    from zeep.transports import Transport

    session = None
    if http_digest:
        import requests
        from requests.auth import HTTPDigestAuth
        session = requests.Session()
        session.auth = HTTPDigestAuth(user, password)
    cam = ONVIFCamera(host, port, user, password, adjust_time=adjust_time, encrypt=encrypt,
                      transport=Transport(session=session, timeout=timeout,
                                          operation_timeout=timeout))
    media = cam.create_media_service()
    uris = []
    for prof in media.GetProfiles():
        req = media.create_type("GetStreamUri")
        req.ProfileToken = prof.token
        req.StreamSetup = {"Stream": "RTP-Unicast", "Transport": {"Protocol": "RTSP"}}
        uri = strip_credentials(media.GetStreamUri(req).Uri)
        enc = getattr(prof, "VideoEncoderConfiguration", None)
        res = getattr(enc, "Resolution", None) if enc else None
        uris.append({"profile": prof.Name, "uri": uri,
                     "resolution": (res.Width, res.Height) if res else None})
    return uris


def strip_credentials(uri: str) -> str:
    """Buang user:password@ bila kamera menyertakannya (kredensial disimpan di keyring)."""
    from urllib.parse import urlsplit, urlunsplit
    u = urlsplit(uri)
    return urlunsplit((u.scheme, u.netloc.rsplit("@", 1)[-1], u.path, u.query, u.fragment))


def pick_stream(uris: list[dict], stream: str) -> dict:
    """main → profil beresolusi terbesar, sub → terkecil (tanpa resolusi: urutan kamera)."""
    def area(d):
        r = d.get("resolution")
        return r[0] * r[1] if r else 0
    if not any(area(d) for d in uris):
        return uris[0] if stream == "main" or len(uris) == 1 else uris[1]
    return (max if stream == "main" else min)(uris, key=area)


def _is_auth_error(msg: str) -> bool:
    m = msg.lower()
    return any(k in m for k in ("auth", "401", "credential", "password", "not permitted"))


def _is_network_error(msg: str) -> bool:
    m = msg.lower()
    return any(k in m for k in ("max retries", "timed out", "timeout", "refused", "unreachable",
                                "no route", "name or service"))


def onvif_find_stream(host: str, user: str, password: str, ports=None) -> dict:
    """Coba tiap port ONVIF dengan beberapa cara login; kembalikan {port, auth, uris} dari yang
    pertama berhasil. Gagal semua → RuntimeError berisi alasan asli (tanpa password)."""
    auth_fail: list[str] = []
    last = "tidak ada port ONVIF yang menjawab"
    for port in dict.fromkeys(ports or ONVIF_PORTS):
        for name, opts in AUTH_MODES:
            try:
                uris = onvif_stream_uris(host, port, user, password, **opts)
            except Exception as e:  # noqa: BLE001 — port salah, auth gagal, timeout
                msg = f"{type(e).__name__}: {e}"
                if _is_network_error(msg):          # port ini tidak melayani: port berikutnya
                    last = f"port {port}: {msg}"
                    break
                if _is_auth_error(msg):             # coba cara login berikutnya
                    auth_fail.append(f"port {port} {name}: {msg[:160]}")
                    continue
                last = f"port {port} {name}: {msg}"
                continue
            if uris:
                return {"port": port, "auth": name, "uris": uris}
            last = f"port {port}: kamera tidak punya profil video"
            break
    if auth_fail:
        raise RuntimeError("ONVIF menolak login dengan semua cara yang dicoba. "
                           "Detail terakhir — " + auth_fail[-1])
    raise RuntimeError(last)


def scan_rtsp_port(cidr: str, port: int = 554, timeout: float = 0.4) -> list[str]:
    """Fallback untuk kamera tanpa ONVIF: cari host yang membuka port RTSP."""
    def check(ip: str) -> str | None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            return ip if s.connect_ex((ip, port)) == 0 else None

    hosts = [str(h) for h in ipaddress.ip_network(cidr, strict=False).hosts()]
    with ThreadPoolExecutor(max_workers=64) as ex:
        return [ip for ip in ex.map(check, hosts) if ip]
