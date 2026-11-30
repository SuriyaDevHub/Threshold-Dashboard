"""Workflow execution engine — the single engine used by dry-run, impact
analysis and (eventually) production execution. Visual-built and
free-text-built rules both compile to the same `Workflow` and run through
this exact code path (spec §53).

Pipeline per spec's INPUT -> PRE-PROCESSING -> LOOKUP/ENRICHMENT ->
DERIVED COLUMNS -> BUSINESS CONDITIONS -> OUTCOME shape (§ intro / §18):
nodes execute in topological order (falling back to declared order when no
edges are given); a FILTER/CONDITION/GROUP node that evaluates false stops
that record's pipeline right there (not matched) without raising; a LOOKUP
node whose `missing_strategy` is `reject` also stops the record, marked as
rejected rather than errored.
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.modules.rule_designer import (
    calc_ops, condition_engine, day_partitioned_source, expr_engine, lookup_engine, reference_store, transform_ops,
)
from app.modules.rule_designer.transform_ops import apply_transform_op
from app.modules.rule_designer.models import (
    DryRunSummary, EnrichmentDiagnostic, LookupType, NodeType, RecordResult, RecordTraceStep,
    ValueRef, Workflow, WorkflowEdge, WorkflowNode,
)

ReferenceLoader = Callable[[str, Optional[int]], Optional[List[dict]]]

# FILTER/GROUP/CONDITION nodes are the only ones with a pass/fail result a
# WorkflowEdge.branch can route on ("matched"/"not_matched"). Applied
# uniformly to all three at the engine level even though only CONDITION
# nodes expose a second connector in the visual builder today — FILTER/
# GROUP branching is free future-proofing, not something any rule can
# wire yet, so it adds zero risk.
GATE_TYPES = {NodeType.FILTER, NodeType.GROUP, NodeType.CONDITION}


def _effective_edges(workflow: Workflow) -> List[WorkflowEdge]:
    """workflow.edges as authored, unless it's empty — then synthesizes an
    implicit chain over workflow.nodes in declared order (node[i] ->
    node[i+1], unconditional). This is exactly what topo_order() and every
    edge-aware function below already need as their "no edges given" case;
    pulling it into one place means every one of them agrees on what the
    graph actually is instead of re-deriving the fallback separately."""
    if workflow.edges:
        return workflow.edges
    return [WorkflowEdge(source=a.id, target=b.id) for a, b in zip(workflow.nodes, workflow.nodes[1:])]


def _build_adjacency(workflow: Workflow) -> Tuple[Dict[str, List[WorkflowEdge]], Dict[str, List[WorkflowEdge]]]:
    """(incoming_by_target, outgoing_by_source) over _effective_edges()."""
    edges = _effective_edges(workflow)
    incoming: Dict[str, List[WorkflowEdge]] = {n.id: [] for n in workflow.nodes}
    outgoing: Dict[str, List[WorkflowEdge]] = {n.id: [] for n in workflow.nodes}
    for e in edges:
        if e.source in outgoing and e.target in incoming:
            outgoing[e.source].append(e)
            incoming[e.target].append(e)
    return incoming, outgoing


def _edge_fires(edge: WorkflowEdge, is_gate: bool, source_ok: bool) -> bool:
    """Whether `edge` is taken, given its source node's own per-record
    result this run. A "not_matched" edge only fires off a real gate's
    False result (routing a failed FILTER/CONDITION somewhere other than
    a dead stop); every other edge (branch is None/"matched", or the
    source isn't a gate at all) fires exactly when its source succeeded —
    identical to today's "every node always continues to whatever's
    next" for every non-gate type, and to today's "stop everything" for
    a gate with no escape wired (source_ok=False, no not_matched edge to
    take instead)."""
    if edge.branch == "not_matched":
        return is_gate and not source_ok
    return source_ok


def _kahn_order(workflow: Workflow) -> Tuple[List[str], bool]:
    """(node ids in topological order, had_cycle). On a cycle the id list
    is whatever Kahn's algorithm resolved before stalling — shorter than
    len(workflow.nodes) — callers decide what to do with that: topo_order()
    (used for execution, which must never silently drop a node) falls back
    to declared order; has_cycle() (used for validation) only needs the
    bool."""
    indegree = {n.id: 0 for n in workflow.nodes}
    adj: Dict[str, List[str]] = {n.id: [] for n in workflow.nodes}
    for e in _effective_edges(workflow):
        if e.source in adj and e.target in indegree:
            adj[e.source].append(e.target)
            indegree[e.target] += 1
    queue = deque([nid for nid, d in indegree.items() if d == 0])
    order: List[str] = []
    while queue:
        nid = queue.popleft()
        order.append(nid)
        for nxt in adj.get(nid, []):
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    return order, len(order) != len(workflow.nodes)


def has_cycle(workflow: Workflow) -> bool:
    """True if the workflow's edges form a cycle. topo_order()'s own
    return value can't be used for this (it always returns a full-length
    list, falling back to declared order on a cycle rather than dropping
    nodes), so validation needs this instead."""
    _ids, cyclic = _kahn_order(workflow)
    return cyclic


def topo_order(workflow: Workflow) -> List[WorkflowNode]:
    nodes_by_id = {n.id: n for n in workflow.nodes}
    ids, cyclic = _kahn_order(workflow)
    if cyclic:
        # fall back to declared order rather than silently drop nodes
        return list(workflow.nodes)
    return [nodes_by_id[nid] for nid in ids]


def _ancestor_ids(incoming: Dict[str, List[WorkflowEdge]], node_id: str) -> set:
    """Transitive closure of node_id's true graph predecessors, via ALL
    incoming edges regardless of `branch` — a not_matched edge's source is
    still a real ancestor (its outputs could exist on the record by the
    time node_id runs), only runtime LIVENESS (not static availability)
    cares about which branch was actually taken."""
    seen: set = set()
    stack = [e.source for e in incoming.get(node_id, [])]
    while stack:
        nid = stack.pop()
        if nid in seen:
            continue
        seen.add(nid)
        stack.extend(e.source for e in incoming.get(nid, []))
    return seen


def ancestor_node_ids(workflow: Workflow, node_id: str) -> set:
    """Public wrapper over _ancestor_ids()/_build_adjacency() for callers
    outside this module (validation_service.py) that need real graph
    ancestry — e.g. to check whether a node has a FILTER/CONDITION
    upstream of it — without duplicating the traversal."""
    incoming, _outgoing = _build_adjacency(workflow)
    return _ancestor_ids(incoming, node_id)


def fields_before_node(workflow: Workflow, node_id: str, base_fields: List[str]) -> List[str]:
    """Fields available to a node BEFORE it runs — base columns plus every
    upstream LOOKUP/CALCULATE/TRANSFORM output. Used by validation and by
    the UI to scope field dropdowns per pipeline stage (spec §10/§16).

    Walks real graph ancestry (not "everything earlier in one flat topo
    order", which is what this used to do) so a field produced only on a
    sibling branch is never falsely reported as available to a node on a
    different branch."""
    incoming, _outgoing = _build_adjacency(workflow)
    nodes_by_id = {n.id: n for n in workflow.nodes}
    available = list(base_fields)
    for nid in _ancestor_ids(incoming, node_id):
        node = nodes_by_id.get(nid)
        if node is not None:
            available.extend(node_outputs(node))
    return available


def all_workflow_outputs(workflow: Workflow, base_fields: List[str]) -> List[str]:
    available = list(base_fields)
    for node in topo_order(workflow):
        available.extend(node_outputs(node))
    return available


def node_outputs(node: WorkflowNode) -> List[str]:
    if node.type in (NodeType.LOOKUP, NodeType.ENRICHMENT) and node.lookup:
        return [fm.output_field for fm in node.lookup.fields] + (
            [node.lookup.flag_field] if node.lookup.flag_field else []
        )
    if node.type == NodeType.CALCULATE and node.calculate:
        return [node.calculate.output_field]
    if node.type == NodeType.TRANSFORM and node.transform:
        # A TRANSFORM node's config is normally one {field, op,
        # output_field, ...} entry, but may instead carry a `transforms`
        # list of several (see workflow_engine._apply_transform) — this
        # used to only ever read the single-entry shape, so a node
        # authored via the multi-column editor silently reported ZERO
        # outputs here even though it produces fields at runtime, causing
        # a downstream CONDITION to be wrongly flagged "field not
        # available at this stage" during validation.
        entries = node.transform.get("transforms")
        if isinstance(entries, list) and entries:
            return [e.get("output_field") for e in entries if e.get("output_field")]
        return [node.transform.get("output_field")] if node.transform.get("output_field") else []
    return []


@dataclass
class _NodeIndex:
    lookup_idx: Optional[lookup_engine.LookupIndex] = None
    fallback_idx: Optional[lookup_engine.LookupIndex] = None
    # day_indexes is set instead of lookup_idx for reference_source=
    # "day_partitioned" — a separate LookupIndex per distinct COB date
    # seen in this batch (see _build_indexes()), since each record's
    # reference_rows come from a different day's file rather than one
    # shared reference file. day_field names which field on the record
    # holds that day's value.
    day_indexes: Optional[Dict[str, lookup_engine.LookupIndex]] = None
    day_field: Optional[str] = None


def _to_num_or_none(v: Any) -> Optional[float]:
    if v is None:
        return None
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _aggregate_value(op: str, rows: List[dict], field: str) -> Optional[float]:
    """sum/count/min/max/first of `field` across every row in a self_group
    group — e.g. summing a structure's total PnL across all its deals,
    where a plain representative-row broadcast would only give you one
    deal's own PnL. Non-numeric/missing values are skipped; an empty
    result is None (not 0), so a group with no numeric data at all reads
    as "no data" rather than a misleading zero. "first" is the first
    numeric value in row order — for a field that's expected to just be
    duplicated across a group (e.g. a shared threshold), this tolerates
    a representative row whose own value happens to be blank by reading
    whichever group member has one first, rather than broadcasting None."""
    values = [v for v in (_to_num_or_none(r.get(field)) for r in rows) if v is not None]
    if op == "count":
        return float(len(values))
    if not values:
        return None
    if op == "sum":
        return sum(values)
    if op == "min":
        return min(values)
    if op == "max":
        return max(values)
    if op == "first":
        return values[0]
    return None


def _self_group_reference_rows(input_rows: List[dict], cfg) -> Tuple[List[dict], Any]:
    """Build a self_group LOOKUP's "reference rows" by grouping the input
    dataset itself by `cfg.group_by_field` (+ any `cfg.group_by_fields` for
    a composite key — e.g. CCY *and* Tenor together, not just CCY, so two
    trades that merely share a currency don't land in the same group) and
    picking one representative row per group via `cfg.selector` (the first
    row satisfying it; the group's first row if no selector is set or
    nothing satisfies it). Any field mapping with `aggregate` set (sum/
    count/min/max) has its value on the representative row overwritten
    with that aggregate computed across every row in the group — e.g. a
    structure's total PnL summed over all its deals, not just the
    representative deal's own PnL.
    Grouping always happens over the raw input rows the dry-run/dataset
    started with, not any upstream CALCULATE/TRANSFORM output within this
    same run — matching how a reference-file lookup's index is also built
    once, up front, independent of per-record pipeline state.

    Returns (representative_rows, effective_config) — effective_config is
    `cfg` with `join_keys` auto-derived from `group_by_field`/
    `group_by_fields` (self_group has no user-configured join_keys; the
    group key doubles as the join key on both sides, since a
    representative row and the rows it enriches share the exact same
    schema)."""
    groups: Dict[Any, List[dict]] = {}
    field_name = cfg.group_by_field
    key_fields = [field_name, *cfg.group_by_fields] if field_name else []
    for row in input_rows:
        if not key_fields:
            continue
        values = [row.get(f) for f in key_fields]
        if any(v is None or v == "" for v in values):
            continue
        key = tuple(values)
        groups.setdefault(key, []).append(row)

    agg_fields = [fm for fm in cfg.fields if fm.aggregate]

    representatives = []
    for rows_in_group in groups.values():
        rep = rows_in_group[0]
        if cfg.selector is not None:
            rep = next(
                (r for r in rows_in_group if condition_engine.eval_tree(cfg.selector, r).result),
                None,
            )
        if rep is None:
            continue
        if agg_fields:
            rep = dict(rep)  # copy — never mutate the caller's own input rows
            for fm in agg_fields:
                # A synthetic per-mapping key, not `fm.source_column` itself —
                # two mappings commonly aggregate the same source_column with
                # different ops (e.g. sum AND count of the same PnL field),
                # and both writing "pnl" would let one silently clobber the
                # other. lookup_engine.apply_lookup() reads this same key.
                rep[lookup_engine.self_group_agg_key(fm.output_field)] = \
                    _aggregate_value(fm.aggregate, rows_in_group, fm.source_column)
        representatives.append(rep)

    effective_cfg = cfg.model_copy(update={
        "join_keys": [{"source": f, "reference": f} for f in key_fields],
    })
    return representatives, effective_cfg


def _apply_upstream_derivations(workflow: Workflow, target_node_id: str, rows: List[dict]) -> List[dict]:
    """A self_group LOOKUP's index is built once, up front, from the RAW
    input rows (see _self_group_reference_rows's own docstring) — by
    design, so it stays O(1) per lookup rather than re-grouping on every
    record. Taken literally, that also makes it blind to any TRANSFORM/
    CALCULATE node earlier in the SAME workflow: a field a TRANSFORM
    derives (e.g. a value_map flag, a cast_numeric'd amount) simply isn't
    present on the raw rows self_group groups/aggregates over, so a field
    mapping or aggregate reading it silently gets nothing — not a wrong
    type, the field was never computed on those rows at all. Reproduced
    live: a TRANSFORM deriving `is_rtl_leg` left a self_group `sum`
    aggregate over it at None for every row, even though `is_rtl_leg`
    itself was correctly 1/0 on each record's own final_record.

    Fixes this by replaying every TRANSFORM/CALCULATE node topologically
    before `target_node_id` against all `rows` once, batch-style (the
    same per-row operations the main per-record loop already applies),
    so self_group's grouping/aggregation sees exactly what the pipeline
    would have computed by the time execution reaches it. FILTER/
    CONDITION nodes upstream are deliberately NOT replayed here — which
    rows even exist to group is a separate, already-documented self_group
    characteristic (it groups over the dataset's raw rows regardless of
    an upstream filter), not something this fix changes."""
    incoming, _outgoing = _build_adjacency(workflow)
    ancestor_ids = _ancestor_ids(incoming, target_node_id)
    # Topo order, filtered to the ancestor set — preserves correct replay
    # sequence (a later CALCULATE/TRANSFORM can still see an earlier one's
    # output) while now being real graph ancestry instead of "everything
    # earlier in one flat order", the same bug class fixed in
    # fields_before_node() above.
    order = [n for n in topo_order(workflow) if n.id in ancestor_ids]
    enriched = [dict(r) for r in rows]
    for node in order:
        if node.type == NodeType.CALCULATE and node.calculate:
            for wr in enriched:
                try:
                    wr[node.calculate.output_field] = calc_ops.evaluate_formula(node.calculate.formula, wr)
                except calc_ops.CalcError:
                    pass  # leave unset, matching the main loop's own error handling (no crash)
        elif node.type == NodeType.TRANSFORM and node.transform:
            for wr in enriched:
                _, fields = _apply_transform(node, wr)
                wr.update(fields)
    return enriched


def _build_indexes(workflow: Workflow, rows: List[dict], reference_loader: ReferenceLoader,
                    user_psid: str = "") -> Dict[str, _NodeIndex]:
    indexes: Dict[str, _NodeIndex] = {}
    for node in workflow.nodes:
        if node.type in (NodeType.LOOKUP, NodeType.ENRICHMENT) and node.lookup:
            cfg = node.lookup
            if cfg.lookup_type == LookupType.SELF_GROUP:
                pre_rows = _apply_upstream_derivations(workflow, node.id, rows)
                ref_rows, cfg = _self_group_reference_rows(pre_rows, cfg)
                idx = lookup_engine.build_index(ref_rows, cfg)
                indexes[node.id] = _NodeIndex(lookup_idx=idx)
                continue

            if cfg.reference_source == "day_partitioned":
                # Each record's reference_rows come from a different day's
                # file (see day_partitioned_source.py) rather than one
                # shared reference file — prime every distinct day seen in
                # this batch up front (mirrors the legacy RiverIndex's own
                # prime_days()), so the per-record loop in run_workflow()
                # never does a cold file read mid-batch. get_day_index()
                # caches the BUILT index per (path, mtime), not just the
                # raw rows — see its own docstring for why that matters:
                # run_workflow() runs fresh on every single
                # product_engine.evaluate_record() call (once per trade in
                # live validation), so without this the index would be
                # rebuilt from scratch on every trade regardless.
                days = {r.get(cfg.day_partition_field) for r in rows if r.get(cfg.day_partition_field)}
                day_indexes = {
                    day: day_partitioned_source.get_day_index(
                        cfg.day_partition_path_template, day, cfg, user_psid=user_psid,
                    )
                    for day in days
                }
                indexes[node.id] = _NodeIndex(day_indexes=day_indexes, day_field=cfg.day_partition_field)
                continue

            # reference_store.get_lookup_index() caches the BUILT index
            # (not just rows) per (file_id, version, config signature) —
            # same reasoning as the day-partitioned branch above. This
            # bypasses the injected `reference_loader` for this branch;
            # every real caller already passes reference_store.reference_loader
            # (confirmed — nothing else implements it), so this is the
            # same data, just through the cached path instead of an
            # uncached S3 round trip on every single call.
            idx = reference_store.get_lookup_index(cfg.reference_file_id, cfg.reference_version, cfg) \
                or lookup_engine.build_index([], cfg)
            fb_idx = None
            if cfg.fallback_reference_file_id:
                fb_idx = reference_store.get_lookup_index(cfg.fallback_reference_file_id, None, cfg) \
                    or lookup_engine.build_index([], cfg)
            indexes[node.id] = _NodeIndex(lookup_idx=idx, fallback_idx=fb_idx)
    return indexes


def _resolve_value(value: Optional[ValueRef], record: dict) -> Any:
    if value is None:
        return None
    if value.type == "static":
        return value.value
    if value.type == "template":
        return expr_engine.render_template(str(value.value), record)
    return record.get(value.name)


def _apply_single_transform(cfg: Dict[str, Any], record: dict) -> Tuple[str, Dict[str, Any], str]:
    op = cfg.get("op")

    if op == "coalesce":
        # Ordered fallback across candidate fields — generalizes the legacy
        # `_pick(trade, canonical_key, epe_raw_key)` helper to any number of
        # fallback keys, not just a canonical/raw pair.
        out = cfg.get("output_field")
        for candidate in cfg.get("fields", []):
            v = record.get(candidate)
            if v is not None and v != "":
                return "ok", {out: v}, ""
        return "ok", {out: None}, ""

    if op == "concat":
        # Builds a new field by joining 2+ existing ones together — e.g.
        # materializing a composite key (TradingLocation+Currency+Curve+
        # Tenor) as an actual field, for other rules or a LOOKUP's join
        # key to match against directly. Like "coalesce" above, this
        # reads multiple fields straight off `record` rather than going
        # through transform_ops.apply_transform_op(), which is
        # deliberately single-value-only. A blank/missing field
        # contributes "" rather than the literal string "None" — same
        # convention lookup_engine._key_tuple() already uses for its own
        # composite reference-key concatenation.
        out = cfg.get("output_field")
        sep = cfg.get("separator") or ""
        parts = ["" if (v := record.get(f)) is None else str(v) for f in cfg.get("fields", [])]
        return "ok", {out: sep.join(parts)}, ""

    if op == "date_diff_days":
        # (end_field - start_field) in days — e.g. Maturity Date minus a
        # coalesced Trade-Date-or-COB-Date, to build a numeric day-count
        # "Tenor Calculated" field (the exact input an `interpolated`
        # LOOKUP's interp_source_field needs — see lookup_engine.py).
        # Reads two record fields directly like coalesce/concat above,
        # so it doesn't go through transform_ops.apply_transform_op()
        # either. Both fields must already be canonical YYYY-MM-DD (a
        # date in another format needs a parse_date step first — same
        # "not another format-guessing entry point" convention
        # transform_ops._shift_date() already follows); a missing or
        # unparseable field raises here (caught by the try/except below,
        # surfaced as an "error" status) rather than silently computing a
        # 0-day tenor — a trade missing its Maturity Date is a real data
        # problem worth surfacing, not a blank to fill in.
        out = cfg.get("output_field")
        end_field, start_field = cfg.get("end_field"), cfg.get("start_field")
        try:
            end = transform_ops._parse_iso_date(record.get(end_field))  # noqa: SLF001
            start = transform_ops._parse_iso_date(record.get(start_field))  # noqa: SLF001
            return "ok", {out: (end - start).days}, ""
        except (TypeError, ValueError) as exc:
            return "error", {}, (
                f"{out}: could not compute date_diff_days from {end_field}={record.get(end_field)!r} "
                f"and {start_field}={record.get(start_field)!r} ({exc})"
            )

    src = cfg.get("field")
    out = cfg.get("output_field", src)
    val = record.get(src)
    try:
        val = apply_transform_op(op, val, cfg)
        return "ok", {out: val}, ""
    except (TypeError, ValueError, IndexError) as exc:
        # The underlying exception message (e.g. "time data '...' does not
        # match format '...'" from a parse_date mismatch) is the one clue
        # an admin has for WHY a field silently never showed up a few
        # nodes later — surface it instead of a blank/missing detail.
        return "error", {}, f"{out}: could not apply {op} to {src}={val!r} ({exc})"


def _apply_transform_detailed(node: WorkflowNode, record: dict) -> Tuple[str, Dict[str, Any], str]:
    """A TRANSFORM node's config is normally one {field, op, output_field,
    ...} entry — still fully supported, unchanged, for every rule
    authored before this existed. It may instead carry a `transforms`
    list of several such entries, so one node can clean up multiple
    columns (e.g. cast three amount fields to numbers) instead of one
    node per column. Entries apply in order against a record that
    accumulates each one's own output, so a later entry in the same list
    can read a field an earlier one just derived — the same visibility
    chained standalone TRANSFORM nodes already have. Each entry's own
    failure (caught inside _apply_single_transform, never raised) only
    omits that one field from the result; it doesn't stop the rest of
    the list — but every failure's reason is collected into `detail` so
    the dry-run trail can explain exactly why a field is missing instead
    of a downstream node just reporting "field is missing" with no cause."""
    cfg = node.transform or {}
    entries = cfg.get("transforms")
    if isinstance(entries, list) and entries:
        working = dict(record)
        fields: Dict[str, Any] = {}
        problems: List[str] = []
        for entry in entries:
            _, entry_fields, entry_detail = _apply_single_transform(entry, working)
            working.update(entry_fields)
            fields.update(entry_fields)
            if entry_detail:
                problems.append(entry_detail)
        return "ok", fields, "; ".join(problems)
    return _apply_single_transform(cfg, record)


def _apply_transform(node: WorkflowNode, record: dict) -> Tuple[str, Dict[str, Any]]:
    """Thin (status, fields) wrapper over _apply_transform_detailed() for
    every caller that doesn't need the failure-reason `detail` string —
    kept as its own function so those call sites (and the tests built
    against them) don't have to unpack a 3-tuple just to ignore the
    third element."""
    status, fields, _detail = _apply_transform_detailed(node, record)
    return status, fields


def run_workflow(
    workflow: Workflow,
    rows: List[dict],
    reference_loader: ReferenceLoader,
    record_id_field: Optional[str] = None,
    explain_sample_cap: Optional[int] = None,
    # Whoever is actually running this (dry run's own actor, or the live
    # evaluation caller's) — only consumed by a day-partitioned LOOKUP's
    # Genie Auth passkey resolution (day_partitioned_source.py); every
    # other node type ignores it entirely.
    user_psid: str = "",
) -> Tuple[List[RecordResult], List[EnrichmentDiagnostic], DryRunSummary]:
    started = time.time()
    # No cap by default: datasets here are cached server-side and mock/sample
    # scale (see module docstring), so keeping every record's trace is cheap
    # and is what lets a reviewer actually validate a dry run's results
    # end-to-end rather than spot-checking whatever fell inside a sample. A
    # caller can still pass an explicit cap for an unusually large pull.
    cap = explain_sample_cap if explain_sample_cap is not None else len(rows)
    order = topo_order(workflow)
    nodes_by_id = {n.id: n for n in workflow.nodes}
    incoming, outgoing = _build_adjacency(workflow)
    indexes = _build_indexes(workflow, rows, reference_loader, user_psid=user_psid)
    has_outcome_node = any(n.type == NodeType.OUTCOME for n in workflow.nodes)

    enrich_stats: Dict[str, Dict[str, Any]] = {
        n.id: {"input": 0, "success": 0, "failures": 0, "unmatched": []}
        for n in workflow.nodes if n.type in (NodeType.LOOKUP, NodeType.ENRICHMENT)
    }

    results: List[RecordResult] = []
    total = matched_ct = not_matched_ct = lookup_failure_ct = error_ct = 0
    matched_kept = not_matched_kept = 0

    for i, raw_record in enumerate(rows):
        total += 1
        wr = dict(raw_record)
        rid = raw_record.get(record_id_field) if record_id_field else i
        trail: List[RecordTraceStep] = []
        reached_outcome = False
        matched = True
        error: Optional[str] = None
        had_lookup_failure = False
        # Per-record liveness: whether a node actually runs for THIS
        # record, and (for a gate/LOOKUP) whether its own result was a
        # "pass" — together these let a failed CONDITION route to a
        # different node via a not_matched edge instead of always
        # aborting the whole record, while every node that's never on
        # the receiving end of such an edge keeps running unconditionally
        # exactly like before (see _edge_fires()). Topo order guarantees
        # every predecessor of `node` already ran this pass, so one
        # forward scan is enough — no fixpoint needed.
        live: Dict[str, bool] = {}
        node_ok: Dict[str, bool] = {}

        for node in order:
            incoming_edges = incoming.get(node.id, [])
            is_live = (not incoming_edges) or any(
                live.get(e.source, False) and _edge_fires(
                    e, nodes_by_id[e.source].type in GATE_TYPES if e.source in nodes_by_id else False,
                    node_ok.get(e.source, True),
                )
                for e in incoming_edges
            )
            live[node.id] = is_live
            if not is_live:
                continue

            if node.type == NodeType.INPUT:
                trail.append(RecordTraceStep(node_id=node.id, node_type=node.type,
                                              label=node.label or "Input dataset", status="ok"))
                continue

            if node.type in (NodeType.FILTER, NodeType.GROUP):
                grp = node.filter or node.condition
                if grp is None:
                    continue
                out = condition_engine.eval_tree(grp, wr)
                status = "ok" if out.result else "skipped"
                detail = "; ".join(e.text for e in out.explain)
                trail.append(RecordTraceStep(node_id=node.id, node_type=node.type,
                                              label=node.label or "Filter", status=status, detail=detail))
                node_ok[node.id] = out.result
                if not out.result and not any(e.branch == "not_matched" for e in outgoing.get(node.id, [])):
                    matched = False
                continue

            if node.type in (NodeType.LOOKUP, NodeType.ENRICHMENT) and node.lookup:
                stats = enrich_stats[node.id]
                stats["input"] += 1
                nidx = indexes[node.id]
                if nidx.day_indexes is not None:
                    day_value = wr.get(nidx.day_field)
                    day_idx = nidx.day_indexes.get(day_value)
                    if day_idx is None:
                        # A day not seen while priming (e.g. a blank/odd
                        # value that didn't match the batch's distinct-day
                        # set) — build it fresh rather than treat it as an
                        # unconditional miss. get_day_index() still goes
                        # through its own (path, mtime)-keyed cache, so a
                        # second record with this same day_value doesn't
                        # pay this cost again either.
                        day_idx = day_partitioned_source.get_day_index(
                            node.lookup.day_partition_path_template, day_value, node.lookup,
                            user_psid=user_psid,
                        )
                        nidx.day_indexes[day_value] = day_idx
                    outcome = lookup_engine.apply_lookup(wr, day_idx, None)
                else:
                    outcome = lookup_engine.apply_lookup(wr, nidx.lookup_idx, nidx.fallback_idx)
                wr.update(outcome.fields_added)
                if outcome.status == "matched":
                    stats["success"] += 1
                    status = "ok"
                else:
                    stats["failures"] += 1
                    had_lookup_failure = True
                    status = "lookup_miss"
                    if len(stats["unmatched"]) < 50:
                        # A join key's source can itself be composite (a list
                        # of dataset fields to concatenate — see
                        # lookup_engine._key_tuple()), so this can't just
                        # read jk["source"] directly: wr.get([...]) raises
                        # (a list isn't hashable) rather than looking
                        # anything up. _flat_source_columns() expands any
                        # composite entry to its individual column names
                        # first, same as reference_columns() does for the
                        # reference side.
                        keys = [wr.get(c) for c in lookup_engine._flat_source_columns(node.lookup.join_keys)] \
                            if node.lookup.lookup_type.value in ("exact", "composite", "interpolated") else \
                            [wr.get(node.lookup.range_field or node.lookup.date_field)]  # noqa: SLF001
                        stats["unmatched"].append(keys[0] if len(keys) == 1 else keys)
                trail.append(RecordTraceStep(node_id=node.id, node_type=node.type,
                                              label=node.label or "Lookup", status=status,
                                              detail=outcome.detail, fields_added=outcome.fields_added))
                if outcome.reject:
                    node_ok[node.id] = False
                    matched = False
                    error = f"rejected: {outcome.detail}"
                continue

            if node.type == NodeType.CALCULATE and node.calculate:
                try:
                    value = calc_ops.evaluate_formula(node.calculate.formula, wr)
                    wr[node.calculate.output_field] = value
                    trail.append(RecordTraceStep(node_id=node.id, node_type=node.type,
                                                  label=node.label or node.calculate.output_field,
                                                  status="ok",
                                                  detail=f"{node.calculate.output_field} = "
                                                         f"{calc_ops.describe_formula(node.calculate.formula)} = {value}",
                                                  fields_added={node.calculate.output_field: value}))
                except calc_ops.CalcError as exc:
                    trail.append(RecordTraceStep(node_id=node.id, node_type=node.type,
                                                  label=node.label or node.calculate.output_field,
                                                  status="error", detail=str(exc)))
                continue

            if node.type == NodeType.CONDITION and node.condition:
                out = condition_engine.eval_tree(node.condition, wr)
                status = "ok" if out.result else "skipped"
                detail = "; ".join(e.text for e in out.explain)
                trail.append(RecordTraceStep(node_id=node.id, node_type=node.type,
                                              label=node.label or "Business condition",
                                              status=status, detail=detail))
                node_ok[node.id] = out.result
                if not out.result and not any(e.branch == "not_matched" for e in outgoing.get(node.id, [])):
                    matched = False
                continue

            if node.type == NodeType.TRANSFORM and node.transform:
                status, fields, detail = _apply_transform_detailed(node, wr)
                wr.update(fields)
                trail.append(RecordTraceStep(node_id=node.id, node_type=node.type,
                                              label=node.label or "Transform", status=status,
                                              detail=detail, fields_added=fields))
                continue

            if node.type == NodeType.VALIDATION and node.validation:
                required = node.validation.get("required_columns", [])
                missing = [c for c in required if wr.get(c) is None]
                status = "ok" if not missing else "error"
                trail.append(RecordTraceStep(node_id=node.id, node_type=node.type,
                                              label=node.label or "Validation", status=status,
                                              detail=f"missing: {missing}" if missing else ""))
                continue

            if node.type == NodeType.OUTCOME and node.outcomes:
                outcome_fields = {}
                for action in node.outcomes:
                    v = _resolve_value(action.value, wr)
                    wr[action.field] = v
                    outcome_fields[action.field] = v
                trail.append(RecordTraceStep(node_id=node.id, node_type=node.type,
                                              label=node.label or "Outcome", status="ok",
                                              fields_added=outcome_fields))
                reached_outcome = True
                continue

        is_matched = matched and (reached_outcome if has_outcome_node else True) and error is None
        if is_matched:
            matched_ct += 1
        else:
            not_matched_ct += 1
        if had_lookup_failure:
            lookup_failure_ct += 1
        if error:
            error_ct += 1

        outcome_out = {}
        for node in workflow.nodes:
            if node.type == NodeType.OUTCOME and node.outcomes:
                for action in node.outcomes:
                    if action.field in wr:
                        outcome_out[action.field] = wr[action.field]

        # Cap matched and not-matched traces independently, rather than
        # keeping only the first `explain_sample_cap` rows by raw dataset
        # position: on a large dataset where matches (or lookup failures)
        # are sparse and happen to fall past that position, an index-based
        # cap could silently exclude every one of them from the
        # explainability list even though the summary counts them —
        # exactly the failure mode that makes "N matched" in the summary
        # disagree with what the record-level drill-down actually shows.
        if is_matched and matched_kept < cap:
            matched_kept += 1
            results.append(RecordResult(
                record_id=rid, matched=is_matched, trail=trail,
                outcome=outcome_out, final_record=wr, error=error,
            ))
        elif not is_matched and not_matched_kept < cap:
            not_matched_kept += 1
            results.append(RecordResult(
                record_id=rid, matched=is_matched, trail=trail,
                outcome={}, final_record=wr, error=error,
            ))

    elapsed = time.time() - started
    summary = DryRunSummary(
        total_records=total, matched=matched_ct, not_matched=not_matched_ct,
        lookup_failures=lookup_failure_ct, errors=error_ct, execution_time_s=round(elapsed, 4),
        match_rate_pct=round((matched_ct / total * 100.0), 4) if total else 0.0,
        matched_shown=matched_kept, not_matched_shown=not_matched_kept,
    )

    diagnostics: List[EnrichmentDiagnostic] = []
    nodes_by_id = {n.id: n for n in workflow.nodes}
    for node_id, stats in enrich_stats.items():
        node = nodes_by_id[node_id]
        dup = indexes[node_id].lookup_idx.duplicate_keys if indexes[node_id].lookup_idx else {}
        diagnostics.append(EnrichmentDiagnostic(
            node_id=node_id, label=node.label or "Lookup",
            input_records=stats["input"], successful_lookups=stats["success"],
            lookup_failures=stats["failures"],
            match_rate_pct=round(stats["success"] / stats["input"] * 100, 2) if stats["input"] else 0.0,
            duplicate_keys=dup, unmatched_keys=stats["unmatched"],
        ))

    return results, diagnostics, summary
