"""HTTP middleware for X-Request-ID correlation, HIPAA headers, and zero-PHI access logs."""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from typing import Any
from uuid import uuid4

from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.logging import bind_log_context, clear_log_context, get_logger

logger = get_logger(__name__)

REQUEST_ID_HEADER = "X-Request-ID"
REQUEST_ID_PATTERN: re.Pattern[str] = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

HIPAA_SECURITY_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "X-Content-Type-Options": "nosniff",
}


def resolve_correlation_id(raw_value: str | None) -> str:
    """Validate an inbound X-Request-ID header against the safe allowlist or mint a UUIDv4."""
    if raw_value is not None:
        candidate = raw_value.strip()
        if REQUEST_ID_PATTERN.fullmatch(candidate):
            return candidate
    return str(uuid4())


def extract_or_generate_correlation_id(request: Request) -> str:
    """Return the bound request correlation ID, falling back to header validation or UUIDv4."""
    existing = getattr(request.state, "correlation_id", None)
    if isinstance(existing, str) and REQUEST_ID_PATTERN.fullmatch(existing):
        return existing
    correlation_id = resolve_correlation_id(request.headers.get(REQUEST_ID_HEADER))
    request.state.correlation_id = correlation_id
    return correlation_id


def resolve_route_template(scope: Mapping[str, Any], path: str) -> str:
    """Resolve the full parameterized route template without leaking path parameter values."""
    route = scope.get("route")
    route_path = getattr(route, "path", None)
    if not isinstance(route_path, str) or not route_path:
        return path
    static_head = route_path.split("{", 1)[0].rstrip("/")
    if static_head and not path.startswith(static_head):
        idx = path.find(static_head)
        if idx > 0:
            return f"{path[:idx]}{route_path}"
    return route_path


def apply_response_security_headers(
    headers: MutableHeaders | dict[str, str],
    *,
    correlation_id: str,
    path: str,
) -> None:
    """Attach X-Request-ID to every response and HIPAA no-cache headers to all /api/ responses."""
    headers[REQUEST_ID_HEADER] = correlation_id
    if path.startswith("/api/"):
        for key, value in HIPAA_SECURITY_HEADERS.items():
            headers[key] = value


class RequestContextMiddleware:
    """Pure ASGI middleware enforcing X-Request-ID, HIPAA headers, and one zero-PHI access log.

    Implemented as pure ASGI (rather than BaseHTTPMiddleware) so request bodies are never
    buffered twice, streaming stays intact, and unhandled exceptions propagate cleanly to
    ServerErrorMiddleware.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        correlation_id = resolve_correlation_id(headers.get(REQUEST_ID_HEADER))
        path = str(scope.get("path", ""))
        method = str(scope.get("method", ""))

        state = scope.setdefault("state", {})
        state["correlation_id"] = correlation_id

        clear_log_context()
        bind_log_context(correlation_id=correlation_id)

        start = time.perf_counter()
        status_code = 500

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                mutable_headers = MutableHeaders(scope=message)
                apply_response_security_headers(
                    mutable_headers,
                    correlation_id=correlation_id,
                    path=path,
                )
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            duration_ms = round((time.perf_counter() - start) * 1000.0, 2)
            route_template = resolve_route_template(scope, path)
            actor = scope.get("state", {}).get("actor")
            actor_user_id = str(actor.user_id) if actor is not None else None
            actor_role = actor.role.value if actor is not None else None

            # Strictly SAFE_LOG_KEYS only: never log query parameters or request/response bodies.
            logger.info(
                "http.request",
                http_method=method,
                route_template=route_template,
                status_code=status_code,
                duration_ms=duration_ms,
                correlation_id=correlation_id,
                actor_user_id=actor_user_id,
                actor_role=actor_role,
            )
            clear_log_context()
