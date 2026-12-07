"""Genie Auth client — ported verbatim from the production system this was
shared from (screenshots of the real GenieAuthClient/_get_token/_ensure_token/
_refresh_token/get_pass_value), not reinvented. Used by Rule Designer to
resolve a day-partitioned LOOKUP's configured "password env var" field as a
live Genie Auth passkey instead of a server-side OS environment variable —
see day_partitioned_source._resolve_day_partition_password().

Two tokens are in play, each with its own cache:
- a short-lived auth token (GetToken, scoped to one user_psid), cached on
  the client instance for cfg.token_ttl_sec;
- the actual passkey value (PassValue), cached per-passkey for
  cfg.passvalue_ttl_sec (much longer — 12h by default), since it's the
  thing a day-partitioned dry run/evaluation actually needs on every call.

Never logs or persists a resolved passkey value; only the token and
passvalue caches hold anything in memory, and only for their configured TTL.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

import requests

logger = logging.getLogger(__name__)


@dataclass
class GenieAuthConfig:
    base_url: str
    user_psid: str
    timeout_sec: float = 10.0
    verify_ssl: bool = False
    token_ttl_sec: int = 1200
    passvalue_ttl_sec: int = 43200


class GenieAuthClient:
    def __init__(self, cfg: GenieAuthConfig):
        self.cfg = cfg
        self._lock = threading.Lock()

        # token cache
        self._token: Optional[str] = None
        self._token_expiry_ts: float = 0.0

        # passvalue cache: passkey -> (value, expiry_ts)
        self._pass_cache: Dict[str, Tuple[str, float]] = {}

    def _now(self) -> float:
        return time.time()

    def _get_token(self) -> str:
        url = f"{self.cfg.base_url.rstrip('/')}/UserAuthData/GetToken"
        logger.info("Genie Token Call psid=%s verify_ssl=%s", self.cfg.user_psid, self.cfg.verify_ssl)

        started = time.monotonic()
        r = requests.get(
            url,
            params={"UserPSID": self.cfg.user_psid},
            timeout=self.cfg.timeout_sec,
            verify=self.cfg.verify_ssl,
        )
        elapsed = time.monotonic() - started

        logger.info("Genie Token Call status=%s elapsed=%.2fs", r.status_code, elapsed)
        r.raise_for_status()

        token = r.json() if "json" in (r.headers.get("Content-Type") or "").lower() else r.text
        token = str(token).strip().strip('"')
        if not token:
            raise RuntimeError("GenieAuth returned empty token")
        return token

    def _ensure_token(self) -> str:
        now = self._now()
        with self._lock:
            if self._token and now < self._token_expiry_ts:
                return self._token

            self._token = self._get_token()
            self._token_expiry_ts = now + float(self.cfg.token_ttl_sec)
            return self._token

    def _refresh_token(self) -> str:
        now = self._now()
        with self._lock:
            self._token = self._get_token()
            self._token_expiry_ts = now + float(self.cfg.token_ttl_sec)
            return self._token

    def clear_cache(self) -> None:
        with self._lock:
            self._token = None
            self._token_expiry_ts = 0.0
            self._pass_cache.clear()

    def get_pass_value(self, passkey: str) -> str:
        if not passkey:
            raise ValueError("passkey is required")

        now = self._now()

        # 1) serve from cache if valid
        with self._lock:
            hit = self._pass_cache.get(passkey)
            if hit:
                val, exp = hit
                if now < exp:
                    logger.info("Genie PassValue passkey=%s: cache HIT (valid for %.0fs more)", passkey, exp - now)
                    return val
                # expired
                self._pass_cache.pop(passkey, None)

        started = time.monotonic()
        token = self._ensure_token()
        url = f"{self.cfg.base_url.rstrip('/')}/UserAuthData/PassValue"
        r = requests.get(
            url,
            params={"PassKey": passkey},
            headers={"Authorization": f"Bearer {token}"},
            timeout=self.cfg.timeout_sec,
            verify=self.cfg.verify_ssl,
        )

        if r.status_code == 401:
            token = self._refresh_token()
            r = requests.get(
                url,
                params={"PassKey": passkey},
                headers={"Authorization": f"Bearer {token}"},
                timeout=self.cfg.timeout_sec,
                verify=self.cfg.verify_ssl,
            )

        r.raise_for_status()

        value = r.json() if "json" in (r.headers.get("Content-Type") or "").lower() else r.text
        value = str(value).strip().strip('"')

        with self._lock:
            self._pass_cache[passkey] = (value, now + float(self.cfg.passvalue_ttl_sec))

        elapsed = time.monotonic() - started
        logger.info("Genie PassValue passkey=%s: cache MISS — token+fetch took %.2fs (next cached for %ds)",
                    passkey, elapsed, self.cfg.passvalue_ttl_sec)

        return value
