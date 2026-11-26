"""Auditor persona API package (strictly read-only compliance seam, zero mutation routes)."""

from app.api.v1.auditors.router import router

__all__ = ["router"]
