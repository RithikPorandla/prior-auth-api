"""Version 1 API router mounting all five persona-isolated namespaces under `/api/v1`."""

from fastapi import APIRouter

from app.api.v1.admins import router as admins_router
from app.api.v1.auditors import router as auditors_router
from app.api.v1.members import router as members_router
from app.api.v1.providers import router as providers_router
from app.api.v1.reviewers import router as reviewers_router

v1_router = APIRouter(prefix="/api/v1")
v1_router.include_router(members_router)
v1_router.include_router(providers_router)
v1_router.include_router(reviewers_router)
v1_router.include_router(admins_router)
v1_router.include_router(auditors_router)

__all__ = ["v1_router"]
