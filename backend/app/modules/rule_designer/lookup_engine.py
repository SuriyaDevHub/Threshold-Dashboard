"""Lookup / enrichment engine.

Supports the four lookup shapes from spec §12: exact, composite (multi-key
exact), range (value falls between two reference columns) and date-based
(date falls between two reference date columns) — plus join-type semantics
(§13), explicit missing-match handling (§14) and duplicate-key detection
with a configurable resolution strategy (§29). Pure functions over
list-of-dict rows, consistent with the rest of this codebase (no pandas).
"""
from __future__ import annotations

import bisect
import datetime as _dt
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from app.modules.rule_designer.models import (
    LookupConfig, LookupType, MissingLookupStrategy, PriorityStrategy,
)
from app.modules.rule_designer.transform_ops import apply_transform_op

# self_group aggregate values (see workflow_engine._self_group_reference_rows)
# are stashed on the representative row under this synthetic per-field-mapping
# key rather than overwriting `source_column` directly — two field mappings
# commonly share the same source_column with different aggregate ops (e.g.
# sum AND count of the same PnL field), and writing both into one shared key
# would let the second silently clobber the first.
def self_group_agg_key(output_field: str) -> str:
    return f"__self_group_agg::{output_field}"


def cache_signature(config: LookupConfig) -> str:
    """A hashable key for "is this LookupIndex, AS CACHED, safe to hand to
    a different LOOKUP node pointing at the same file/day" — used by the
    index caches in day_partitioned_source.py and reference_store.py.

    MUST cover the config's full content, not just join_keys: a cached
    LookupIndex stores its own built-against `config`
    (`LookupIndex.config`), and `apply_lookup()`/`lookup_one()` read
    `idx.config.fields`/`.missing_strategy`/`.priority_strategy`/
    `.default_values`/`.flag_field`/`.range_*`/`.date_*` straight off
    THAT stored config, not off whatever config the current caller
    passed in. An earlier version of this function only hashed
    lookup_type + join_keys — the exact-match SHAPE — reasoning that was
    enough to keep the *index build* correct. It missed that the cached
    config is reused wholesale for enrichment too: two LOOKUP nodes
    sharing a reference file/day and join keys but configured with
    different field mappings (or missing-match/priority handling)
    collided on the same cache key, and whichever one built the entry
    first silently had its field mappings served to every other node
    sharing that key — reproduced live: rule B's lookup returned rule A's
    enriched field name/value, never its own, even though rule B's own
    data was genuinely present in the file. Hashing the model's own full
    serialized content (rather than a hand-picked field list, which is
    exactly what went stale last time) means a future LookupConfig field
    is covered automatically without this function needing to be
    remembered and updated in lockstep."""
    return config.model_dump_json()


def _key_tuple(row: dict, join_keys: List[Dict[str, Any]], side: str) -> Tuple[Any, ...]:
    """side: "source" or "reference" — which column name(s) each join key
    entry supplies to pull the raw value out of `row`. `jk[side]` is
    normally a single column name, but MAY be a list of column names —
    a composite reference key, for a reference file that splits what the
    other side treats as one logical field across two (or more) of its
    own columns (e.g. the dataset's single "Curve" value has to match
    reference columns A and B concatenated together, because the
    external file has no single column holding that combined value).
    Concatenation is plain (no separator) and blank/missing columns
    contribute "" rather than the literal string "None".

    A join key's optional `transform` is applied on BOTH sides (building
    the reference index and matching an incoming record) so the two stay
    comparable however the source/reference values are normalized — e.g.
    an "upper" transform makes "hkfxo_052" match "HKFXO_052" regardless
    of which side is actually in mixed case. For a composite side,
    transform runs once against the already-concatenated value, not
    separately per column."""
    vals = []
    for jk in join_keys:
        col = jk[side]
        if isinstance(col, list):
            raw = "".join("" if (v := row.get(c)) is None else str(v) for c in col)
        else:
            raw = row.get(col)
        transform = jk.get("transform")
        if transform:
            try:
                raw = apply_transform_op(transform.get("op"), raw, transform)
            except (TypeError, ValueError, IndexError):
                pass  # keep the raw value rather than fail the whole lookup
        vals.append(str(raw))
    return tuple(vals)


def reference_columns(join_keys: List[Dict[str, Any]]) -> List[str]:
    """Every individual reference-side column name a lookup's join keys
    touch, flattened — a composite (list) reference like
    ["ColumnA", "ColumnB"] contributes both names, alongside every plain
    single-column entry. For code that needs the flat set of real
    reference-file columns a lookup depends on (CSV preamble-scanning
    header detection, validation's column-existence checks), never for
    the actual per-row key value itself — that's _key_tuple()'s job."""
    cols: List[str] = []
    for jk in join_keys:
        ref = jk.get("reference")
        if isinstance(ref, list):
            cols.extend(ref)
        elif ref:
            cols.append(ref)
    return cols


def _to_num(v: Any) -> Optional[float]:
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _to_date(v: Any) -> Optional[_dt.date]:
    if v is None or v == "":
        return None
    try:
        return _dt.datetime.strptime(str(v)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


@dataclass
class _CurveNodes:
    """Pre-parsed, pre-sorted state for ONE curve (one join-key tuple),
    built once in build_index() — the earlier implementation re-parsed
    and linearly scanned every node on every single record that matched
    this curve, which dominates a large dry run's time once many records
    share a handful of curves.

    `days`/`rows_by_day` cover the WHOLE curve (every node with any
    numeric interp_node_field value) — used only to decide whether a
    target is genuinely outside the curve's range at all (interp_out_of_
    range's clamp/reject), unchanged from before. `field_points` is
    independent PER OUTPUT FIELD: only the (day, value) pairs where THAT
    field actually has a usable (non-blank, numeric) value — a curve can
    be fully quoted for one field (e.g. Ask High) while sparse for
    another (e.g. Bid Low) at the very same node, so each field finds its
    own nearest available data rather than sharing one bracket — see
    _interpolate_field_points()."""
    days: List[float] = field(default_factory=list)
    rows_by_day: Dict[float, dict] = field(default_factory=dict)
    field_points: Dict[str, List[Tuple[float, float]]] = field(default_factory=dict)


def _build_curve_nodes(curve_rows: List[dict], config: LookupConfig) -> _CurveNodes:
    days: List[float] = []
    rows_by_day: Dict[float, dict] = {}
    field_points: Dict[str, List[Tuple[float, float]]] = {fm.output_field: [] for fm in config.fields}
    for row in curve_rows:
        d = _to_num(row.get(config.interp_node_field))
        if d is None:
            continue
        days.append(d)
        rows_by_day.setdefault(d, row)
        for fm in config.fields:
            v = _to_num(row.get(fm.source_column))
            if v is not None:
                field_points[fm.output_field].append((d, v))
    for pts in field_points.values():
        pts.sort(key=lambda t: t[0])
    return _CurveNodes(days=sorted(set(days)), rows_by_day=rows_by_day, field_points=field_points)


@dataclass
class LookupIndex:
    config: LookupConfig
    reference_rows: List[dict]
    exact_index: Dict[Tuple[Any, ...], List[dict]] = field(default_factory=dict)
    duplicate_keys: Dict[str, int] = field(default_factory=dict)
    # INTERPOLATED only — one _CurveNodes per curve key, built once here
    # rather than recomputed per record (see _CurveNodes' own docstring).
    interp_cache: Dict[Tuple[Any, ...], _CurveNodes] = field(default_factory=dict)

    @property
    def is_keyed(self) -> bool:
        return self.config.lookup_type in (
            LookupType.EXACT, LookupType.COMPOSITE, LookupType.SELF_GROUP, LookupType.INTERPOLATED,
        )


def build_index(reference_rows: List[dict], config: LookupConfig) -> LookupIndex:
    idx = LookupIndex(config=config, reference_rows=reference_rows)
    if idx.is_keyed:
        for row in reference_rows:
            k = _key_tuple(row, config.join_keys, "reference")
            idx.exact_index.setdefault(k, []).append(row)
        # Duplicate-key detection (spec §29) flags a genuine ambiguous-match
        # problem for EXACT/COMPOSITE — two reference rows sharing one key
        # with no stated priority. For INTERPOLATED, many rows sharing one
        # key is the entire point (a curve's tenor ladder), not a conflict,
        # so it's never computed for that lookup_type — _CurveNodes below
        # is built instead.
        if config.lookup_type != LookupType.INTERPOLATED:
            idx.duplicate_keys = {
                " · ".join(k): len(v) for k, v in idx.exact_index.items() if len(v) > 1
            }
        else:
            idx.interp_cache = {k: _build_curve_nodes(rows, config) for k, rows in idx.exact_index.items()}
    return idx


def _select_by_priority(candidates: List[dict], config: LookupConfig) -> dict:
    if len(candidates) == 1 or config.priority_strategy == PriorityStrategy.FIRST_MATCH:
        return candidates[0]
    pf = config.priority_field
    if config.priority_strategy == PriorityStrategy.HIGHEST_PRIORITY and pf:
        return max(candidates, key=lambda r: _to_num(r.get(pf)) or float("-inf"))
    if config.priority_strategy == PriorityStrategy.LOWEST_THRESHOLD and pf:
        return min(candidates, key=lambda r: _to_num(r.get(pf)) if _to_num(r.get(pf)) is not None else float("inf"))
    if config.priority_strategy == PriorityStrategy.HIGHEST_THRESHOLD and pf:
        return max(candidates, key=lambda r: _to_num(r.get(pf)) or float("-inf"))
    if config.priority_strategy == PriorityStrategy.LATEST_EFFECTIVE_DATE and pf:
        dated = [(_to_date(r.get(pf)), r) for r in candidates]
        dated = [(d, r) for d, r in dated if d is not None]
        if dated:
            return max(dated, key=lambda t: t[0])[1]
    return candidates[0]


def _interpolate_field_points(target: float, pts: List[Tuple[float, float]]) -> Tuple[Optional[float], str]:
    """`pts`: ONE output field's own sorted (day, value) points — only the
    days where THIS field actually has a usable value, independent of
    every other field on the same curve (see _CurveNodes). Mirrors the
    documented MM market-data approach exactly: use the exact tenor's
    value if this field has one; otherwise bracket between the nearest
    lower and upper tenor THIS FIELD has data at and linearly interpolate
    by day-count weight; if this field has no usable data on one side at
    all, its value is unavailable here — "if either bound is missing,
    market data is treated as unavailable" — independent of whether other
    fields on the same record found their own bracket fine.

    Returns (value, note) — note is "" for a clean exact hit (so a fully-
    populated curve's trail reads exactly as it did before this field-by-
    field split existed)."""
    if not pts:
        return None, "no data for this field on this curve"
    days = [d for d, _ in pts]
    i = bisect.bisect_left(days, target)
    if i < len(days) and days[i] == target:
        return pts[i][1], ""
    lo = pts[i - 1] if i > 0 else None
    hi = pts[i] if i < len(pts) else None
    if lo is None or hi is None:
        return None, f"no data bracketing {target} for this field"
    lo_d, lo_v = lo
    hi_d, hi_v = hi
    frac = (target - lo_d) / (hi_d - lo_d)
    value = lo_v + (hi_v - lo_v) * frac
    return value, f"interpolated between {lo_d} and {hi_d} (exact tenor unavailable for this field)"


def _interpolate_curve(record: dict, idx: LookupIndex, curve_key: Tuple[Any, ...]) -> Tuple[bool, List[dict], str]:
    """The INTERPOLATED branch of lookup_one(): `curve_key` is the
    join-key tuple that matched (an idx.exact_index key), used to pull
    this curve's pre-built _CurveNodes from idx.interp_cache — nothing
    here re-parses or re-scans the curve's rows (build_index() already
    did that once). Returns a SINGLE synthetic candidate row keyed by
    `fields[].source_column`, exactly like before, so apply_lookup()
    needs no awareness interpolation happened or which fields needed it.

    Each output field finds its own nearest available data independently
    (_interpolate_field_points) — a gap in one field's quotes at the
    exact tenor never blocks, or gets blocked by, another field that has
    full data there. Only the "is this target anywhere near this curve
    at all" decision (clamp/reject) is made once for the whole row,
    exactly as before."""
    config = idx.config
    target = _to_num(record.get(config.interp_source_field))
    if target is None:
        return False, [], f"{config.interp_source_field} is not numeric"

    nodes = idx.interp_cache.get(curve_key)
    if nodes is None or not nodes.days:
        return False, [], f"curve has no numeric {config.interp_node_field} values"

    if target < nodes.days[0] or target > nodes.days[-1]:
        node_range = f"[{nodes.days[0]}, {nodes.days[-1]}]" if len(nodes.days) > 1 else f"[{nodes.days[0]}]"
        if config.interp_out_of_range == "reject":
            return False, [], f"{config.interp_source_field}={target} is outside the curve's range {node_range}"
        edge_day = nodes.days[0] if target < nodes.days[0] else nodes.days[-1]
        return True, [nodes.rows_by_day[edge_day]], \
            f"{target} outside the curve's range {node_range} — clamped to nearest node"

    synthetic: Dict[str, Any] = {}
    notes: List[str] = []
    for fm in config.fields:
        value, note = _interpolate_field_points(target, nodes.field_points.get(fm.output_field, []))
        synthetic[fm.source_column] = value
        if note:
            notes.append(f"{fm.output_field}: {note}")
    return True, [synthetic], "; ".join(notes)  # "" when every field hit its exact tenor cleanly


def _apply_source_defaults(record: dict, join_keys: List[Dict[str, Any]]) -> Optional[dict]:
    """A shallow copy of `record` with each join key's configured
    `default_on_miss` value(s) written into the corresponding SOURCE
    FIELD NAME(s) — not a key-tuple value, so the caller can re-run the
    unchanged `_key_tuple()` over the result afterward (same transform/
    composite-concatenation logic, no second implementation to keep in
    sync). Only ever called as a RETRY after the record's own real
    values have already failed to match anything (see lookup_one()) —
    never overrides a value that already produced a match.

    For a plain-string source, `default_on_miss` is a single fallback
    value. For a composite (list) source — e.g. `["Site", "CCY"]` — it's
    a PARALLEL list of the same length; a blank/None entry at a given
    position leaves THAT column at its own real value, so a fallback can
    be configured for just one component (e.g. Site) while the others
    (CCY) keep varying per record, which a single fixed fallback string
    for the whole composite key could never express.

    Returns None when no join key has any default configured at all, so
    the caller can skip a redundant identical retry entirely."""
    patched: Dict[str, Any] = {}
    any_default = False
    for jk in join_keys:
        col = jk["source"]
        default = jk.get("default_on_miss")
        if isinstance(col, list):
            defaults = default if isinstance(default, list) else []
            for i, c in enumerate(col):
                d = defaults[i] if i < len(defaults) else None
                if d not in (None, ""):
                    patched[c] = d
                    any_default = True
        elif default not in (None, ""):
            patched[col] = default
            any_default = True
    if not any_default:
        return None
    return {**record, **patched}


def _default_on_miss_columns(join_keys: List[Dict[str, Any]]) -> List[str]:
    """Source column name(s) that have a `default_on_miss` configured —
    used only to name them in a default-fallback match's detail message,
    never for the actual lookup."""
    cols: List[str] = []
    for jk in join_keys:
        col = jk["source"]
        default = jk.get("default_on_miss")
        if isinstance(col, list):
            defaults = default if isinstance(default, list) else []
            cols.extend(c for i, c in enumerate(col) if i < len(defaults) and defaults[i] not in (None, ""))
        elif default not in (None, ""):
            cols.append(col)
    return cols


def _flat_source_columns(join_keys: List[Dict[str, Any]]) -> List[str]:
    """Every individual source-side column name a lookup's join keys
    touch, flattened — a composite (list) source like ["Site", "CCY"]
    contributes both names, alongside every plain single-column entry.
    Mirrors reference_columns() for the source side; used only to build
    a human-readable "no reference row for key {...}" diagnostic (a plain
    `[jk["source"] for jk in join_keys]` would include a raw list, which
    is unhashable and crashes `record.get()`/`dict(zip(...))`)."""
    cols: List[str] = []
    for jk in join_keys:
        src = jk["source"]
        if isinstance(src, list):
            cols.extend(src)
        elif src:
            cols.append(src)
    return cols


def lookup_one(record: dict, idx: LookupIndex) -> Tuple[bool, List[dict], str]:
    """Return (matched, candidate_rows, reason_if_no_match)."""
    config = idx.config
    if config.lookup_type in (LookupType.EXACT, LookupType.COMPOSITE, LookupType.SELF_GROUP, LookupType.INTERPOLATED):
        src_cols = _flat_source_columns(config.join_keys)
        k = _key_tuple(record, config.join_keys, "source")
        used_key = k
        candidates = idx.exact_index.get(k, [])
        default_detail = ""
        if not candidates:
            defaulted_record = _apply_source_defaults(record, config.join_keys)
            if defaulted_record is not None:
                k2 = _key_tuple(defaulted_record, config.join_keys, "source")
                if k2 != k:
                    default_candidates = idx.exact_index.get(k2, [])
                    if default_candidates:
                        candidates = default_candidates
                        used_key = k2
                        default_detail = "matched using configured default value(s) for: " + ", ".join(
                            str(c) for c in _default_on_miss_columns(config.join_keys)
                        )
        if not candidates:
            return False, [], f"no reference row for key {dict(zip(src_cols, [record.get(c) for c in src_cols]))}"
        if config.lookup_type == LookupType.INTERPOLATED:
            interp_matched, interp_candidates, interp_detail = _interpolate_curve(record, idx, used_key)
            if interp_matched and default_detail:
                interp_detail = f"{default_detail}; {interp_detail}" if interp_detail else default_detail
            return interp_matched, interp_candidates, interp_detail
        return True, candidates, default_detail

    if config.lookup_type == LookupType.RANGE:
        v = _to_num(record.get(config.range_field))
        if v is None:
            return False, [], f"{config.range_field} is not numeric"
        candidates = [
            r for r in idx.reference_rows
            if (_to_num(r.get(config.range_low_column)) is not None
                and _to_num(r.get(config.range_high_column)) is not None
                and _to_num(r.get(config.range_low_column)) <= v <= _to_num(r.get(config.range_high_column)))
        ]
        if not candidates:
            return False, [], f"{config.range_field}={v} matched no range"
        return True, candidates, ""

    if config.lookup_type == LookupType.DATE:
        v = _to_date(record.get(config.date_field))
        if v is None:
            return False, [], f"{config.date_field} is not a valid date"
        candidates = [
            r for r in idx.reference_rows
            if (_to_date(r.get(config.date_from_column)) or _dt.date.min) <= v <=
               (_to_date(r.get(config.date_to_column)) or _dt.date.max)
        ]
        if not candidates:
            return False, [], f"{config.date_field}={v} matched no effective-dated row"
        return True, candidates, ""

    return False, [], "unknown lookup type"


@dataclass
class LookupOutcome:
    status: str  # matched | missing_rejected | missing_null | missing_default | missing_flagged | missing_fallback
    fields_added: Dict[str, Any] = field(default_factory=dict)
    detail: str = ""
    reject: bool = False


def apply_lookup(record: dict, idx: LookupIndex,
                  fallback_idx: Optional[LookupIndex] = None) -> LookupOutcome:
    config = idx.config
    matched, candidates, reason = lookup_one(record, idx)

    if matched:
        chosen = _select_by_priority(candidates, config)
        fields = {}
        for fm in config.fields:
            if fm.aggregate and config.lookup_type == LookupType.SELF_GROUP:
                raw = chosen.get(self_group_agg_key(fm.output_field))
            else:
                raw = chosen.get(fm.source_column)
            if fm.transform:
                try:
                    raw = apply_transform_op(fm.transform.get("op"), raw, fm.transform)
                except (TypeError, ValueError, IndexError):
                    pass  # keep the raw looked-up value rather than fail the whole lookup
            fields[fm.output_field] = raw
        # lookup_one() can return a more specific reason even on a match
        # (a default-fallback note, or — for INTERPOLATED — an
        # interpolation/clamp note) — surface that instead of the generic
        # count whenever it has one, so a record that only matched via a
        # configured default is never indistinguishable from an ordinary
        # exact match in the dry-run/live trail.
        detail = reason or f"matched {len(candidates)} candidate(s)"
        return LookupOutcome("matched", fields, detail)

    strategy = config.missing_strategy
    if strategy == MissingLookupStrategy.REJECT:
        return LookupOutcome("missing_rejected", {}, reason, reject=True)
    if strategy == MissingLookupStrategy.DEFAULT:
        fields = {fm.output_field: config.default_values.get(fm.output_field) for fm in config.fields}
        return LookupOutcome("missing_default", fields, reason)
    if strategy == MissingLookupStrategy.FLAG:
        fields = {fm.output_field: None for fm in config.fields}
        if config.flag_field:
            fields[config.flag_field] = True
        return LookupOutcome("missing_flagged", fields, reason)
    if strategy == MissingLookupStrategy.FALLBACK and fallback_idx is not None:
        fb = apply_lookup(record, fallback_idx, None)
        if fb.status == "matched":
            return LookupOutcome("missing_fallback", fb.fields_added, f"{reason}; fallback matched")
        fields = {fm.output_field: None for fm in config.fields}
        return LookupOutcome("missing_null", fields, f"{reason}; fallback also missed")
    # continue_null (default)
    fields = {fm.output_field: None for fm in config.fields}
    return LookupOutcome("missing_null", fields, reason)
