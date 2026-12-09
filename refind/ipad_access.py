"""Pair an iPad and restrict LAN clients to the tablet interface."""

import hashlib
from ipaddress import ip_address, ip_network
import re
import secrets
from urllib.parse import urlsplit

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse


COOKIE = "refind_ipad_session"
REQUEST_HEADER = "x-refind-ipad"
SAFE_METHODS = {"GET", "HEAD"}
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
LAN_NETWORKS = tuple(ip_network(net) for net in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7",
))
PUBLIC_ASSET = re.compile(r"/static/(?:ipad(?:-[A-Za-z0-9_-]+)?\.(?:js|css|svg|png|webmanifest)|control\.(?:js|css)|style\.css)")
MOBILE_IMAGE = re.compile(r"/media/mobile/(?:demo-v1|[a-f0-9]{12})/[a-f0-9]{32}\.jpg")
TEACH_IMAGE = re.compile(r"/media/teach/[a-f0-9]{32}\.jpg")
TABLET_READS = {"/api/mobile/status", "/api/mobile/frame", "/api/frame.jpg", "/api/items"}
TABLET_READS |= {"/api/teach/map", "/api/status"}
TABLET_READS |= {"/api/teach/calibration/status", "/api/teach/turn/status", "/api/teach/geometry"}
TABLET_READS |= {"/api/auto-search/status", "/api/earbud-demo/status", "/api/table-survey/status", "/api/table-survey/markers"}
TABLET_CONTROLS = {f"/api/mobile/{action}" for action in ("survey", "find", "return", "stop")}
TABLET_CONTROLS |= {f"/api/teach/{action}" for action in ("select", "checkpoint", "motion", "stop", "transport", "telemetry", "ack")}
TABLET_CONTROLS |= {"/api/assist/observe", "/api/assist/step"}
TABLET_CONTROLS |= {f"/api/table-survey/{action}" for action in ("calibrate", "boundary", "edge", "plan", "start", "floor-camera", "position")}
TABLET_CONTROLS |= {"/api/auto-search/start", "/api/auto-search/stop", "/api/earbud-demo/start"}
TABLET_CONTROLS |= {"/api/teach/calibration/start", "/api/teach/calibration/cancel",
                    "/api/teach/turn/start", "/api/teach/turn/confirm", "/api/teach/turn/cancel"}


def _ip(host):
    try:
        address = ip_address(host)
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def _private_host(host):
    address = _ip(host)
    return address is not None and any(address in network for network in LAN_NETWORKS)


def local_peer(request):
    if request.client is None:
        return False
    host = request.client.host
    address = _ip(host)
    return host == "testclient" or (address is not None and address.is_loopback)


def _origin(value):
    try:
        url = urlsplit(value)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
                or url.path or url.query or url.fragment):
            return None
        port = url.port if url.port is not None else (80 if url.scheme == "http" else 443)
        return url.scheme, url.hostname, port
    except ValueError:
        return None


def request_origin(request):
    hosts = request.headers.getlist("host")
    if len(hosts) != 1 or any(character in hosts[0] for character in " /\\?#\t\r\n"):
        return None
    return _origin(f"{request.scope['scheme']}://{hosts[0]}")


def same_origin(request):
    origin = request_origin(request)
    origins = request.headers.getlist("origin")
    fetch_sites = request.headers.getlist("sec-fetch-site")
    return (origin is not None and len(origins) <= 1 and len(fetch_sites) <= 1
            and (not origins or _origin(origins[0]) == origin)
            and (not fetch_sites or fetch_sites[0] in {"same-origin", "none"}))


def tablet_request(request):
    return request.headers.getlist(REQUEST_HEADER) == ["1"] and same_origin(request)


def local_control(request):
    origin = request_origin(request)
    return bool(local_peer(request) and origin and origin[1] in LOCAL_HOSTS and same_origin(request))


def _digest(value):
    return hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).digest()


class IPadAccess:
    def __init__(self, token):
        self._token_hash = _digest(token) if isinstance(token, str) and token else None
        self._session = secrets.token_urlsafe(32)
        self._session_hash = _digest(self._session)

    @property
    def enabled(self):
        return self._token_hash is not None

    def matches_token(self, token):
        return (self.enabled and isinstance(token, str) and len(token) <= 512
                and secrets.compare_digest(self._token_hash, _digest(token)))

    def paired(self, request):
        cookie = request.cookies.get(COOKIE, "")
        return (self.enabled and len(cookie) <= 128
                and secrets.compare_digest(self._session_hash, _digest(cookie)))

    def pair_response(self, request):
        response = JSONResponse({"paired": True})
        response.set_cookie(COOKIE, self._session, httponly=True, samesite="strict",
                            secure=request.scope["scheme"] == "https")
        return response


def _deny(status, detail):
    return JSONResponse({"detail": detail}, status_code=status, headers={"Cache-Control": "no-store"})


class IPadMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, *, access):
        super().__init__(app)
        self.access = access

    async def dispatch(self, request, call_next):
        path = request.scope["path"]
        method = request.method
        if not local_peer(request):
            rejection = self._remote_policy(request, path, method)
            if rejection is not None:
                return rejection

        response = await call_next(request)
        if path in ("/ipad", "/control", "/demo") or path.startswith("/api/ipad/") or getattr(request.state, "ipad_authorized", False):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    def _remote_policy(self, request, path, method):
        host = request_origin(request)
        if (not self.access.enabled or request.client is None or not _private_host(request.client.host)
                or not host or not _private_host(host[1])):
            return _deny(403, "此接口仅限本机或已启用的 iPad 局域网。")

        if method in SAFE_METHODS and (path in {"/", "/ipad", "/control", "/demo", "/api/ipad/session"} or PUBLIC_ASSET.fullmatch(path)):
            return None
        if method == "POST" and path == "/api/ipad/pair":
            return None

        read = (method in SAFE_METHODS and (path in TABLET_READS or MOBILE_IMAGE.fullmatch(path) or TEACH_IMAGE.fullmatch(path))
                and same_origin(request))
        control = method == "POST" and path in TABLET_CONTROLS and tablet_request(request)
        control = control or (method == "PUT" and path in ("/api/teach/map", "/api/teach/geometry") and tablet_request(request))
        if not read and not control:
            return _deny(403, "此接口仅限本机。")
        if not self.access.paired(request):
            return _deny(401, "请先配对 iPad。")

        request.state.ipad_authorized = True
        return None
