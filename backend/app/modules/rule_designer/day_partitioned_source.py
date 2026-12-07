"""Generic version of the legacy GfxValidator's RiverIndex: a reference
CSV that lives at a different path per COB date (one file per day under a
date-stamped folder) rather than one static uploaded/path reference file
— see LookupConfig.reference_source="day_partitioned" and
workflow_engine._build_indexes(). This module only ever reads; there is
no admin write path (unlike reference_store.py), since the day's file is
produced by whatever external process owns that export, not by Rule
Designer.

Reuses conventions already established in this codebase for the exact
same kind of extract (River/EPE exports, known to vary in encoding and
COB-date format) rather than inventing new ones — see the matching
rationale in rule_usage_service.py, which already cites RiverIndex:
- Same encoding fallback order, for the same reason (RiverIndex's own
  docstring: "River extracts can vary — UTF-8, CP1252, etc.").
- Same lenient COB-date parse (a bare date or a full ISO-ish timestamp).
"""
from __future__ import annotations

import csv
import os
import threading
import time
from datetime import datetime
from itertools import chain
from typing import Dict, List, Optional, Tuple

from app.core.config import get_settings
from app.core.services.genie_auth_singleton import get_genie_auth_client
from app.modules.rule_designer import lookup_engine, reference_store
from app.modules.rule_designer.models import LookupConfig

_ENCODINGS_TO_TRY = ("utf-8-sig", "utf-8", "cp1252", "latin-1")
_MAX_HEADER_SCAN_LINES = 2000

_cache_lock = threading.Lock()
# Keyed by (resolved path, sheet_name, column_range) rather than just the
# path — a CSV day file has only one reading of it, but an xlsx day file
# can be read multiple distinct ways (two unrelated tables on one sheet,
# selected by column_range), so two LOOKUP nodes sharing a day's xlsx file
# with different sheet/column_range must never collide on the same cached
# rows. sheet_name/column_range are both "" for CSV, same as today.
_cache: Dict[Tuple[str, str, str], Tuple[float, List[dict]]] = {}

# Built LookupIndex cache — the actual fix for the per-trade slowdown vs.
# the legacy RiverIndex: that class builds its by_uti dict once per day
# and reuses it for every subsequent trade (O(1) per lookup); without
# this, _build_indexes() would call lookup_engine.build_index() fresh on
# every single evaluate_record() call even though load_day_rows() above
# already has the raw rows cached. Keyed by (resolved path,
# lookup_engine.cache_signature(config)) so two LOOKUP nodes sharing a
# day's file with ANY config difference (join keys, field mappings,
# missing-match handling, ...) never collide — see cache_signature()'s
# own docstring for why this has to be the FULL config, not just the
# join-key shape.
_index_cache_lock = threading.Lock()
_index_cache: Dict[Tuple[str, str], Tuple[float, "lookup_engine.LookupIndex"]] = {}

# Resolved Genie passkey values, keyed by passkey name ALONE — deliberately
# NOT per user_psid. GenieAuthClient's own _pass_cache (genie_auth_client.py)
# is scoped to one client instance, and get_genie_auth_client() hands out one
# instance PER user_psid — so if the user_psid behind a per-day check isn't
# perfectly stable across calls (different actor per request, or simply more
# distinct psids than that lru_cache's maxsize over time), every call gets a
# cold client and re-fetches, even though the day's file is always protected
# by the exact same passkey regardless of who's asking. This cache sits in
# front of that and is shared across every caller: once any user_psid has
# resolved a given passkey, every other call for that SAME passkey — any
# user_psid, any day's file — is served from here with no Genie round trip,
# until it expires. TTL mirrors GENIE_AUTH_PASSVALUE_TTL_SEC (same knob that
# already governs how long GenieAuthClient itself would have kept it).
_pw_cache_lock = threading.Lock()
_pw_cache: Dict[str, Tuple[str, float]] = {}


def parse_day(value: Optional[str]) -> Optional[datetime]:
    """Lenient COB-date parse — a bare date ("2026-09-24") or a full
    ISO-ish timestamp ("2026-09-24T09:28:03", optionally with a trailing
    'Z' or a space instead of 'T'). Anything else -> None rather than
    raising, so one malformed record never breaks the whole lookup."""
    text = (value or "").strip()
    if not text:
        return None
    iso = text.replace("Z", "").replace(" ", "T", 1)
    try:
        return datetime.fromisoformat(iso)
    except ValueError:
        try:
            return datetime.strptime(text[:10], "%Y-%m-%d")
        except ValueError:
            return None


def resolve_path(template: str, day_value: Optional[str]) -> Optional[str]:
    """`template` is a strftime pattern applied directly to the parsed
    day — not a single `{day}` placeholder — so year/month/date can each
    be formatted independently wherever they fall in the path, including
    inside the filename itself:
      "/mnt/river/%Y/%m/%d/All trades.csv"       (nested Y/m/d folders)
      "/mnt/river/%Y/%B/All trades_%Y%m%d.csv"    (full month name folder,
                                                     date embedded in the filename)
      "/mnt/river/%Y-%m-%d/All trades.csv"        (one flat dashed folder)
    Returns None if `day_value` doesn't parse as a date at all."""
    parsed = parse_day(day_value)
    if parsed is None:
        return None
    return parsed.strftime(template)


def _resolve_day_partition_password(passkey: Optional[str], user_psid: str) -> Optional[str]:
    """`day_partition_password_env_var`'s configured value always names a
    Genie Auth passkey now, resolved live and scoped to whoever is running
    this dry run/evaluation/preview — never a plain OS environment
    variable. That tier is replaced outright, not supplemented: a real env
    var of this same name being set on the server makes no difference.
    reference_store.py's own env-var tier (used by static reference files,
    configured separately via /reference-files/configure-source) is
    untouched — this only affects day-partitioned LOOKUP sources.

    Checks `_pw_cache` (keyed by passkey alone, shared across every
    user_psid) before ever reaching GenieAuthClient — the day's passkey is
    the same value no matter which day's file or which user_psid is asking,
    so a warm cache here means a multi-day dry run/batch never re-hits
    Genie after the first day, even if user_psid varies between calls.
    Printed (not logged — see get_day_index()'s own docstring for why) so a
    HIT vs MISS is visible regardless of host logging config."""
    if not passkey:
        return None
    now = time.time()
    with _pw_cache_lock:
        hit = _pw_cache.get(passkey)
        if hit is not None and hit[1] > now:
            print(f"[day_partitioned_source] passkey={passkey!r}: password cache HIT "
                  f"(valid for {hit[1] - now:.0f}s more) — no Genie call made")
            return hit[0]
    started = time.monotonic()
    try:
        value = get_genie_auth_client(user_psid).get_pass_value(passkey)
    except Exception as exc:  # noqa: BLE001 — surfaced as a clear, specific error, never swallowed
        raise ValueError(f"could not retrieve passkey '{passkey}' from Genie Auth: {exc}") from exc
    ttl = get_settings().GENIE_AUTH_PASSVALUE_TTL_SEC
    with _pw_cache_lock:
        _pw_cache[passkey] = (value, now + ttl)
    print(f"[day_partitioned_source] passkey={passkey!r}: password cache MISS — Genie call took "
          f"{time.monotonic() - started:.2f}s (now cached for {ttl}s, shared across every user_psid)")
    return value


def _day_partition_excel_password(
    password_env_var: Optional[str], encrypted_password: Optional[str],
    password: Optional[str], user_psid: str,
) -> Tuple[Optional[str], Optional[str]]:
    """(password, encrypted_password) to actually pass to
    reference_store.parse_xlsx_rows() — mirrors its own
    _resolve_xlsx_password() precedence (password > encrypted_password >
    password_env_var) while never forwarding password_env_var itself
    (which that function would otherwise resolve as a plain OS env var):
    the day-partitioned env-var tier is resolved HERE, via Genie, only
    when neither a one-shot typed password nor a stored encrypted one is
    present — so an existing saved encrypted password keeps working
    exactly as before, and a Genie lookup is never made unless it's
    actually needed."""
    if password or encrypted_password:
        return password, encrypted_password
    if password_env_var:
        return _resolve_day_partition_password(password_env_var, user_psid), None
    return None, None


def _find_header_line(fh, key_columns: List[str]) -> Optional[str]:
    """Scans up to `_MAX_HEADER_SCAN_LINES` lines for the header row,
    skipping any preamble garbage lines real extracts are known to carry
    (generalizes RiverIndex._load_csv's "find the row containing UTI").
    With `key_columns` given, the header row is the first line containing
    any of them (case-insensitive). With none given (peek_columns() has
    no join keys configured yet), falls back to "the first line that
    splits into more than one non-empty field" — good enough to find a
    real header past a one-column preamble message."""
    wanted = {c.upper() for c in key_columns}
    for i, line in enumerate(fh):
        if i >= _MAX_HEADER_SCAN_LINES:
            break
        cols = [c.strip().strip('"') for c in line.split(",")]
        if wanted:
            if any(c.upper() in wanted for c in cols):
                return line
        elif len([c for c in cols if c]) > 1:
            return line
    return None


def _load_csv(path: str, key_columns: List[str]) -> List[dict]:
    """Finds the header row (see `_find_header_line`), then DictReader's
    the rest. Tries each encoding in turn, exactly like RiverIndex.
    Row keys are whitespace-stripped — an ordinary export shape like a
    space after the comma in the header ("UTI, Notional") would otherwise
    produce a row keyed ' Notional', silently never matching a
    hand-configured source_column of "Notional" (the actual reported
    bug: lookup matches, but one enrichment field comes back blank even
    though the column has real data)."""
    last_err: Optional[Exception] = None
    for enc in _ENCODINGS_TO_TRY:
        try:
            with open(path, encoding=enc, newline="") as fh:
                header_line = _find_header_line(fh, key_columns)
                if header_line is None:
                    wanted = {c.upper() for c in key_columns}
                    raise ValueError(f"no header row found containing any of {sorted(wanted)}")
                rows = list(csv.DictReader(chain([header_line], fh)))
                return [{(k.strip() if isinstance(k, str) else k): v for k, v in row.items()} for row in rows]
        except UnicodeDecodeError as exc:
            last_err = exc
            continue
    raise last_err or ValueError(f"could not read {path}")


def _resolved_format(path: str, source_format: Optional[str]) -> str:
    """Explicit `source_format` wins; otherwise infer from the resolved
    path's extension via reference_store._infer_excel_format() — the
    exact same rule a static reference file uses, reused rather than
    duplicated so the two "which format is this" lists (.xlsx/.xlsm/
    .xlsb) can never drift apart."""
    return source_format or reference_store._infer_excel_format(path)  # noqa: SLF001


def load_day_rows(template: str, day_value: Optional[str], key_columns: List[str], *,
                   source_format: Optional[str] = None, sheet_name: Optional[str] = None,
                   column_range: Optional[str] = None, password_env_var: Optional[str] = None,
                   encrypted_password: Optional[str] = None, user_psid: str = "") -> List[dict]:
    """Rows for the file `day_value` resolves to, cached per (resolved
    path, mtime) so repeated records for the same day — in one batch, or
    across dry runs — never re-read the file from disk. Returns []
    (never raises) when the day doesn't parse or the file doesn't exist —
    that record's lookup simply misses, handled the same as any other
    unmatched record by lookup_engine.apply_lookup()'s missing_strategy.

    A day's file can be a password-protected .xlsx/.xlsm/.xlsb with two
    unrelated tables on one sheet, exactly like a static reference file —
    the Excel-only keyword args are passed straight through to
    reference_store.parse_xlsx_rows(), which already owns that logic;
    this function only decides CSV vs Excel (and which Excel format) and
    owns the per-day cache."""
    path = resolve_path(template, day_value)
    if path is None or not os.path.exists(path):
        return []
    cache_key = (path, sheet_name or "", column_range or "")
    mtime = os.path.getmtime(path)
    with _cache_lock:
        cached = _cache.get(cache_key)
        if cached is not None and cached[0] == mtime:
            return cached[1]
    fmt = _resolved_format(path, source_format)
    if fmt != "csv":
        # _resolve_day_partition_password() (inside here) prints its own
        # cache HIT/MISS + timing — isolating "time spent getting the
        # password" from "time spent decrypting/parsing the file" below,
        # since get_day_index()'s own timing print lumps both together and
        # can't otherwise tell a slow Genie round trip apart from a slow
        # xlsx decrypt.
        resolved_password, resolved_encrypted = _day_partition_excel_password(
            password_env_var, encrypted_password, None, user_psid,
        )
        parse_started = time.monotonic()
        rows = reference_store.parse_xlsx_rows(
            path, sheet_name, column_range,
            encrypted_password=resolved_encrypted, password=resolved_password, source_format=fmt,
        )
        print(f"[day_partitioned_source] path={path!r}: decrypt/parse took {time.monotonic() - parse_started:.2f}s")
    else:
        rows = _load_csv(path, key_columns)
    with _cache_lock:
        _cache[cache_key] = (mtime, rows)
    return rows


def peek_columns(template: str, day_value: Optional[str], *, source_format: Optional[str] = None,
                  sheet_name: Optional[str] = None, column_range: Optional[str] = None,
                  password_env_var: Optional[str] = None, encrypted_password: Optional[str] = None,
                  password: Optional[str] = None, user_psid: str = "") -> Tuple[List[str], Optional[str]]:
    """(columns, error) for the file `day_value` resolves to — reads just
    enough to find the header row and return its (whitespace-stripped)
    column names, so LookupConfigForm.jsx can populate join-key/enrich-
    field pickers instead of making the admin hand-type a column name
    blind (the free-text entry that caused the mismatched-header bug
    `_load_csv` now guards against). Never raises — a bad path/day/file
    is reported back as an error string, not an exception, since this is
    a best-effort UX helper and the UI keeps its free-text fallback.

    `password` is a one-shot, never-persisted preview password (e.g.
    typed into the form before it's ever saved/encrypted) — distinct from
    `encrypted_password`, which is the already-stored ciphertext for a
    config that's been saved. Precedence (see
    _day_partition_excel_password()): password > encrypted_password >
    password_env_var — where that last tier now means a Genie Auth
    passkey (resolved live, scoped to `user_psid`), not a plain OS env
    var."""
    path = resolve_path(template, day_value)
    if path is None:
        return [], f"'{day_value}' is not a recognizable date"
    if not os.path.exists(path):
        return [], f"no file at '{path}'"
    fmt = _resolved_format(path, source_format)
    if fmt != "csv":
        try:
            resolved_password, resolved_encrypted = _day_partition_excel_password(
                password_env_var, encrypted_password, password, user_psid,
            )
            rows = reference_store.parse_xlsx_rows(
                path, sheet_name, column_range,
                encrypted_password=resolved_encrypted, password=resolved_password, source_format=fmt,
            )
        except Exception as exc:  # noqa: BLE001 — best-effort preview, report back as text
            return [], str(exc)
        if not rows:
            return [], f"sheet has a header but no data rows yet for '{day_value}' — can't infer columns"
        return list(rows[0].keys()), None
    last_err: Optional[Exception] = None
    for enc in _ENCODINGS_TO_TRY:
        try:
            with open(path, encoding=enc, newline="") as fh:
                header_line = _find_header_line(fh, [])
                if header_line is None:
                    return [], f"no header row found in '{path}'"
                reader = csv.reader([header_line])
                return [c.strip() for c in next(reader)], None
        except UnicodeDecodeError as exc:
            last_err = exc
            continue
    return [], str(last_err) if last_err else f"could not read '{path}'"


def get_day_index(template: str, day_value: Optional[str], config: LookupConfig,
                   user_psid: str = "") -> "lookup_engine.LookupIndex":
    """The built LookupIndex for the file `day_value` resolves to, cached
    per (resolved path, mtime, config signature) — so repeated
    run_workflow() calls for the same day (e.g. every trade in
    evaluate_record()'s per-trade loop) reuse the same index object
    instead of rebuilding it from scratch each time, the same O(1)-after-
    first-build shape RiverIndex already has. Never raises — a day that
    doesn't parse or has no file yields an index built from [].

    Prints one line per call (hit or miss) — deliberately a plain print(),
    not the `logging` module: a password-protected day-partitioned file is
    read at most once per distinct day per dry run/batch (never per
    record), so this is cheap, and print() is guaranteed to reach the
    console of a packaged exe regardless of whatever (if any) logging
    config the host app wires up — unlike `logging`, which silently goes
    nowhere without a configured handler. This is the one piece of
    visibility a slow dry run had NONE of before (see dry_run_service.py's
    own docstring) — enough on its own to tell "still re-reading every
    file every run despite a handful of distinct days" (a real caching
    problem) apart from "reading each file once, correctly cached, but
    each one is just genuinely slow to decrypt/parse" (a different fix)."""
    path = resolve_path(template, day_value)
    key_columns = lookup_engine.reference_columns(config.join_keys)
    if path is None or not os.path.exists(path):
        print(f"[day_partitioned_source] day={day_value!r}: no file at resolved path (template={template!r})")
        return lookup_engine.build_index([], config)
    mtime = os.path.getmtime(path)
    sig = lookup_engine.cache_signature(config)
    cache_key = (path, sig)
    with _index_cache_lock:
        cached = _index_cache.get(cache_key)
        if cached is not None and cached[0] == mtime:
            print(f"[day_partitioned_source] day={day_value!r} path={path!r}: index cache HIT (mtime unchanged)")
            return cached[1]
    started = time.monotonic()
    rows = load_day_rows(
        template, day_value, key_columns,
        source_format=config.day_partition_source_format,
        sheet_name=config.day_partition_sheet_name,
        column_range=config.day_partition_column_range,
        password_env_var=config.day_partition_password_env_var,
        encrypted_password=config.day_partition_encrypted_password,
        user_psid=user_psid,
    )
    index = lookup_engine.build_index(rows, config)
    elapsed = time.monotonic() - started
    print(f"[day_partitioned_source] day={day_value!r} path={path!r}: index cache MISS — "
          f"read/decrypt/parse/build took {elapsed:.2f}s for {len(rows)} row(s)")
    with _index_cache_lock:
        _index_cache[cache_key] = (mtime, index)
    return index
