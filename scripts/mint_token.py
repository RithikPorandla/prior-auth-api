"""Mint local development HS256 Bearer JWTs matching app.config settings.

Examples:
    uv run python scripts/mint_token.py --alias provider-maine
    uv run python scripts/mint_token.py --all
    uv run python scripts/mint_token.py --user-id <uuid> --role reviewer
"""

from __future__ import annotations

import argparse
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import jwt

# Ensure repository root is importable when invoked directly as `python scripts/mint_token.py`.
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.config import get_settings  # noqa: E402
from app.db.seed import SEED_USER_BY_ALIAS, SEED_USERS  # noqa: E402

VALID_ROLES = ("member", "provider_staff", "reviewer", "ops_admin", "auditor")


def mint_jwt(
    *,
    user_id: uuid.UUID,
    role: str,
    ttl_seconds: int | None = None,
) -> str:
    """Mint a signed HS256 JWT containing sub, role, iss, aud, iat, exp, and jti."""
    settings = get_settings()
    ttl = settings.jwt_ttl_seconds if ttl_seconds is None else ttl_seconds
    now_ts = int(datetime.now(UTC).timestamp())
    payload = {
        "sub": str(user_id),
        "role": role,
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
        "iat": now_ts,
        "exp": now_ts + ttl,
        "jti": str(uuid.uuid4()),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Mint local HS256 Bearer JWTs for Oxbridge Prior Authorization API personas.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--alias",
        "--user",
        dest="alias",
        choices=sorted(SEED_USER_BY_ALIAS.keys()),
        help="Seeded persona alias (prints raw JWT for shell piping).",
    )
    mode.add_argument(
        "--all",
        action="store_true",
        help="Print Bearer JWTs for every seeded persona.",
    )
    mode.add_argument(
        "--user-id",
        type=uuid.UUID,
        help="Explicit user UUID (must be paired with --role).",
    )
    parser.add_argument(
        "--role",
        choices=VALID_ROLES,
        help="Role claim when minting with --user-id.",
    )
    parser.add_argument(
        "--ttl",
        type=int,
        default=None,
        help="Override token TTL in seconds (defaults to JWT_TTL_SECONDS).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.all:
        for spec in SEED_USERS:
            token = mint_jwt(user_id=spec.user_id, role=spec.role, ttl_seconds=args.ttl)
            status = "active" if spec.is_active else "INACTIVE"
            cred = f" ({spec.clinical_credential})" if spec.clinical_credential else ""
            print(f"{spec.alias} [{spec.role}{cred}, {status}] user_id={spec.user_id}")
            print(f"  Bearer {token}\n")
        return 0

    if args.alias:
        spec = SEED_USER_BY_ALIAS[args.alias]
        print(mint_jwt(user_id=spec.user_id, role=spec.role, ttl_seconds=args.ttl))
        return 0

    if not args.role:
        parser.error("--user-id requires --role")
    print(mint_jwt(user_id=args.user_id, role=args.role, ttl_seconds=args.ttl))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
