"""Static bearer authentication for the loopback member MCP service."""

from __future__ import annotations

import hmac
import os

from mcp.server.auth.provider import AccessToken

TOKEN_ENV = "SIGNALDESK_MCP_TOKEN"
MIN_TOKEN_LENGTH = 32
SCOPES = ["signaldesk:read"]


def token_from_environment() -> str:
    token = os.environ.get(TOKEN_ENV, "").strip()
    if len(token) < MIN_TOKEN_LENGTH:
        raise RuntimeError(f"{TOKEN_ENV} must contain at least {MIN_TOKEN_LENGTH} characters")
    return token


class StaticTokenVerifier:
    """Constant-time verifier for one dedicated member-gateway credential."""

    def __init__(self, expected_token: str) -> None:
        if len(expected_token) < MIN_TOKEN_LENGTH:
            raise ValueError("expected token is too short")
        self._expected_token = expected_token

    async def verify_token(self, token: str) -> AccessToken | None:
        if not token or not hmac.compare_digest(token, self._expected_token):
            return None
        return AccessToken(
            token=token,
            client_id="signaldesk-member",
            subject="signaldesk-member",
            scopes=SCOPES,
        )
