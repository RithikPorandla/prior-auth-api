"""Provider Office persona API package (submissions, idempotency, practice-scoped reads)."""

from app.api.v1.providers.router import router

__all__ = ["router"]
