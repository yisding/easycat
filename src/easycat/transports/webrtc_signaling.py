"""The WebRTC signaling routes and the browser client next to them.

:class:`WebRTCSignalingHandlers` answers config, stats, health, root and CORS
requests for both the single-peer :class:`~easycat.transports.webrtc.WebRTCTransport`
and the multi-session :class:`~easycat.server.browser.WebRTCRoutes`. Each owner
negotiates ``/offer`` itself, because it differs between them.

aiohttp is never imported here: the owner passes its ``web`` module in, so the
``browser`` extra stays optional.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode

from easycat._internal.auth import (
    MISSING_TOKEN_MESSAGE,
    AuthPolicy,
    AuthReason,
    from_aiohttp_request,
)
from easycat._internal.net import is_loopback_host
from easycat.transports.webrtc_config import (
    _CORS_ALLOW_HEADERS,
    _CORS_ALLOW_METHODS,
    WebRTCTransportConfig,
    sanitize_webrtc_base,
)
from easycat.transports.webrtc_stats import (
    WebRTCStatsState,
    append_webrtc_stats_record,
    sanitize_webrtc_stats_snapshot,
)

logger = logging.getLogger(__name__)


def _origin_matches_request(origin: str, request: Any) -> bool:
    """Return whether ``origin`` equals the request's own ``scheme://host``."""
    scheme = getattr(request, "scheme", None)
    host = getattr(request, "host", None)
    if not scheme or not host:
        return False
    return origin.rstrip("/") == f"{scheme}://{host}"


class WebRTCSignalingHandlers:
    """The signaling routes of one server. Only ``/offer`` needs a peer connection.

    Without an ``auth`` policy the routes are open. ``health_payload`` builds the body
    of ``/health``.
    """

    def __init__(
        self,
        config: WebRTCTransportConfig,
        *,
        web: Any,
        auth: AuthPolicy | None,
        health_payload: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self._config = config
        self._web = web
        self._auth = auth
        self._stats = WebRTCStatsState()
        self._health_payload = health_payload
        self._has_bundled_client = False

    # ── Registration ──────────────────────────────────────────────────

    def register(self, app: Any, *, offer: Callable[[Any], Awaitable[Any]]) -> None:
        """Add every route and the browser client to ``app``. ``offer`` answers ``/offer``."""
        app.router.add_post("/offer", offer)
        app.router.add_post("/stats", self.handle_stats)
        app.router.add_get("/config", self.handle_config)
        app.router.add_get("/health", self.handle_health)
        for path in ("/offer", "/stats", "/config"):
            app.router.add_options(path, self.handle_cors_preflight)
        # The root redirect comes before the catch-all static mount.
        app.router.add_get("/", self.handle_root)
        self._add_static_client(app)

    def _add_static_client(self, app: Any) -> None:
        """Serve ``static_dir``, or the bundled browser client, from ``/``."""
        static_dir = self._config.static_dir
        if static_dir == WebRTCTransportConfig._USE_BUNDLED:
            static_dir = WebRTCTransportConfig._BUNDLED_STATIC_DIR
        if static_dir is None:
            return
        static_path = Path(static_dir)
        if not static_path.is_dir():
            logger.warning(
                "Configured static_dir '%s' does not exist or is not a directory; "
                "static file serving is disabled",
                static_path,
            )
            return
        self._has_bundled_client = (static_path / "webrtc_client.html").is_file()
        app.router.add_static("/", static_path)
        logger.info("Serving static files from %s", static_path)

    # ── Responses ─────────────────────────────────────────────────────

    def json_response(self, request: Any, payload: dict[str, Any], *, status: int = 200) -> Any:
        """Answer ``request`` with JSON and its CORS headers."""
        return self._web.Response(
            status=status,
            text=json.dumps(payload),
            content_type="application/json",
            headers=self.cors_headers(request),
        )

    def unauthorized_response(self, request: Any) -> Any:
        return self.json_response(request, {"error": MISSING_TOKEN_MESSAGE}, status=401)

    def cors_headers(self, request: Any) -> dict[str, str]:
        """Build CORS headers for ``request`` from ``config.cors_allowed_origins``."""
        origin = getattr(request, "headers", {}).get("Origin")
        if not origin:
            return {}
        configured_origins = self._config.cors_allowed_origins
        if isinstance(configured_origins, str):
            configured_origins = (configured_origins,)
        allowed = {item.rstrip("/") for item in configured_origins}
        if "*" in allowed:
            allowed_origin = "*"
        elif origin.rstrip("/") in allowed or _origin_matches_request(origin, request):
            allowed_origin = origin
        else:
            return {}
        return {
            "Access-Control-Allow-Origin": allowed_origin,
            "Access-Control-Allow-Methods": _CORS_ALLOW_METHODS,
            "Access-Control-Allow-Headers": _CORS_ALLOW_HEADERS,
        }

    # ── Auth (unified AuthPolicy) ─────────────────────────────────────

    def authorized(self, request: Any) -> bool:
        return self.auth_reason(request) == "allowed"

    def auth_reason(self, request: Any) -> AuthReason:
        if self._auth is None:
            return "allowed"
        return self._auth.authorize(from_aiohttp_request(request)).reason

    # ── ICE ───────────────────────────────────────────────────────────

    def ice_servers_as_dicts(
        self,
        *,
        include_credentials: bool,
        browser_safe: bool = False,
    ) -> list[dict[str, Any]]:
        """Serialize configured ICE servers to plain dictionaries.

        With ``browser_safe=True``, omit TURN URLs unless their complete
        credentials are explicitly included: credential-less TURN makes browser
        ``RTCPeerConnection`` construction fail. The default full serialization
        keeps incomplete TURN entries available to the server peer.
        """
        result: list[dict[str, Any]] = []
        for srv in self._config.ice_servers:
            has_complete_credentials = bool(srv.username and srv.credential)
            expose_turn = include_credentials and has_complete_credentials
            urls = [
                url
                for url in srv.urls
                if not browser_safe
                or expose_turn
                or url.partition(":")[0].lower() not in {"turn", "turns"}
            ]
            if not urls:
                continue
            entry: dict[str, Any] = {"urls": urls}
            if include_credentials and (not browser_safe or expose_turn):
                if srv.username:
                    entry["username"] = srv.username
                if srv.credential:
                    entry["credential"] = srv.credential
            result.append(entry)
        return result

    # ── Stats ─────────────────────────────────────────────────────────

    def stats_write_permitted(self, request: Any) -> bool:
        """Return whether ``request`` may append to the stats file.

        Without an auth policy only a page of a loopback server may, so that no
        public server lets strangers write to the disk.
        """
        if self._auth is not None:
            return self.authorized(request)
        if not is_loopback_host(self._config.host):
            return False
        origin = getattr(request, "headers", {}).get("Origin")
        return bool(origin and _origin_matches_request(origin, request))

    def stats_quota_error(self, stats_path: Path, snapshot: dict[str, object]) -> str | None:
        """Per-server rate-limit / size / record quota check."""
        now = time.monotonic()
        window_start = now - 60.0
        request_times = self._stats.request_times
        while request_times and request_times[0] < window_start:
            request_times.popleft()

        max_requests = self._config.stats_max_requests_per_minute
        if max_requests >= 0 and len(request_times) >= max_requests:
            return "WebRTC stats rate limit exceeded"

        encoded = json.dumps(snapshot, sort_keys=True) + "\n"
        current_size = stats_path.stat().st_size if stats_path.exists() else 0
        max_bytes = self._config.stats_max_file_bytes
        if max_bytes >= 0 and current_size + len(encoded.encode("utf-8")) > max_bytes:
            return "WebRTC stats artifact size limit exceeded"

        max_records = self._config.stats_max_records
        if max_records >= 0:
            # The count is cached per server and advanced by this process's own
            # writes (avoiding a full-file recount per request). If the artifact
            # was rotated/removed externally, drop the stale cache so an empty
            # file doesn't keep returning 429 until the process restarts.
            if not stats_path.exists():
                self._stats.record_count = 0
            elif self._stats.record_count is None:
                with stats_path.open("r", encoding="utf-8") as handle:
                    self._stats.record_count = sum(1 for _ in handle)
            if self._stats.record_count >= max_records:
                return "WebRTC stats artifact record limit exceeded"

        return None

    def record_stats_write(self) -> None:
        self._stats.request_times.append(time.monotonic())
        if self._stats.record_count is not None:
            self._stats.record_count += 1

    # ── Handlers ──────────────────────────────────────────────────────

    async def handle_config(self, request: Any) -> Any:
        """``GET /config`` — browser-safe ICE servers; TURN is explicit opt-in."""
        if not self.authorized(request):
            return self.unauthorized_response(request)
        ice_servers = self.ice_servers_as_dicts(
            include_credentials=self._config.expose_ice_credentials,
            browser_safe=True,
        )
        return self.json_response(request, {"iceServers": ice_servers})

    async def handle_stats(self, request: Any) -> Any:
        """``POST /stats`` — sanitize + (optionally) persist a stats snapshot."""
        if not self.authorized(request):
            return self.unauthorized_response(request)
        try:
            payload = await request.json()
            snapshot = sanitize_webrtc_stats_snapshot(payload)
        except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            return self.json_response(
                request, {"error": f"Invalid WebRTC stats payload: {exc}"}, status=400
            )

        if self._config.stats_path:
            if not self.stats_write_permitted(request):
                return self.json_response(
                    request,
                    {
                        "error": (
                            "WebRTC stats collection requires a bearer token for non-loopback "
                            "servers or a same-origin loopback validation request"
                        )
                    },
                    status=403,
                )
            stats_path = Path(self._config.stats_path)
            # Hold the per-server lock across check + append + counter update:
            # ``to_thread`` yields the loop, and without the lock concurrent
            # posts all observe the same pre-write counters / file size and
            # append together, exceeding the configured quotas.
            async with self._stats.write_lock:
                quota_error = self.stats_quota_error(stats_path, snapshot)
                if quota_error is not None:
                    return self.json_response(request, {"error": quota_error}, status=429)
                await asyncio.to_thread(append_webrtc_stats_record, stats_path, snapshot)
                self.record_stats_write()

        return self.json_response(request, {"status": "ok"})

    async def handle_health(self, request: Any) -> Any:
        """``GET /health`` — the caller-supplied payload (defaults to ``status: ok``)."""
        payload = self._health_payload() if self._health_payload is not None else {"status": "ok"}
        return self.json_response(request, payload)

    async def handle_root(self, request: Any) -> Any:
        """``GET /`` — redirect to the bundled client, else a JSON endpoint hint.

        A sanitized same-origin ``?webrtc=`` prefix (for a reverse proxy that
        serves this app under a path) is preserved and a cross-origin value
        dropped. ``?token=`` is dropped too, so the redirect does not copy a
        secret into another request or browser-history entry.
        """
        if self._has_bundled_client:
            location = "/webrtc_client.html"
            query_string = getattr(request, "query_string", "")
            params: list[tuple[str, str]] = []
            user_base = ""
            for key, value in parse_qsl(query_string, keep_blank_values=True):
                if key == "webrtc":
                    if not user_base:
                        user_base = value
                    continue
                if key == "token":
                    continue
                params.append((key, value))
            base = sanitize_webrtc_base(user_base)
            if base:
                params.append(("webrtc", base))
            if params:
                location = f"{location}?{urlencode(params, doseq=True, safe='/')}"
            raise self._web.HTTPFound(location)
        return self.json_response(
            request,
            {
                "service": "easycat-webrtc-signaling",
                "endpoints": ["/offer", "/stats", "/config", "/health"],
                "note": (
                    "Set WebRTCTransportConfig.static_dir to serve "
                    "the demo browser client from this server."
                ),
            },
        )

    async def handle_cors_preflight(self, request: Any) -> Any:
        return self._web.Response(headers=self.cors_headers(request))
