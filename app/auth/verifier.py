"""Pluggable Bearer JWT verification interface and local HS256 implementation (D-11)."""

from typing import Any, Protocol
from uuid import UUID

import jwt

from app.api.errors import AuthenticationError
from app.auth.context import TokenClaims
from app.domain.enums import Role

_ALLOWED_HMAC_ALGORITHMS: frozenset[str] = frozenset({"HS256", "HS384", "HS512"})


class TokenVerifier(Protocol):
    """Swappable auth boundary (LocalHS256JwtVerifier locally; JWKS verifier in AWS)."""

    def verify(self, token: str) -> TokenClaims: ...


class LocalHS256JwtVerifier:
    """Verifies locally signed HS256 Bearer JWTs with strict claim and algorithm checks."""

    def __init__(
        self,
        secret: str,
        algorithm: str = "HS256",
        issuer: str | None = None,
        audience: str | None = None,
    ) -> None:
        if not secret or not secret.strip():
            raise ValueError("JWT verification secret must be a non-empty string.")
        if algorithm not in _ALLOWED_HMAC_ALGORITHMS:
            raise ValueError(
                f"Unsupported symmetric JWT algorithm {algorithm!r}; "
                f"expected one of {sorted(_ALLOWED_HMAC_ALGORITHMS)}."
            )
        self._secret = secret
        self._algorithm = algorithm
        self._issuer = issuer
        self._audience = audience

    def verify(self, token: str) -> TokenClaims:
        """Verify signature, expiration, issuer/audience, and canonical claims."""
        if not token or not token.strip():
            raise AuthenticationError(
                "Bearer authentication token is missing.",
                code="MISSING_TOKEN",
            )

        decode_kwargs: dict[str, Any] = {
            "key": self._secret,
            "algorithms": [self._algorithm],
            "options": {
                "require": ["sub", "role", "exp", "iat"],
                "verify_signature": True,
                "verify_exp": True,
                "verify_iat": True,
                "verify_iss": self._issuer is not None,
                "verify_aud": self._audience is not None,
            },
        }
        if self._issuer is not None:
            decode_kwargs["issuer"] = self._issuer
        if self._audience is not None:
            decode_kwargs["audience"] = self._audience

        try:
            payload: dict[str, Any] = jwt.decode(token.strip(), **decode_kwargs)
        except jwt.ExpiredSignatureError as exc:
            raise AuthenticationError(
                "Authentication token has expired.",
                code="TOKEN_EXPIRED",
            ) from exc
        except jwt.InvalidSignatureError as exc:
            raise AuthenticationError(
                "Authentication token signature is invalid.",
                code="INVALID_TOKEN_SIGNATURE",
            ) from exc
        except jwt.InvalidIssuerError as exc:
            raise AuthenticationError(
                "Authentication token issuer is invalid.",
                code="INVALID_TOKEN_ISSUER",
            ) from exc
        except jwt.InvalidAudienceError as exc:
            raise AuthenticationError(
                "Authentication token audience is invalid.",
                code="INVALID_TOKEN_AUDIENCE",
            ) from exc
        except jwt.MissingRequiredClaimError as exc:
            raise AuthenticationError(
                "Authentication token is missing one or more required claims.",
                code="MISSING_TOKEN_CLAIMS",
            ) from exc
        except (jwt.DecodeError, jwt.InvalidAlgorithmError) as exc:
            raise AuthenticationError(
                "Authentication token is malformed or uses an unsupported algorithm.",
                code="INVALID_TOKEN",
            ) from exc
        except jwt.InvalidTokenError as exc:
            raise AuthenticationError(
                "Authentication token contains invalid claim values.",
                code="INVALID_TOKEN_CLAIMS",
            ) from exc

        return self._parse_claims(payload)

    @staticmethod
    def _parse_claims(payload: dict[str, Any]) -> TokenClaims:
        raw_sub = payload.get("sub")
        if not isinstance(raw_sub, str):
            raise AuthenticationError(
                "Token 'sub' claim must be a valid UUID string.",
                code="INVALID_TOKEN_CLAIMS",
            )
        try:
            user_id = UUID(raw_sub)
        except ValueError as exc:
            raise AuthenticationError(
                "Token 'sub' claim must be a valid UUID string.",
                code="INVALID_TOKEN_CLAIMS",
            ) from exc

        raw_role = payload.get("role")
        if not isinstance(raw_role, str):
            raise AuthenticationError(
                "Token 'role' claim must be a recognized role string.",
                code="INVALID_TOKEN_CLAIMS",
            )
        try:
            role = Role(raw_role)
        except ValueError as exc:
            raise AuthenticationError(
                "Token 'role' claim is not a recognized Oxbridge role.",
                code="INVALID_TOKEN_CLAIMS",
            ) from exc

        raw_jti = payload.get("jti")
        if raw_jti is not None and not isinstance(raw_jti, str):
            raise AuthenticationError(
                "Token 'jti' claim must be a string when present.",
                code="INVALID_TOKEN_CLAIMS",
            )

        return TokenClaims(user_id=user_id, role=role, jti=raw_jti)
