"""Canonical Rule / Workflow model.

Everything downstream (visual builder, free-text/AI builder, validation,
dry-run, impact analysis, YAML compiler) speaks this model and nothing else.
Both authoring modes (visual and free-text) MUST compile into this same
shape — there is exactly one execution engine, not one per authoring mode.

Design notes:
  * A Rule owns a Workflow: an ordered DAG of typed Nodes (see NodeType)
    connected by Edges, executed in topological order starting from the
    INPUT node.
  * Conditions are a recursive AND/OR/NOT tree (Condition | ConditionGroup)
    so nesting is unlimited, matching the visual builder's group UI.
  * Values referenced anywhere (condition operands, derive operands) are
    typed (`ValueRef`) so a condition can compare a column to a static
    value, another column, a derived column, or a lookup-enriched column
    without special-casing each case downstream.
  * No node, condition or derive spec ever carries a code string that gets
    eval()'d or parsed from free text. A CALCULATE node's `formula` is a
    small operand tree (see calc_ops.py) built entirely by selecting
    fields/constants/operations — the same "pick, don't type" shape as a
    condition or a lookup join key.
"""
from __future__ import annotations

import time
import uuid
from enum import Enum
from typing import Any, Dict, List, Optional, Union

from pydantic import BaseModel, Field, computed_field, field_validator, model_validator


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


# --------------------------------------------------------------------------
# Enums
# --------------------------------------------------------------------------

class FieldType(str, Enum):
    STRING = "string"
    NUMERIC = "numeric"
    DATE = "date"
    BOOLEAN = "boolean"
    IDENTIFIER = "identifier"


class Operator(str, Enum):
    EQ = "eq"
    NE = "ne"
    GT = "gt"
    LT = "lt"
    GTE = "gte"
    LTE = "lte"
    BETWEEN = "between"
    NOT_BETWEEN = "not_between"
    CONTAINS = "contains"
    NOT_CONTAINS = "not_contains"
    STARTS_WITH = "starts_with"
    ENDS_WITH = "ends_with"
    IN = "in"
    NOT_IN = "not_in"
    REGEX = "regex"
    MATCHES_PATTERN = "matches_pattern"
    IS_NULL = "is_null"
    IS_NOT_NULL = "is_not_null"
    BEFORE = "before"
    AFTER = "after"
    ON = "on"

    @property
    def category(self) -> str:
        return {
            Operator.EQ: "any", Operator.NE: "any",
            Operator.GT: "numeric", Operator.LT: "numeric",
            Operator.GTE: "numeric", Operator.LTE: "numeric",
            Operator.BETWEEN: "numeric_or_date", Operator.NOT_BETWEEN: "numeric_or_date",
            Operator.CONTAINS: "string", Operator.NOT_CONTAINS: "string",
            Operator.STARTS_WITH: "string", Operator.ENDS_WITH: "string",
            Operator.IN: "any", Operator.NOT_IN: "any",
            Operator.REGEX: "string", Operator.MATCHES_PATTERN: "string",
            Operator.IS_NULL: "any", Operator.IS_NOT_NULL: "any",
            Operator.BEFORE: "date", Operator.AFTER: "date", Operator.ON: "date",
        }[self]

    @property
    def arity(self) -> str:
        """none | unary | binary | between | list"""
        if self in (Operator.IS_NULL, Operator.IS_NOT_NULL):
            return "none"
        if self in (Operator.BETWEEN, Operator.NOT_BETWEEN):
            return "between"
        if self in (Operator.IN, Operator.NOT_IN):
            return "list"
        return "binary"


OPERATORS_BY_TYPE: Dict[FieldType, List[Operator]] = {
    FieldType.NUMERIC: [Operator.EQ, Operator.NE, Operator.GT, Operator.LT, Operator.GTE,
                         Operator.LTE, Operator.BETWEEN, Operator.NOT_BETWEEN,
                         Operator.IN, Operator.NOT_IN, Operator.IS_NULL, Operator.IS_NOT_NULL],
    FieldType.STRING: [Operator.EQ, Operator.NE, Operator.CONTAINS, Operator.NOT_CONTAINS,
                        Operator.STARTS_WITH, Operator.ENDS_WITH, Operator.IN, Operator.NOT_IN,
                        Operator.REGEX, Operator.MATCHES_PATTERN, Operator.IS_NULL, Operator.IS_NOT_NULL],
    FieldType.DATE: [Operator.BEFORE, Operator.AFTER, Operator.ON, Operator.BETWEEN,
                      Operator.NOT_BETWEEN, Operator.IS_NULL, Operator.IS_NOT_NULL],
    FieldType.BOOLEAN: [Operator.EQ, Operator.NE, Operator.IS_NULL, Operator.IS_NOT_NULL],
    FieldType.IDENTIFIER: [Operator.EQ, Operator.NE, Operator.IN, Operator.NOT_IN,
                            Operator.STARTS_WITH, Operator.ENDS_WITH,
                            Operator.MATCHES_PATTERN, Operator.IS_NULL, Operator.IS_NOT_NULL],
}


class NodeType(str, Enum):
    INPUT = "input"
    FILTER = "filter"
    LOOKUP = "lookup"
    ENRICHMENT = "enrichment"
    CALCULATE = "calculate"
    CONDITION = "condition"
    GROUP = "group"
    TRANSFORM = "transform"
    OUTCOME = "outcome"
    VALIDATION = "validation"


class JoinType(str, Enum):
    LEFT = "left"
    INNER = "inner"
    RIGHT = "right"
    FULL = "full"


class LookupType(str, Enum):
    EXACT = "exact"
    COMPOSITE = "composite"
    RANGE = "range"
    DATE = "date"
    # Groups the INPUT dataset itself by `group_by_field` (rather than
    # joining against an uploaded reference file), picks one representative
    # row per group via `selector`, and enriches every row in that group
    # with the representative's fields — e.g. broadcasting a deal's parent
    # leg's PnL/threshold onto every child row sharing its deal reference.
    SELF_GROUP = "self_group"
    # Curve/tenor-ladder interpolation: join_keys (same as EXACT/COMPOSITE)
    # locate a GROUP of reference rows (e.g. every tenor node on one curve,
    # keyed by Site+CCY+CurveType), then the record's own numeric tenor
    # (interp_source_field) is bracketed between the nearest lower/equal
    # and next-higher node (by interp_node_field) within that group, and
    # each enriched field is linearly interpolated between those two
    # nodes' values — see lookup_engine.lookup_one()'s INTERPOLATED branch.
    INTERPOLATED = "interpolated"


class MissingLookupStrategy(str, Enum):
    REJECT = "reject"
    CONTINUE_NULL = "continue_null"
    DEFAULT = "default"
    FLAG = "flag"
    FALLBACK = "fallback"


class PriorityStrategy(str, Enum):
    FIRST_MATCH = "first_match"
    HIGHEST_PRIORITY = "highest_priority"
    LATEST_EFFECTIVE_DATE = "latest_effective_date"
    LOWEST_THRESHOLD = "lowest_threshold"
    HIGHEST_THRESHOLD = "highest_threshold"


class RuleStatus(str, Enum):
    DRAFT = "DRAFT"
    VALIDATED = "VALIDATED"
    DRY_RUN_COMPLETED = "DRY_RUN_COMPLETED"
    PENDING_APPROVAL = "PENDING_APPROVAL"
    APPROVED = "APPROVED"
    PUBLISHED = "PUBLISHED"
    REJECTED = "REJECTED"

    @property
    def label(self) -> str:
        return self.value.replace("_", " ").title()


LEGAL_TRANSITIONS: Dict[RuleStatus, List[RuleStatus]] = {
    # PENDING_APPROVAL is structurally legal from DRAFT so a priority-only
    # edit (see Rule.fast_track_eligible) can submit without a fresh
    # validate/dry-run pass — but rule_store.transition() still requires
    # fast_track_eligible=True to actually take that path; an ordinary
    # logic edit must still go through VALIDATED -> DRY_RUN_COMPLETED first.
    RuleStatus.DRAFT: [RuleStatus.VALIDATED, RuleStatus.PENDING_APPROVAL],
    RuleStatus.VALIDATED: [RuleStatus.DRY_RUN_COMPLETED, RuleStatus.DRAFT],
    RuleStatus.DRY_RUN_COMPLETED: [RuleStatus.PENDING_APPROVAL, RuleStatus.DRAFT],
    RuleStatus.PENDING_APPROVAL: [RuleStatus.APPROVED, RuleStatus.REJECTED],
    RuleStatus.APPROVED: [RuleStatus.PUBLISHED, RuleStatus.DRAFT],
    RuleStatus.PUBLISHED: [RuleStatus.DRAFT],  # amend published -> new draft version
    RuleStatus.REJECTED: [RuleStatus.DRAFT],
}


class Role(str, Enum):
    """Mirrors the production login's two account roles. Kept as an enum
    (rather than a bare bool) so the lifecycle/audit trail always names a
    role, and so a third role could be added later without touching every
    call site — but today it's exactly Admin/User, nothing richer."""
    ADMIN = "ADMIN"
    USER = "USER"


ROLE_ALLOWED_ACTIONS: Dict[Role, List[str]] = {
    # Admin: create/edit/test/submit/approve/publish a rule, enable or
    # disable a single rule, and enable or disable a whole product's rules.
    Role.ADMIN: ["view", "create", "edit", "dry_run", "submit", "approve", "reject",
                 "publish", "rollback", "delete", "manage_lookups", "manage_products", "manage_rules"],
    # User: view published configs, and dry-run/shadow-test rules still in
    # draft — never create, edit, or move anything through the lifecycle.
    Role.USER: ["view", "dry_run"],
}


class ConflictHandling(str, Enum):
    FIRST_MATCH = "first_match"
    HIGHEST_PRIORITY = "highest_priority"
    ALL_MATCHING = "all_matching"
    LAST_MATCH = "last_match"


class AuthoringMode(str, Enum):
    VISUAL = "visual"
    FREETEXT = "freetext"


# --------------------------------------------------------------------------
# Value references (operands anywhere in the model)
# --------------------------------------------------------------------------

class ValueRef(BaseModel):
    """A typed operand: a literal, or a reference to a column produced
    anywhere in the pipeline (base, enriched, derived, or another lookup),
    or a `{field}`-interpolated text template (outcome values only — e.g.
    reproducing a legacy `commentary_template.format(**fmt)`)."""
    type: str = "static"  # static | column | derived | lookup | expression | template
    value: Any = None      # for type=static|template (template holds the format string)
    name: Optional[str] = None  # for type=column|derived|lookup: the field name

    @field_validator("type")
    @classmethod
    def _check_type(cls, v):
        if v not in {"static", "column", "derived", "lookup", "expression", "template"}:
            raise ValueError(f"Unknown ValueRef.type '{v}'")
        return v


def literal(value: Any) -> ValueRef:
    return ValueRef(type="static", value=value)


def column(name: str) -> ValueRef:
    return ValueRef(type="column", name=name)


def template(text: str) -> ValueRef:
    """A `{field}` placeholder string, rendered against the record at
    outcome time — the canonical model's equivalent of a legacy
    `commentary_template.format(**fmt)`. Prefer `literal()` when a rule's
    config carries a static commentary string: legacy validators always
    let a static `commentary` win over `commentary_template` when both are
    present, and that priority is simply which of these two helpers the
    rule's OutcomeAction is built with — the engine needs no extra
    priority logic for it."""
    return ValueRef(type="template", value=text)


# --------------------------------------------------------------------------
# Conditions (recursive AND/OR/NOT tree)
# --------------------------------------------------------------------------

class Condition(BaseModel):
    kind: str = "condition"
    id: str = Field(default_factory=lambda: _id("cond"))
    field: str
    operator: Operator
    value: Optional[ValueRef] = None       # binary operators
    value2: Optional[ValueRef] = None      # BETWEEN upper bound
    values: Optional[List[ValueRef]] = None  # IN / NOT IN


class ConditionGroup(BaseModel):
    kind: str = "group"
    id: str = Field(default_factory=lambda: _id("grp"))
    operator: str = "AND"  # AND | OR | NOT
    children: List["ConditionNode"] = Field(default_factory=list)

    @field_validator("operator")
    @classmethod
    def _check_op(cls, v):
        v = v.upper()
        if v not in {"AND", "OR", "NOT"}:
            raise ValueError("Group operator must be AND, OR or NOT")
        return v


ConditionNode = Union[Condition, ConditionGroup]
ConditionGroup.model_rebuild()


# --------------------------------------------------------------------------
# Derived / calculated fields
# --------------------------------------------------------------------------

class DeriveSpec(BaseModel):
    """A calculated column. `formula` is an operand tree built by
    selecting fields/constants/operations — see calc_ops.py for its shape
    and evaluation (e.g. {"kind": "operation", "op": "divide", "operands":
    [{"kind": "field", "field": "Notional"}, {"kind": "field", "field":
    "Price"}]} for "Notional / Price"). `output_type` is inferred but may
    be pinned."""
    output_field: str
    formula: Dict[str, Any] = Field(default_factory=dict)
    output_type: FieldType = FieldType.NUMERIC
    description: Optional[str] = None


# --------------------------------------------------------------------------
# Lookup / enrichment step
# --------------------------------------------------------------------------

class LookupFieldMap(BaseModel):
    source_column: str
    output_field: str
    # Optional — same {op, ...params} shape as a TRANSFORM node's own
    # config (see transform_ops.apply_transform_op), applied to the raw
    # value pulled from the reference file before it's written to
    # output_field. None/absent means write the looked-up value through
    # unchanged, matching the prior (and still default) behavior.
    transform: Optional[Dict[str, Any]] = None
    # self_group lookups only: instead of taking this field from the
    # group's single representative row, aggregate it across every row in
    # the group first — e.g. "sum" a structure's total PnL across all its
    # deals rather than reading one deal's own PnL. One of
    # sum/count/min/max/first ("first" = the first non-null value in row
    # order, for a field expected to just be duplicated across the group —
    # e.g. a shared threshold — that tolerates the representative row's own
    # copy happening to be blank); None/absent (the default, and the only
    # meaningful value for every other lookup_type) keeps the plain
    # representative-row behavior.
    aggregate: Optional[str] = None


class LookupConfig(BaseModel):
    lookup_type: LookupType = LookupType.EXACT
    # Required for exact/composite/range/date; unused (None) for self_group,
    # which reads the input dataset itself instead of an uploaded file.
    reference_file_id: Optional[str] = None
    reference_version: Optional[int] = None  # pinned version; None = latest at publish time

    # Orthogonal to lookup_type: WHERE exact/composite's reference_rows come
    # from. "file" (default) = reference_file_id above, same as today.
    # "day_partitioned" = a file whose path depends on each record's own
    # COB date (e.g. the legacy GfxValidator's RiverIndex: one "All
    # trades.csv" per day, keyed by UTI) — see day_partitioned_source.py.
    # reference_file_id is unused when this is "day_partitioned", same as
    # it's unused for self_group.
    reference_source: str = "file"  # "file" | "day_partitioned"
    # A strftime pattern applied directly to the parsed day — not a single
    # placeholder — so year/month/date can each be formatted independently
    # wherever they fall in the path, including inside the filename itself:
    # "/mnt/river/%Y/%m/%d/All trades.csv", "/mnt/river/%Y/%B/trades_%Y%m%d.csv", etc.
    day_partition_path_template: Optional[str] = None
    day_partition_field: Optional[str] = None  # record field holding the COB date
    # Day-partitioned counterparts of ReferenceFile's own xlsx fields (see
    # reference_store.parse_xlsx_rows()) — a day's file can be a
    # password-protected .xlsx with two unrelated tables side by side on
    # one sheet, exactly like a static reference file can, just delivered
    # as one dated file per day instead of one evolving one.
    day_partition_source_format: Optional[str] = None  # None -> infer from the template's extension; "csv" | "xlsx" | "xlsb"
    day_partition_sheet_name: Optional[str] = None  # xlsx only
    day_partition_column_range: Optional[str] = None  # xlsx only, e.g. "A:I"
    # xlsx only. NAME of a Genie Auth passkey, resolved live via
    # app.core.services.genie_auth_singleton.get_genie_auth_client() — NOT
    # a plain OS env var (see day_partitioned_source._resolve_day_partition_password()).
    # Field name kept as-is to avoid a stored-data migration.
    day_partition_password_env_var: Optional[str] = None
    day_partition_encrypted_password: Optional[str] = None  # xlsx only, Fernet ciphertext (secret_crypto.py) — never plaintext
    # Write-only: a just-typed plaintext password, present only in a
    # request body between the LookupConfigForm.jsx save and
    # rule_store.upsert_rule() encrypting it into day_partition_
    # encrypted_password above and clearing this back to None — the same
    # one-shot shape ConfigureReferenceSourceBody.password has for a
    # static reference file, just carried inline here since a LOOKUP
    # node's day-partitioned config has no separate save endpoint of its
    # own. Never read by the lookup engine itself.
    day_partition_password: Optional[str] = None

    # self_group only: which field groups input rows together (e.g. a deal
    # reference or exception id), and which row within each group is the
    # representative one to enrich every group member from (e.g. "the row
    # flagged as parent"). None/empty selector = the group's first row.
    group_by_field: Optional[str] = None
    # Additional fields for a COMPOSITE group-by (e.g. group by CCY *and*
    # Tenor together, not just CCY) — group_by_field stays the required
    # primary field for backward compatibility with every rule authored
    # before this existed (an empty list here is exactly today's
    # single-field behavior); any fields listed here are ANDed onto it, so
    # only rows matching on every one of them land in the same group.
    group_by_fields: List[str] = Field(default_factory=list)
    selector: Optional[ConditionGroup] = None

    # exact / composite: list of (source_field, reference_field) join pairs.
    # Each entry may also carry an optional "transform" ({op, ...params},
    # same shape as a TRANSFORM node's config) applied to BOTH the source
    # record's value and the reference file's value before they're
    # compared — e.g. an "upper" transform lets "hkfxo_052" on the record
    # match "HKFXO_052" in the reference file. Dict[str, Any] rather than
    # Dict[str, str] specifically to allow that nested transform object.
    join_keys: List[Dict[str, Any]] = Field(default_factory=list)  # [{source, reference, transform?}]

    # range lookup: source_field falls between reference low/high columns
    range_field: Optional[str] = None
    range_low_column: Optional[str] = None
    range_high_column: Optional[str] = None

    # date lookup: source_date_field falls between reference from/to columns
    date_field: Optional[str] = None
    date_from_column: Optional[str] = None
    date_to_column: Optional[str] = None

    # interpolated lookup: join_keys (above) locate the curve's rows;
    # interp_source_field is the record's own numeric tenor (a day count);
    # interp_node_field is the reference column holding each row's node
    # value (same day-count convention); each entry in `fields` below names
    # a reference value column (e.g. a TP rate) to linearly interpolate
    # between the bracketing nodes. interp_out_of_range controls what
    # happens when the record's tenor falls outside the curve's own
    # range: "clamp" (default) uses the nearest edge node's value as-is;
    # "reject" treats it as no match, handled by missing_strategy below
    # like any other unmatched lookup.
    interp_source_field: Optional[str] = None
    interp_node_field: Optional[str] = None
    interp_out_of_range: str = "clamp"  # "clamp" | "reject"

    fields: List[LookupFieldMap] = Field(default_factory=list)  # columns to enrich
    join_type: JoinType = JoinType.LEFT
    missing_strategy: MissingLookupStrategy = MissingLookupStrategy.CONTINUE_NULL
    default_values: Dict[str, Any] = Field(default_factory=dict)
    flag_field: Optional[str] = None  # written true/false when missing_strategy=flag
    fallback_reference_file_id: Optional[str] = None
    priority_strategy: PriorityStrategy = PriorityStrategy.FIRST_MATCH
    priority_field: Optional[str] = None  # used by highest/lowest-threshold, highest_priority


# --------------------------------------------------------------------------
# Outcome
# --------------------------------------------------------------------------

class OutcomeAction(BaseModel):
    field: str
    value: ValueRef


# --------------------------------------------------------------------------
# Workflow node + edge
# --------------------------------------------------------------------------

class WorkflowNode(BaseModel):
    id: str
    type: NodeType
    label: str = ""
    position: Dict[str, float] = Field(default_factory=lambda: {"x": 0, "y": 0})
    # exactly one of these is populated, matching `type`
    filter: Optional[ConditionGroup] = None
    lookup: Optional[LookupConfig] = None
    calculate: Optional[DeriveSpec] = None
    condition: Optional[ConditionGroup] = None
    outcomes: Optional[List[OutcomeAction]] = None
    transform: Optional[Dict[str, Any]] = None
    validation: Optional[Dict[str, Any]] = None


class WorkflowEdge(BaseModel):
    id: str = Field(default_factory=lambda: _id("edge"))
    source: str
    target: str
    # None (every edge in every rule saved before this field existed, and
    # every edge whose source isn't a gate node) = unconditional — taken
    # whenever its source node runs, exactly like today. "matched" =
    # behaviorally identical to None when the source is a gate (FILTER/
    # GROUP/CONDITION) node, kept distinct only so the UI can draw "the
    # normal path" separately from "the escape path" out of a branching
    # condition. "not_matched" = only taken when the source gate's result
    # was False — lets a failed condition route to a DIFFERENT node
    # instead of ending the record right there (workflow_engine.py's
    # per-record liveness walk). Ignored at runtime when the source node
    # isn't a gate type.
    branch: Optional[str] = None

    @field_validator("branch")
    @classmethod
    def _check_branch(cls, v):
        if v is not None and v not in {"matched", "not_matched"}:
            raise ValueError("WorkflowEdge.branch must be 'matched', 'not_matched', or omitted")
        return v


class Workflow(BaseModel):
    nodes: List[WorkflowNode] = Field(default_factory=list)
    edges: List[WorkflowEdge] = Field(default_factory=list)


# --------------------------------------------------------------------------
# Rule (top level canonical object)
# --------------------------------------------------------------------------

class ApprovalEvent(BaseModel):
    actor: str
    role: Role
    action: str
    timestamp: float = Field(default_factory=time.time)
    comment: str = ""


class MigrationStatus(str, Enum):
    """Descriptive only — never gates anything. Lets the Products page show
    where each product is in the {product}_validator.py -> rule-engine
    migration without conflating that with the enabled/disabled kill switch."""
    NOT_MIGRATED = "not_migrated"
    IN_PROGRESS = "in_progress"
    MIGRATED = "migrated"


class Product(BaseModel):
    code: str
    name: str
    # The kill switch: when False, the product engine treats this product
    # as having zero active rules and alerts every record (fail-safe,
    # never silently passes) — see product_engine.py.
    enabled: bool = True
    migration_status: MigrationStatus = MigrationStatus.NOT_MIGRATED
    description: str = ""
    # Per-record fail-safe posture when NO published/enabled rule matches a
    # record: "clear" (default — matches this app's own demo products, no
    # outcome emitted) or "alert" (matches every legacy {product}_validator.py
    # seen so far: an unmatched trade is still ALERT with an UNMATCHED
    # reason, never silently clear). Set to "alert" when migrating a legacy
    # validator so its fail-closed contract carries over exactly.
    on_no_match: str = "clear"
    unmatched_reason_code: Optional[str] = None  # e.g. "PM-UNMATCHED"
    disabled_reason_code: Optional[str] = None    # e.g. "PM-DISABLED"
    created_by: str = "system"
    created_at: float = Field(default_factory=time.time)
    updated_by: str = "system"
    updated_at: float = Field(default_factory=time.time)

    @field_validator("on_no_match")
    @classmethod
    def _check_on_no_match(cls, v):
        if v not in {"clear", "alert"}:
            raise ValueError("on_no_match must be 'clear' or 'alert'")
        return v

    @field_validator("code")
    @classmethod
    def _check_code(cls, v):
        if not v or not all(c.isalnum() or c in "_-" for c in v):
            raise ValueError("product code must be alphanumeric/underscore/hyphen only")
        return v.upper()


class Rule(BaseModel):
    rule_id: str
    product: str  # which product's rule set this belongs to — see product_registry.py
    name: str
    description: str = ""
    status: RuleStatus = RuleStatus.DRAFT
    # Set by update_rule() when an edit to an APPROVED/PUBLISHED rule demotes
    # it to DRAFT but changes nothing structural (workflow, dataset binding,
    # etc.) — only bookkeeping fields like `priority`. Lets that DRAFT submit
    # straight to PENDING_APPROVAL (see LEGAL_TRANSITIONS / rule_store.
    # transition()) without a fresh validate/dry-run pass, since nothing
    # about the rule's logic actually needs re-testing. Recomputed on every
    # edit — never set directly by a client.
    fast_track_eligible: bool = False
    # Independent of `status`/lifecycle: an admin's instant, reversible
    # on/off switch for a published rule. Disabling doesn't touch version
    # history or approvals — it's the "enable or disable rule" admin
    # action, distinct from the draft->...->published workflow.
    enabled: bool = True
    priority: int = 100
    conflict_handling: ConflictHandling = ConflictHandling.FIRST_MATCH

    authoring_mode: AuthoringMode = AuthoringMode.VISUAL
    source_text: Optional[str] = None
    interpretation_notes: List[str] = Field(default_factory=list)

    workflow: Workflow = Field(default_factory=Workflow)
    dataset_id: Optional[str] = None
    required_columns: List[str] = Field(default_factory=list)

    version: int = 1
    created_by: str = "system"
    created_at: float = Field(default_factory=time.time)
    updated_by: str = "system"
    updated_at: float = Field(default_factory=time.time)
    notes: str = ""

    last_dry_run_id: Optional[str] = None
    approvals: List[ApprovalEvent] = Field(default_factory=list)
    depends_on: List[str] = Field(default_factory=list)  # rule_ids this rule depends on

    @field_validator("rule_id")
    @classmethod
    def _check_rule_id(cls, v):
        if not v or not all(c.isalnum() or c in "_-" for c in v):
            raise ValueError("rule_id must be alphanumeric/underscore/hyphen only")
        return v

    def can_transition_to(self, target: RuleStatus) -> bool:
        return target in LEGAL_TRANSITIONS.get(self.status, [])


# --------------------------------------------------------------------------
# Reference (lookup) files
# --------------------------------------------------------------------------

class ReferenceFileVersion(BaseModel):
    version: int
    uploaded_by: str
    uploaded_at: float = Field(default_factory=time.time)
    records: int
    columns: List[str]
    column_types: Dict[str, FieldType]
    file_path: str
    status: str = "active"  # active | superseded


class ReferenceFile(BaseModel):
    id: str
    name: str
    versions: List[ReferenceFileVersion] = Field(default_factory=list)
    # Where new versions come from — "upload" (a file picked in the
    # browser) or "path" (a local/network file this app reads itself, so
    # an end user never has to manually re-export/re-upload when the
    # underlying reference data changes). See reference_store.sync_now().
    source_mode: str = "upload"
    source_path: Optional[str] = None
    auto_refresh_minutes: Optional[int] = None  # None/0 = no automatic refresh
    last_synced_at: Optional[float] = None
    last_sync_error: Optional[str] = None

    # --- xlsx-specific path-source config. All None (every file saved
    # before this existed, and every CSV path source) => behave exactly as
    # a CSV source, same as today. See reference_store.parse_xlsx_rows(). ---
    source_format: Optional[str] = None       # None -> infer from source_path's extension; "csv" | "xlsx" | "xlsb" to force
    sheet_name: Optional[str] = None          # xlsx only; None -> the workbook's one sheet (error if >1 and unset)
    column_range: Optional[str] = None        # xlsx only, e.g. "A:I"; None -> whole sheet
    # The NAME of a server-side env var holding the password — never the
    # password itself. None means this xlsx isn't password-protected.
    password_env_var: Optional[str] = None
    # Alternative to password_env_var: a password an admin typed directly
    # into the config form, encrypted at rest via secret_crypto.py — never
    # the plaintext. Mutually exclusive with password_env_var (validated
    # in reference_store.configure_source()); at most one should be set.
    encrypted_password: Optional[str] = None

    # @computed_field (not a plain @property) so it actually appears in
    # model_dump()'s output for the frontend — a plain @property is not
    # serialized by Pydantic v2's model_dump() (confirmed: the existing
    # `latest` property below is NOT present in the API's JSON response).
    @computed_field  # type: ignore[prop-decorator]
    @property
    def password_configured(self) -> bool:
        return bool(self.password_env_var or self.encrypted_password)

    @property
    def latest(self) -> Optional[ReferenceFileVersion]:
        return self.versions[-1] if self.versions else None


# --------------------------------------------------------------------------
# Dry run / impact results
# --------------------------------------------------------------------------

class DryRunSummary(BaseModel):
    total_records: int = 0
    matched: int = 0
    not_matched: int = 0
    lookup_failures: int = 0
    errors: int = 0
    execution_time_s: float = 0.0
    match_rate_pct: float = 0.0
    # How many of `matched`/`not_matched` actually got a per-record trace
    # kept in `records` (each capped independently — see workflow_engine's
    # `explain_sample_cap`). Lets the UI say "500 of 1,476 shown" instead of
    # silently displaying a partial list as if it were the complete one.
    matched_shown: int = 0
    not_matched_shown: int = 0


class EnrichmentDiagnostic(BaseModel):
    node_id: str
    label: str
    input_records: int = 0
    successful_lookups: int = 0
    lookup_failures: int = 0
    match_rate_pct: float = 0.0
    duplicate_keys: Dict[str, int] = Field(default_factory=dict)
    unmatched_keys: List[Any] = Field(default_factory=list)


class RecordTraceStep(BaseModel):
    node_id: str
    node_type: NodeType
    label: str
    status: str  # ok | skipped | lookup_miss | error
    detail: str = ""
    fields_added: Dict[str, Any] = Field(default_factory=dict)


class RecordResult(BaseModel):
    record_id: Any
    matched: bool
    trail: List[RecordTraceStep] = Field(default_factory=list)
    outcome: Dict[str, Any] = Field(default_factory=dict)
    final_record: Dict[str, Any] = Field(default_factory=dict)
    error: Optional[str] = None


class DryRunResult(BaseModel):
    id: str = Field(default_factory=lambda: _id("dryrun"))
    rule_id: str
    rule_version: int
    dataset_id: str
    sample_mode: str = "full"
    created_by: str = "system"
    created_at: float = Field(default_factory=time.time)
    summary: DryRunSummary = Field(default_factory=DryRunSummary)
    enrichment: List[EnrichmentDiagnostic] = Field(default_factory=list)
    records: List[RecordResult] = Field(default_factory=list)  # capped sample for UI/explainability
    validation_errors: List[str] = Field(default_factory=list)


# --------------------------------------------------------------------------
# Product-level evaluation — this IS the generic_validator from the
# migration plan: every PUBLISHED, enabled rule for a product, evaluated
# in priority order per that product's conflict_handling. A disabled
# product or a product with zero active rules alerts every record
# (fail-safe default — never silently passes, per the non-negotiable
# requirement), it does not silently no-op.
# --------------------------------------------------------------------------

class ProductRecordResult(BaseModel):
    record_id: Any
    matched: bool
    matched_rule_id: Optional[str] = None
    matched_rule_ids: List[str] = Field(default_factory=list)  # when conflict_handling=all_matching
    outcome: Dict[str, Any] = Field(default_factory=dict)
    trail: List[RecordTraceStep] = Field(default_factory=list)


class ProductEvaluationSummary(BaseModel):
    product: str
    product_enabled: bool = True
    active_rule_count: int = 0
    total_records: int = 0
    matched: int = 0
    not_matched: int = 0
    match_rate_pct: float = 0.0
    fail_safe_triggered: bool = False
    fail_safe_reason: str = ""


class ProductEvaluationResult(BaseModel):
    id: str = Field(default_factory=lambda: _id("producteval"))
    product: str
    # None for product_engine.evaluate_rows() calls made directly against an
    # in-memory row list (no stored dataset involved) — always set for the
    # dataset_id-based evaluate_product() path.
    dataset_id: Optional[str] = None
    created_by: str = "system"
    created_at: float = Field(default_factory=time.time)
    summary: ProductEvaluationSummary = Field(default_factory=lambda: ProductEvaluationSummary(product=""))
    records: List[ProductRecordResult] = Field(default_factory=list)  # capped sample


# --------------------------------------------------------------------------
# Versioning + audit
# --------------------------------------------------------------------------

class RuleSetVersion(BaseModel):
    product: str
    version: int
    file: str
    created_by: str
    created_at: float = Field(default_factory=time.time)
    description: str = ""
    rule_ids_changed: List[str] = Field(default_factory=list)
    dry_run_dataset_id: Optional[str] = None
    dry_run_result_id: Optional[str] = None
    approved_by: Optional[str] = None
    published_at: Optional[float] = None


class AuditEntry(BaseModel):
    id: str = Field(default_factory=lambda: _id("audit"))
    timestamp: float = Field(default_factory=time.time)
    actor: str
    role: Optional[Role] = None
    action: str  # CREATE|EDIT|DELETE|DRY_RUN|SUBMIT|APPROVE|REJECT|PUBLISH|ROLLBACK
    rule_id: Optional[str] = None
    rule_name: Optional[str] = None
    previous_version: Optional[int] = None
    new_version: Optional[int] = None
    dataset_id: Optional[str] = None
    lookup_files: List[str] = Field(default_factory=list)
    dry_run_result_id: Optional[str] = None
    detail: str = ""
