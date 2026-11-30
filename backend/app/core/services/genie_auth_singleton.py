"""One GenieAuthClient per user_psid, reused across calls so its in-memory
token/passvalue caches (see genie_auth_client.py) actually do something —
without this, every call site would build a fresh client (and therefore a
fresh token) on every request.
"""
from __future__ import annotations

from functools import lru_cache

from app.core.config import get_settings
from app.core.services.genie_auth_client import GenieAuthClient, GenieAuthConfig


@lru_cache(maxsize=256)
def get_genie_auth_client(user_psid: str) -> GenieAuthClient:
    settings = get_settings()
    cfg = GenieAuthConfig(
        base_url=settings.GenieAuthAPIBaseURL,
        user_psid=user_psid,
        timeout_sec=settings.GENIE_AUTH_TIMEOUT_SEC,
        verify_ssl=settings.GENIE_AUTH_VERIFY_SSL,
        token_ttl_sec=settings.GENIE_AUTH_TOKEN_TTL_SEC,
        passvalue_ttl_sec=settings.GENIE_AUTH_PASSVALUE_TTL_SEC,
    )
    return GenieAuthClient(cfg)


def clear_genie_auth_cache() -> None:
    get_genie_auth_client.cache_clear()
