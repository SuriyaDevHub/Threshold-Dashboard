"""Pure-Python test suite for the Rule Designer engines and services.

Run with:  cd backend && .venv/bin/python -m pytest tests/test_rule_designer.py -q
"""
from __future__ import annotations

import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from moto import mock_aws
from pydantic import ValidationError

from app.core import store as dataset_store
from app.core.config import get_settings
from app.modules.rule_designer import (
    calc_ops, condition_engine, day_partitioned_source, draft_store, dry_run_service, explain_service,
    lookup_engine, product_engine, product_registry, reference_store, reference_sync_scheduler,
    rule_store, rule_usage_service, s3_store, secret_crypto, validation_service, version_service,
    workflow_engine, yaml_service,
)
from app.modules.rule_designer.models import (
    Condition, ConditionGroup, ConflictHandling, DeriveSpec, FieldType, LookupConfig, LookupFieldMap, LookupType,
    MissingLookupStrategy, NodeType, Operator, OPERATORS_BY_TYPE, OutcomeAction, PriorityStrategy, Rule, RuleStatus,
    Role, ValueRef, Workflow, WorkflowEdge, WorkflowNode,
)

TEST_PRODUCT = "TESTPROD"
TEST_S3_BUCKET = "test-rule-designer-bucket"


@pytest.fixture(autouse=True)
def isolated_storage(tmp_path, monkeypatch):
    """Every test gets a fresh, fully isolated mocked S3 bucket (via moto)
    for Rule Designer's own durable storage, plus its own local-disk
    directory for pre-submission rule drafts (draft_store), so tests never
    see each other's state or real data — plus a clean product registry
    seeded with one TESTPROD entry. Rule Designer's in-memory dry-run
    results and the (unrelated, still local-disk) dataset cache are reset
    the same way."""
    with mock_aws():
        settings = get_settings()
        monkeypatch.setattr(settings, "S3_BUCKET", TEST_S3_BUCKET)
        monkeypatch.setattr(settings, "RULE_DESIGNER_S3_PREFIX", "rule-designer/")
        monkeypatch.setattr(draft_store, "DRAFTS_DIR", str(tmp_path / "_local_drafts"))

        import boto3
        boto3.client("s3", region_name=settings.S3_REGION).create_bucket(
            Bucket=TEST_S3_BUCKET,
            CreateBucketConfiguration={"LocationConstraint": settings.S3_REGION},
        )

        monkeypatch.setattr(dataset_store.get_settings(), "DATA_DIR", str(tmp_path / "_datasets"))
        dataset_store._MEM.clear()  # noqa: SLF001 — in-memory dataset store is process-global
        dry_run_service._results.clear()  # noqa: SLF001 — in-memory dry-run store is process-global
        yaml_service._rules_cache.clear()  # noqa: SLF001 — bounded-staleness cache is process-global
        reference_store._index_cache_state = None  # noqa: SLF001 — ditto, reference-file index cache
        reference_store._rows_cache.clear()  # noqa: SLF001
        reference_store._lookup_index_cache.clear()  # noqa: SLF001
        day_partitioned_source._cache.clear()  # noqa: SLF001 — ditto, day-partitioned file/index caches
        day_partitioned_source._index_cache.clear()  # noqa: SLF001
        day_partitioned_source._pw_cache.clear()  # noqa: SLF001 — ditto, resolved-Genie-passkey cache
        product_registry._load_cache_state = None  # noqa: SLF001 — ditto, product registry cache

        product_registry.create_product(TEST_PRODUCT, "Test Product", "seeded for tests", "tester")
        yield
        dataset_store._MEM.clear()  # noqa: SLF001
        dry_run_service._results.clear()  # noqa: SLF001
        yaml_service._rules_cache.clear()  # noqa: SLF001
        reference_store._index_cache_state = None  # noqa: SLF001
        reference_store._rows_cache.clear()  # noqa: SLF001
        reference_store._lookup_index_cache.clear()  # noqa: SLF001
        day_partitioned_source._cache.clear()  # noqa: SLF001
        day_partitioned_source._index_cache.clear()  # noqa: SLF001
        day_partitioned_source._pw_cache.clear()  # noqa: SLF001
        product_registry._load_cache_state = None  # noqa: SLF001


def _rule(**kw) -> Rule:
    kw.setdefault("product", TEST_PRODUCT)
    return Rule(**kw)


# --------------------------------------------------------------------------
# calc_ops — CALCULATE nodes' structured formula tree (field/constant/
# operation, never free text) — safety + correctness
# --------------------------------------------------------------------------

def _field(name):
    return {"kind": "field", "field": name}


def _const(value):
    return {"kind": "constant", "value": value}


def _op(op, operands, precision=None):
    node = {"kind": "operation", "op": op, "operands": operands}
    if precision is not None:
        node["precision"] = precision
    return node


def test_calc_ops_basic_arithmetic():
    formula = _op("multiply", [_field("Notional"), _field("Price")])
    assert calc_ops.evaluate_formula(formula, {"Notional": 10, "Price": 2.5}) == 25.0


def test_calc_ops_nested_abs_and_division():
    # abs(booked - ref) / ref * 100
    formula = _op("multiply", [
        _op("divide", [_op("abs", [_op("subtract", [_field("booked"), _field("ref")])]), _field("ref")]),
        _const(100),
    ])
    assert round(calc_ops.evaluate_formula(formula, {"booked": 98, "ref": 100}), 4) == 2.0


def test_calc_ops_division_by_zero_is_a_calc_error():
    formula = _op("divide", [_field("a"), _field("b")])
    with pytest.raises(calc_ops.CalcError):
        calc_ops.evaluate_formula(formula, {"a": 1, "b": 0})


def test_calc_ops_missing_field_raises_calc_error_not_crash():
    formula = _op("add", [_field("a"), _field("b")])
    with pytest.raises(calc_ops.CalcError):
        calc_ops.evaluate_formula(formula, {"a": 1})


def test_calc_ops_unknown_op_raises_calc_error():
    with pytest.raises(calc_ops.CalcError):
        calc_ops.evaluate_formula(_op("frobnicate", [_field("a")]), {"a": 1})


def test_calc_ops_round_uses_precision():
    formula = _op("round", [_field("x")], precision=1)
    assert calc_ops.evaluate_formula(formula, {"x": 1.2345}) == 1.2


def test_calc_ops_null_field_value_treated_as_zero_not_an_error():
    # A field present in the record but null (e.g. a LOOKUP that matched
    # nothing for this one record, or was never populated) used to fail
    # the whole calculation with "null value in formula" — it's now
    # treated as 0 so the formula still evaluates.
    formula = _op("subtract", [_field("deal_margin"), _field("TP_Rates")])
    assert calc_ops.evaluate_formula(formula, {"deal_margin": 10, "TP_Rates": None}) == 10.0


def test_calc_ops_blank_string_field_value_treated_as_zero_not_an_error():
    formula = _op("add", [_field("a"), _field("b")])
    assert calc_ops.evaluate_formula(formula, {"a": 5, "b": "   "}) == 5.0
    assert calc_ops.evaluate_formula(formula, {"a": 5, "b": ""}) == 5.0


def test_calc_ops_non_numeric_present_value_still_raises_calc_error():
    # A null/blank value is treated as "nothing here" (0); a value that IS
    # present but isn't numeric (a typo, "N/A", ...) is a real data
    # problem and must still surface as an error, not also become 0.
    formula = _op("add", [_field("a"), _field("b")])
    with pytest.raises(calc_ops.CalcError):
        calc_ops.evaluate_formula(formula, {"a": 5, "b": "N/A"})


def test_calc_ops_validate_formula_catches_arity_errors():
    # subtract needs >= 2 operands, abs needs exactly 1
    assert calc_ops.validate_formula(_op("subtract", [_field("a")]))
    assert calc_ops.validate_formula(_op("abs", [_field("a"), _field("b")]))
    assert calc_ops.validate_formula(_op("divide", [_field("a"), _field("b")])) == []


def test_calc_ops_fields_referenced_recurses_into_nested_operations():
    formula = _op("multiply", [
        _op("divide", [_op("abs", [_op("subtract", [_field("booked"), _field("ref")])]), _field("ref")]),
        _const(100),
    ])
    assert calc_ops.fields_referenced(formula) == {"booked", "ref"}


def test_calc_ops_describe_formula_renders_readable_text():
    formula = _op("divide", [_field("Deviation_Pct"), _field("Threshold")])
    assert calc_ops.describe_formula(formula) == "(Deviation_Pct / Threshold)"


# --------------------------------------------------------------------------
# condition_engine — nested AND/OR/NOT, all operator families
# --------------------------------------------------------------------------

def test_condition_simple_gt():
    cond = Condition(field="Deviation", operator=Operator.GT, value=ValueRef(type="static", value=5))
    out = condition_engine.eval_tree(cond, {"Deviation": 6.2})
    assert out.result is True
    out2 = condition_engine.eval_tree(cond, {"Deviation": 3.2})
    assert out2.result is False


def test_condition_nested_and_or_not():
    tree = ConditionGroup(operator="AND", children=[
        Condition(field="Currency", operator=Operator.EQ, value=ValueRef(type="static", value="USD")),
        ConditionGroup(operator="OR", children=[
            Condition(field="Deviation", operator=Operator.GT, value=ValueRef(type="static", value=5)),
            Condition(field="Notional", operator=Operator.GT, value=ValueRef(type="static", value=1_000_000)),
        ]),
        ConditionGroup(operator="NOT", children=[
            Condition(field="LegalEntity", operator=Operator.EQ, value=ValueRef(type="static", value="ABC")),
        ]),
    ])
    record = {"Currency": "USD", "Deviation": 1, "Notional": 2_000_000, "LegalEntity": "XYZ"}
    assert condition_engine.eval_tree(tree, record).result is True
    record2 = {"Currency": "USD", "Deviation": 1, "Notional": 2_000_000, "LegalEntity": "ABC"}
    assert condition_engine.eval_tree(tree, record2).result is False


def test_condition_missing_field_is_false_not_error():
    cond = Condition(field="Ghost", operator=Operator.GT, value=ValueRef(type="static", value=1))
    out = condition_engine.eval_tree(cond, {})
    assert out.result is False


def test_condition_eq_matches_float_record_value_against_int_static():
    # A numeric field parsed off a CSV/JSON dataset commonly comes through
    # as a Python float (100.0) even when every value it ever holds is a
    # whole number — str(100.0) == "100.0" never equals str(100) == "100",
    # so a naive str()-based EQ would fail here even though the record and
    # the explain trail both display "100". Reproduces a live report: a
    # condition rendered as "omrctradeDeallevel (100) = 100" in the
    # explainability trail but was marked NO MATCH.
    cond = Condition(field="omrctradeDeallevel", operator=Operator.EQ, value=ValueRef(type="static", value=100))
    out = condition_engine.eval_tree(cond, {"omrctradeDeallevel": 100.0})
    assert out.result is True
    out2 = condition_engine.eval_tree(cond, {"omrctradeDeallevel": 101.0})
    assert out2.result is False


def test_condition_between_and_in():
    between = Condition(field="x", operator=Operator.BETWEEN,
                         value=ValueRef(type="static", value=1), value2=ValueRef(type="static", value=10))
    assert condition_engine.eval_tree(between, {"x": 5}).result is True
    assert condition_engine.eval_tree(between, {"x": 15}).result is False

    in_cond = Condition(field="ccy", operator=Operator.IN,
                         values=[ValueRef(type="static", value="USD"), ValueRef(type="static", value="EUR")])
    assert condition_engine.eval_tree(in_cond, {"ccy": "EUR"}).result is True
    assert condition_engine.eval_tree(in_cond, {"ccy": "GBP"}).result is False


# --------------------------------------------------------------------------
# lookup_engine — exact/composite/range/date, join semantics, duplicates
# --------------------------------------------------------------------------

def _cfg(**kw) -> LookupConfig:
    base = dict(lookup_type=LookupType.EXACT, reference_file_id="ref1",
                join_keys=[{"source": "currency", "reference": "Currency"}],
                fields=[LookupFieldMap(source_column="Threshold", output_field="Threshold")])
    base.update(kw)
    return LookupConfig(**base)


def test_lookup_exact_match_and_miss():
    ref_rows = [{"Currency": "USD", "Threshold": 2.0}, {"Currency": "EUR", "Threshold": 2.5}]
    idx = lookup_engine.build_index(ref_rows, _cfg())
    ok = lookup_engine.apply_lookup({"currency": "USD"}, idx)
    assert ok.status == "matched" and ok.fields_added["Threshold"] == 2.0

    miss = lookup_engine.apply_lookup({"currency": "JPY"}, idx)
    assert miss.status == "missing_null"


def test_lookup_missing_strategy_reject():
    ref_rows = [{"Currency": "USD", "Threshold": 2.0}]
    idx = lookup_engine.build_index(ref_rows, _cfg(missing_strategy=MissingLookupStrategy.REJECT))
    out = lookup_engine.apply_lookup({"currency": "JPY"}, idx)
    assert out.status == "missing_rejected" and out.reject is True


def test_lookup_missing_strategy_default():
    ref_rows = [{"Currency": "USD", "Threshold": 2.0}]
    idx = lookup_engine.build_index(ref_rows, _cfg(missing_strategy=MissingLookupStrategy.DEFAULT,
                                                     default_values={"Threshold": 5.0}))
    out = lookup_engine.apply_lookup({"currency": "JPY"}, idx)
    assert out.status == "missing_default" and out.fields_added["Threshold"] == 5.0


def test_lookup_duplicate_key_detection_and_priority():
    ref_rows = [{"Currency": "USD", "Threshold": 2.0, "prio": 1},
                {"Currency": "USD", "Threshold": 9.0, "prio": 5}]
    cfg = _cfg(priority_strategy=PriorityStrategy.HIGHEST_PRIORITY, priority_field="prio")
    idx = lookup_engine.build_index(ref_rows, cfg)
    assert idx.duplicate_keys == {"USD": 2}
    out = lookup_engine.apply_lookup({"currency": "USD"}, idx)
    assert out.fields_added["Threshold"] == 9.0  # prio=5 wins


def test_lookup_composite_key():
    ref_rows = [{"Currency": "USD", "Entity": "LE1", "Threshold": 2.0},
                {"Currency": "USD", "Entity": "LE2", "Threshold": 4.0}]
    cfg = _cfg(lookup_type=LookupType.COMPOSITE,
               join_keys=[{"source": "currency", "reference": "Currency"},
                          {"source": "entity", "reference": "Entity"}])
    idx = lookup_engine.build_index(ref_rows, cfg)
    out = lookup_engine.apply_lookup({"currency": "USD", "entity": "LE2"}, idx)
    assert out.fields_added["Threshold"] == 4.0


def test_lookup_field_transform_applied_to_looked_up_value():
    ref_rows = [{"Currency": "USD", "Threshold": 2.0, "Desk": "  ny_rates  "}]
    cfg = _cfg(fields=[
        LookupFieldMap(source_column="Threshold", output_field="Threshold"),
        LookupFieldMap(source_column="Desk", output_field="Desk", transform={"op": "trim"}),
    ])
    idx = lookup_engine.build_index(ref_rows, cfg)
    out = lookup_engine.apply_lookup({"currency": "USD"}, idx)
    assert out.fields_added["Threshold"] == 2.0  # untouched — no transform configured
    assert out.fields_added["Desk"] == "ny_rates"  # trimmed


def test_lookup_field_transform_split_and_upper():
    ref_rows = [{"Currency": "USD", "Book": "hkfxo_052"}]
    cfg = _cfg(fields=[LookupFieldMap(
        source_column="Book", output_field="BookSuffix",
        transform={"op": "split", "delimiter": "_", "index": 1},
    )])
    idx = lookup_engine.build_index(ref_rows, cfg)
    out = lookup_engine.apply_lookup({"currency": "USD"}, idx)
    assert out.fields_added["BookSuffix"] == "052"


def test_lookup_field_transform_error_falls_back_to_raw_value():
    ref_rows = [{"Currency": "USD", "Threshold": "not-a-number"}]
    cfg = _cfg(fields=[LookupFieldMap(
        source_column="Threshold", output_field="Threshold", transform={"op": "cast_numeric"},
    )])
    idx = lookup_engine.build_index(ref_rows, cfg)
    out = lookup_engine.apply_lookup({"currency": "USD"}, idx)
    assert out.status == "matched"
    assert out.fields_added["Threshold"] == "not-a-number"  # transform failed, raw value kept


def test_join_key_transform_normalizes_case_mismatch():
    # Record has lowercase currency, reference file has uppercase — an
    # "upper" join-key transform should make them match even though
    # neither side is in the other's native case.
    ref_rows = [{"Currency": "USD", "Threshold": 2.0}]
    cfg = _cfg(join_keys=[{"source": "currency", "reference": "Currency", "transform": {"op": "upper"}}])
    idx = lookup_engine.build_index(ref_rows, cfg)
    out = lookup_engine.apply_lookup({"currency": "usd"}, idx)
    assert out.status == "matched" and out.fields_added["Threshold"] == 2.0


def test_join_key_transform_applies_to_reference_side_too():
    # Reference file has whitespace-padded keys — a "trim" transform
    # applied when building the index (not just when matching a record)
    # is what makes this resolve.
    ref_rows = [{"Currency": "  USD  ", "Threshold": 2.0}]
    cfg = _cfg(join_keys=[{"source": "currency", "reference": "Currency", "transform": {"op": "trim"}}])
    idx = lookup_engine.build_index(ref_rows, cfg)
    out = lookup_engine.apply_lookup({"currency": "USD"}, idx)
    assert out.status == "matched" and out.fields_added["Threshold"] == 2.0


def test_join_key_without_transform_is_unaffected():
    ref_rows = [{"Currency": "USD", "Threshold": 2.0}]
    idx = lookup_engine.build_index(ref_rows, _cfg())  # no transform on the join key
    out = lookup_engine.apply_lookup({"currency": "usd"}, idx)
    assert out.status == "missing_null"  # case mismatch, no transform configured -> no match


def test_lookup_composite_reference_key_concatenates_two_columns():
    # The reference file splits what the dataset treats as one logical
    # "Curve" value across two of its own columns — the join key's
    # reference side names both, concatenated (no separator) to
    # reconstruct the value the source field actually holds.
    ref_rows = [{"CcyCode": "USD", "CurveType": "OIS", "Threshold": 2.0},
                {"CcyCode": "EUR", "CurveType": "OIS", "Threshold": 3.0}]
    cfg = _cfg(join_keys=[{"source": "curve", "reference": ["CcyCode", "CurveType"]}])
    idx = lookup_engine.build_index(ref_rows, cfg)
    out = lookup_engine.apply_lookup({"curve": "USDOIS"}, idx)
    assert out.status == "matched" and out.fields_added["Threshold"] == 2.0
    miss = lookup_engine.apply_lookup({"curve": "GBPOIS"}, idx)
    assert miss.status == "missing_null"


def test_lookup_composite_reference_key_blank_column_contributes_empty_string():
    ref_rows = [{"CcyCode": "USD", "CurveType": None, "Threshold": 2.0}]
    cfg = _cfg(join_keys=[{"source": "curve", "reference": ["CcyCode", "CurveType"]}])
    idx = lookup_engine.build_index(ref_rows, cfg)
    out = lookup_engine.apply_lookup({"curve": "USD"}, idx)  # not "USDNone"
    assert out.status == "matched" and out.fields_added["Threshold"] == 2.0


def test_lookup_composite_reference_key_transform_applies_to_concatenated_value():
    ref_rows = [{"CcyCode": "usd", "CurveType": "ois", "Threshold": 2.0}]
    cfg = _cfg(join_keys=[{"source": "curve", "reference": ["CcyCode", "CurveType"], "transform": {"op": "upper"}}])
    idx = lookup_engine.build_index(ref_rows, cfg)
    out = lookup_engine.apply_lookup({"curve": "USDOIS"}, idx)
    assert out.status == "matched" and out.fields_added["Threshold"] == 2.0


def test_reference_columns_flattens_plain_and_composite_join_keys():
    join_keys = [
        {"source": "a", "reference": "A"},
        {"source": "b", "reference": ["B1", "B2"]},
    ]
    assert lookup_engine.reference_columns(join_keys) == ["A", "B1", "B2"]


# --------------------------------------------------------------------------
# lookup_engine — join-key default_on_miss (retry with a configured
# fallback value when the record's own real value(s) don't match)
# --------------------------------------------------------------------------

def test_default_on_miss_not_consulted_when_the_real_value_already_matches():
    ref_rows = [{"Site": "London", "Rate": 1.1}, {"Site": "DEFAULT", "Rate": 9.9}]
    cfg = _cfg(join_keys=[{"source": "site", "reference": "Site", "default_on_miss": "DEFAULT"}],
               fields=[LookupFieldMap(source_column="Rate", output_field="Rate")])
    idx = lookup_engine.build_index(ref_rows, cfg)
    out = lookup_engine.apply_lookup({"site": "London"}, idx)
    assert out.status == "matched" and out.fields_added["Rate"] == 1.1
    assert "default" not in out.detail.lower()


def test_default_on_miss_plain_source_falls_back_when_real_value_misses():
    ref_rows = [{"Site": "DEFAULT", "Rate": 9.9}]
    cfg = _cfg(join_keys=[{"source": "site", "reference": "Site", "default_on_miss": "DEFAULT"}],
               fields=[LookupFieldMap(source_column="Rate", output_field="Rate")])
    idx = lookup_engine.build_index(ref_rows, cfg)
    out = lookup_engine.apply_lookup({"site": "Mumbai"}, idx)
    assert out.status == "matched" and out.fields_added["Rate"] == 9.9
    assert "default" in out.detail.lower() and "site" in out.detail.lower()


def test_default_on_miss_composite_source_defaults_only_the_configured_component():
    # Site has no curve of its own; CCY's real value must still be used on
    # the retry, not also defaulted — a single fixed fallback string for
    # the whole composite key could never express this.
    ref_rows = [
        {"Site": "London", "CCY": "USD", "Rate": 1.1},
        {"Site": "DEFAULT", "CCY": "USD", "Rate": 2.2},
        {"Site": "DEFAULT", "CCY": "EUR", "Rate": 3.3},
    ]
    cfg = _cfg(join_keys=[{"source": ["site", "ccy"], "reference": ["Site", "CCY"],
                            "default_on_miss": ["DEFAULT", None]}],
               fields=[LookupFieldMap(source_column="Rate", output_field="Rate")])
    idx = lookup_engine.build_index(ref_rows, cfg)

    usd_fallback = lookup_engine.apply_lookup({"site": "Mumbai", "ccy": "USD"}, idx)
    assert usd_fallback.status == "matched" and usd_fallback.fields_added["Rate"] == 2.2

    eur_fallback = lookup_engine.apply_lookup({"site": "Mumbai", "ccy": "EUR"}, idx)
    assert eur_fallback.status == "matched" and eur_fallback.fields_added["Rate"] == 3.3


def test_no_default_on_miss_configured_behaves_exactly_as_before():
    ref_rows = [{"Site": "London", "Rate": 1.1}]
    cfg = _cfg(join_keys=[{"source": "site", "reference": "Site"}],
               fields=[LookupFieldMap(source_column="Rate", output_field="Rate")])
    idx = lookup_engine.build_index(ref_rows, cfg)
    out = lookup_engine.apply_lookup({"site": "Mumbai"}, idx)
    assert out.status == "missing_null"


def test_default_on_miss_combined_with_interpolated_lookup():
    ref_rows = [
        {"Site": "DEFAULT", "DaysToMaturity": 30, "TP": 1.0},
        {"Site": "DEFAULT", "DaysToMaturity": 90, "TP": 2.0},
    ]
    cfg = LookupConfig(
        lookup_type=LookupType.INTERPOLATED, reference_file_id="ref1",
        join_keys=[{"source": "site", "reference": "Site", "default_on_miss": "DEFAULT"}],
        interp_source_field="tenor_days", interp_node_field="DaysToMaturity",
        fields=[LookupFieldMap(source_column="TP", output_field="TP")],
    )
    idx = lookup_engine.build_index(ref_rows, cfg)
    out = lookup_engine.apply_lookup({"site": "Mumbai", "tenor_days": 60}, idx)
    assert out.status == "matched" and out.fields_added["TP"] == 1.5
    assert "default" in out.detail.lower() and "interpolated" in out.detail.lower()


def test_apply_lookup_matched_detail_is_generic_when_lookup_one_has_no_specific_reason():
    ref_rows = [{"Currency": "USD", "Threshold": 2.0}]
    idx = lookup_engine.build_index(ref_rows, _cfg())
    out = lookup_engine.apply_lookup({"currency": "USD"}, idx)
    assert out.status == "matched" and out.detail == "matched 1 candidate(s)"


def test_composite_source_join_key_total_miss_does_not_crash():
    # Regression: a composite source (jk["source"] a list) made the "no
    # reference row for key ..." diagnostic crash with
    # "TypeError: unhashable type: 'list'" — dict(zip(src_cols, ...)) and
    # record.get(c) both choke on a raw list used as a dict key. Reported
    # live against a real deployment once a record's real values (and any
    # configured default) both failed to match anything at all, a case no
    # earlier test exercised (the default_on_miss tests above always end
    # up matching, via the real value or the default).
    ref_rows = [{"Site": "London", "CCY": "USD", "Rate": 1.1}]
    cfg = _cfg(join_keys=[{"source": ["site", "ccy"], "reference": ["Site", "CCY"]}],
               fields=[LookupFieldMap(source_column="Rate", output_field="Rate")])
    idx = lookup_engine.build_index(ref_rows, cfg)
    out = lookup_engine.apply_lookup({"site": "Mumbai", "ccy": "EUR"}, idx)
    assert out.status == "missing_null"


def test_composite_source_join_key_unmatched_diagnostics_do_not_crash():
    # Same regression as above, exercised through run_workflow()'s own
    # enrichment-diagnostics bookkeeping (workflow_engine.py's
    # stats["unmatched"] list), which has an independent
    # `wr.get(jk["source"])` that chokes on a list exactly the same way.
    ref = reference_store.upload_version(
        "composite_src_unmatched", [{"Site": "London", "CCY": "USD", "Rate": 1.1}], "tester")
    wf = Workflow(
        nodes=[
            WorkflowNode(id="in", type=NodeType.INPUT),
            WorkflowNode(id="lk", type=NodeType.LOOKUP, label="Site lookup", lookup=LookupConfig(
                lookup_type=LookupType.EXACT, reference_file_id=ref.id,
                join_keys=[{"source": ["site", "ccy"], "reference": ["Site", "CCY"]}],
                fields=[LookupFieldMap(source_column="Rate", output_field="Rate")],
            )),
        ],
        edges=[WorkflowEdge(source="in", target="lk")],
    )
    results, diagnostics, summary = workflow_engine.run_workflow(
        wf, [{"trade_id": 1, "site": "Mumbai", "ccy": "EUR"}],
        reference_store.reference_loader, record_id_field="trade_id",
    )
    assert summary.lookup_failures == 1
    assert diagnostics[0].unmatched_keys == [["Mumbai", "EUR"]]


def test_lookup_range():
    ref_rows = [{"Risk_Group": "LOW", "Min": 0, "Max": 2}, {"Risk_Group": "MEDIUM", "Min": 2, "Max": 5},
                {"Risk_Group": "HIGH", "Min": 5, "Max": 100}]
    cfg = _cfg(lookup_type=LookupType.RANGE, join_keys=[], range_field="deviation",
               range_low_column="Min", range_high_column="Max",
               fields=[LookupFieldMap(source_column="Risk_Group", output_field="Risk_Group")])
    idx = lookup_engine.build_index(ref_rows, cfg)
    out = lookup_engine.apply_lookup({"deviation": 3.5}, idx)
    assert out.fields_added["Risk_Group"] == "MEDIUM"


def test_lookup_date_range():
    ref_rows = [{"Rate": 1.1, "From": "2024-01-01", "To": "2024-06-30"},
                {"Rate": 1.2, "From": "2024-07-01", "To": "2024-12-31"}]
    cfg = _cfg(lookup_type=LookupType.DATE, join_keys=[], date_field="trade_date",
               date_from_column="From", date_to_column="To",
               fields=[LookupFieldMap(source_column="Rate", output_field="Rate")])
    idx = lookup_engine.build_index(ref_rows, cfg)
    out = lookup_engine.apply_lookup({"trade_date": "2024-08-15"}, idx)
    assert out.fields_added["Rate"] == 1.2


# --------------------------------------------------------------------------
# lookup_engine — LookupType.INTERPOLATED (curve/tenor-ladder interpolation)
# --------------------------------------------------------------------------

def _curve_cfg(**kw) -> LookupConfig:
    base = dict(
        lookup_type=LookupType.INTERPOLATED, reference_file_id="ref1",
        join_keys=[{"source": "curve", "reference": "CurveKey"}],
        interp_source_field="tenor_days", interp_node_field="DaysToMaturity",
        fields=[LookupFieldMap(source_column="TP", output_field="TP")],
    )
    base.update(kw)
    return LookupConfig(**base)


_CURVE_LADDER = [
    {"CurveKey": "LondonCHFCOF", "DaysToMaturity": 30, "TP": 1.0},
    {"CurveKey": "LondonCHFCOF", "DaysToMaturity": 60, "TP": 2.0},
    {"CurveKey": "LondonCHFCOF", "DaysToMaturity": 90, "TP": 4.0},
]


def test_lookup_interpolated_exact_node_hit_returns_value_unchanged():
    idx = lookup_engine.build_index(_CURVE_LADDER, _curve_cfg())
    out = lookup_engine.apply_lookup({"curve": "LondonCHFCOF", "tenor_days": 60}, idx)
    assert out.status == "matched" and out.fields_added["TP"] == 2.0


def test_lookup_interpolated_between_two_nodes_computes_linear_interpolation():
    idx = lookup_engine.build_index(_CURVE_LADDER, _curve_cfg())
    out = lookup_engine.apply_lookup({"curve": "LondonCHFCOF", "tenor_days": 45}, idx)
    assert out.status == "matched" and out.fields_added["TP"] == 1.5  # halfway between 1.0 and 2.0


def test_lookup_interpolated_below_range_clamps_to_shortest_node():
    idx = lookup_engine.build_index(_CURVE_LADDER, _curve_cfg())
    out = lookup_engine.apply_lookup({"curve": "LondonCHFCOF", "tenor_days": 5}, idx)
    assert out.status == "matched" and out.fields_added["TP"] == 1.0


def test_lookup_interpolated_above_range_clamps_to_longest_node():
    idx = lookup_engine.build_index(_CURVE_LADDER, _curve_cfg())
    out = lookup_engine.apply_lookup({"curve": "LondonCHFCOF", "tenor_days": 365}, idx)
    assert out.status == "matched" and out.fields_added["TP"] == 4.0


def test_lookup_interpolated_single_node_curve_returns_that_node_for_any_target():
    ref_rows = [{"CurveKey": "SingleNode", "DaysToMaturity": 45, "TP": 9.9}]
    idx = lookup_engine.build_index(ref_rows, _curve_cfg())
    below = lookup_engine.apply_lookup({"curve": "SingleNode", "tenor_days": 5}, idx)
    above = lookup_engine.apply_lookup({"curve": "SingleNode", "tenor_days": 500}, idx)
    assert below.fields_added["TP"] == 9.9
    assert above.fields_added["TP"] == 9.9


def test_lookup_interpolated_out_of_range_reject_yields_missing():
    idx = lookup_engine.build_index(_CURVE_LADDER, _curve_cfg(interp_out_of_range="reject"))
    out = lookup_engine.apply_lookup({"curve": "LondonCHFCOF", "tenor_days": 5}, idx)
    assert out.status == "missing_null"


def test_lookup_interpolated_multiple_fields_interpolate_independently():
    ref_rows = [
        {"CurveKey": "USDCOF", "DaysToMaturity": 30, "Bid": 1.0, "Ask": 1.2},
        {"CurveKey": "USDCOF", "DaysToMaturity": 90, "Bid": 2.0, "Ask": 2.8},
    ]
    cfg = _curve_cfg(fields=[
        LookupFieldMap(source_column="Bid", output_field="Bid"),
        LookupFieldMap(source_column="Ask", output_field="Ask"),
    ])
    idx = lookup_engine.build_index(ref_rows, cfg)
    out = lookup_engine.apply_lookup({"curve": "USDCOF", "tenor_days": 60}, idx)
    assert out.fields_added["Bid"] == 1.5  # halfway: 1.0 -> 2.0
    assert out.fields_added["Ask"] == 2.0  # halfway: 1.2 -> 2.8


def test_lookup_interpolated_unknown_curve_key_yields_missing():
    idx = lookup_engine.build_index(_CURVE_LADDER, _curve_cfg())
    out = lookup_engine.apply_lookup({"curve": "NoSuchCurve", "tenor_days": 45}, idx)
    assert out.status == "missing_null"


def test_lookup_interpolated_non_numeric_source_field_yields_missing():
    idx = lookup_engine.build_index(_CURVE_LADDER, _curve_cfg())
    out = lookup_engine.apply_lookup({"curve": "LondonCHFCOF", "tenor_days": "not-a-number"}, idx)
    assert out.status == "missing_null"


def test_lookup_interpolated_duplicate_nodes_per_curve_key_are_not_flagged_as_duplicates():
    # Many rows sharing one curve key is the whole point here (the tenor
    # ladder), unlike EXACT/COMPOSITE where it's an ambiguous-match warning.
    idx = lookup_engine.build_index(_CURVE_LADDER, _curve_cfg())
    assert idx.duplicate_keys == {}


def test_lookup_interpolated_field_with_gap_at_exact_tenor_falls_back_to_neighbors():
    # BidLow has no quote at day 60 (the exact tenor hit) but AskHigh
    # does — each field must find its own nearest available data
    # independently: BidLow should interpolate around its own gap using
    # days 30/90, while AskHigh uses its own exact 60-day quote directly,
    # on the very same record.
    ref_rows = [
        {"CurveKey": "USDCOF", "DaysToMaturity": 30, "BidLow": 1.0, "AskHigh": 1.5},
        {"CurveKey": "USDCOF", "DaysToMaturity": 60, "BidLow": None, "AskHigh": 2.0},
        {"CurveKey": "USDCOF", "DaysToMaturity": 90, "BidLow": 3.0, "AskHigh": 2.5},
    ]
    cfg = _curve_cfg(fields=[
        LookupFieldMap(source_column="BidLow", output_field="BidLow"),
        LookupFieldMap(source_column="AskHigh", output_field="AskHigh"),
    ])
    idx = lookup_engine.build_index(ref_rows, cfg)
    out = lookup_engine.apply_lookup({"curve": "USDCOF", "tenor_days": 60}, idx)
    assert out.status == "matched"
    assert out.fields_added["BidLow"] == 2.0  # halfway 1.0 -> 3.0, skipping the blank at 60
    assert out.fields_added["AskHigh"] == 2.0  # its own exact 60-day quote, unaffected by BidLow's gap


def test_lookup_interpolated_field_with_no_data_anywhere_is_blank_others_unaffected():
    ref_rows = [
        {"CurveKey": "USDCOF", "DaysToMaturity": 30, "BidLow": None, "AskHigh": 1.5},
        {"CurveKey": "USDCOF", "DaysToMaturity": 90, "BidLow": None, "AskHigh": 2.5},
    ]
    cfg = _curve_cfg(fields=[
        LookupFieldMap(source_column="BidLow", output_field="BidLow"),
        LookupFieldMap(source_column="AskHigh", output_field="AskHigh"),
    ])
    idx = lookup_engine.build_index(ref_rows, cfg)
    out = lookup_engine.apply_lookup({"curve": "USDCOF", "tenor_days": 60}, idx)
    assert out.status == "matched"  # the curve key itself still matched
    assert out.fields_added["BidLow"] is None  # no usable data for this field anywhere on the curve
    assert out.fields_added["AskHigh"] == 2.0  # unaffected by BidLow having none at all


def test_build_index_interpolated_precomputes_sorted_per_field_points_once():
    # White-box check on the performance refactor itself: build_index()
    # must do the parsing/sorting once, not leave it for every lookup
    # call to redo.
    ref_rows = [
        {"CurveKey": "USDCOF", "DaysToMaturity": 90, "TP": 4.0},
        {"CurveKey": "USDCOF", "DaysToMaturity": 30, "TP": 1.0},
        {"CurveKey": "USDCOF", "DaysToMaturity": 60, "TP": 2.0},
    ]
    idx = lookup_engine.build_index(ref_rows, _curve_cfg())
    key = ("USDCOF",)
    nodes = idx.interp_cache[key]
    assert nodes.days == [30, 60, 90]
    assert nodes.field_points["TP"] == [(30, 1.0), (60, 2.0), (90, 4.0)]


def test_concat_and_composite_reference_key_feed_interpolated_lookup_end_to_end():
    ref_rows = [
        {"CurveA": "USD", "CurveB": "OIS", "DaysToMaturity": 30, "Rate": 1.0},
        {"CurveA": "USD", "CurveB": "OIS", "DaysToMaturity": 90, "Rate": 2.0},
    ]
    lookup_ref = reference_store.upload_version("curve_interp_ref", ref_rows, "tester")
    wf = Workflow(
        nodes=[
            WorkflowNode(id="in", type=NodeType.INPUT),
            WorkflowNode(id="tx", type=NodeType.TRANSFORM, transform={
                "op": "concat", "output_field": "curve_key", "fields": ["ccy", "curve_type"],
            }),
            WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=LookupConfig(
                lookup_type=LookupType.INTERPOLATED, reference_file_id=lookup_ref.id,
                join_keys=[{"source": "curve_key", "reference": ["CurveA", "CurveB"]}],
                interp_source_field="tenor_days", interp_node_field="DaysToMaturity",
                fields=[LookupFieldMap(source_column="Rate", output_field="Rate")],
            )),
        ],
        edges=[WorkflowEdge(source="in", target="tx"), WorkflowEdge(source="tx", target="lk")],
    )
    results, _, summary = workflow_engine.run_workflow(
        wf, [{"trade_id": 1, "ccy": "USD", "curve_type": "OIS", "tenor_days": 60}],
        reference_store.reference_loader, record_id_field="trade_id",
    )
    assert summary.matched == 1
    assert results[0].final_record["Rate"] == 1.5


def test_validate_lookup_config_interpolated_requires_node_and_source_fields():
    ref = reference_store.upload_version(
        "curve_validate_missing_cfg", [{"CurveKey": "USDOIS", "DaysToMaturity": 30, "TP": 1.0}], "tester",
    )
    cfg = LookupConfig(
        lookup_type=LookupType.INTERPOLATED, reference_file_id=ref.id,
        join_keys=[{"source": "curve", "reference": "CurveKey"}],
        fields=[LookupFieldMap(source_column="TP", output_field="TP")],
        # interp_source_field/interp_node_field left unset
    )
    result = validation_service.ValidationResult()
    validation_service.validate_lookup_config("Node", cfg, result)
    assert not result.ok
    assert any("reference node column" in e for e in result.errors)
    assert any("source tenor field" in e for e in result.errors)


def test_validate_lookup_config_interpolated_reports_missing_node_column():
    ref = reference_store.upload_version(
        "curve_validate_missing_col", [{"CurveKey": "USDOIS", "TP": 1.0}], "tester",
    )
    cfg = LookupConfig(
        lookup_type=LookupType.INTERPOLATED, reference_file_id=ref.id,
        join_keys=[{"source": "curve", "reference": "CurveKey"}],
        interp_source_field="tenor_days", interp_node_field="DaysToMaturity",  # doesn't exist on the file
        fields=[LookupFieldMap(source_column="TP", output_field="TP")],
    )
    result = validation_service.ValidationResult()
    validation_service.validate_lookup_config("Node", cfg, result)
    assert not result.ok
    assert any("DaysToMaturity" in e for e in result.errors)


def test_validate_workflow_flags_unavailable_interp_source_field():
    ref = reference_store.upload_version(
        "curve_validate_avail", [{"CurveKey": "USDOIS", "DaysToMaturity": 30, "TP": 1.0}], "tester",
    )
    wf = Workflow(nodes=[
        WorkflowNode(id="in", type=NodeType.INPUT),
        WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=LookupConfig(
            lookup_type=LookupType.INTERPOLATED, reference_file_id=ref.id,
            join_keys=[{"source": "curve", "reference": "CurveKey"}],
            interp_source_field="not_a_real_field", interp_node_field="DaysToMaturity",
            fields=[LookupFieldMap(source_column="TP", output_field="TP")],
        )),
    ], edges=[WorkflowEdge(source="in", target="lk")])
    rule = _rule(rule_id="R-INTERP-AVAIL", name="R-INTERP-AVAIL", required_columns=["curve"], workflow=wf)
    result = validation_service.validate_workflow(rule, {"curve": FieldType.STRING})
    assert not result.ok
    assert any("not_a_real_field" in e for e in result.errors)


def test_validate_workflow_flags_unavailable_composite_source_column():
    ref = reference_store.upload_version(
        "composite_src_validate_avail", [{"Site": "London", "CCY": "USD", "Rate": 1.1}], "tester",
    )
    wf = Workflow(nodes=[
        WorkflowNode(id="in", type=NodeType.INPUT),
        WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=LookupConfig(
            lookup_type=LookupType.EXACT, reference_file_id=ref.id,
            join_keys=[{"source": ["site", "not_a_real_field"], "reference": ["Site", "CCY"]}],
            fields=[LookupFieldMap(source_column="Rate", output_field="Rate")],
        )),
    ], edges=[WorkflowEdge(source="in", target="lk")])
    rule = _rule(rule_id="R-COMPSRC-AVAIL", name="R-COMPSRC-AVAIL", required_columns=["site"], workflow=wf)
    result = validation_service.validate_workflow(rule, {"site": FieldType.STRING})
    assert not result.ok
    assert any("not_a_real_field" in e for e in result.errors)


# --------------------------------------------------------------------------
# workflow_engine — end-to-end pipeline execution
# --------------------------------------------------------------------------

def _demo_workflow(ref_id: str) -> Workflow:
    nodes = [
        WorkflowNode(id="in", type=NodeType.INPUT),
        WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=LookupConfig(
            lookup_type=LookupType.EXACT, reference_file_id=ref_id,
            join_keys=[{"source": "currency", "reference": "Currency"}],
            fields=[LookupFieldMap(source_column="Threshold", output_field="Threshold")],
            missing_strategy=MissingLookupStrategy.DEFAULT, default_values={"Threshold": 5.0},
        )),
        WorkflowNode(id="calc", type=NodeType.CALCULATE,
                     calculate=DeriveSpec(output_field="Ratio", formula=_op("divide", [_field("Deviation"), _field("Threshold")]))),
        WorkflowNode(id="cond", type=NodeType.CONDITION, condition=ConditionGroup(operator="AND", children=[
            Condition(field="Deviation", operator=Operator.GT, value=ValueRef(type="column", name="Threshold")),
        ])),
        WorkflowNode(id="out", type=NodeType.OUTCOME, outcomes=[
            OutcomeAction(field="Alert", value=ValueRef(type="static", value=True)),
        ]),
    ]
    edges = [WorkflowEdge(source="in", target="lk"), WorkflowEdge(source="lk", target="calc"),
             WorkflowEdge(source="calc", target="cond"), WorkflowEdge(source="cond", target="out")]
    return Workflow(nodes=nodes, edges=edges)


def test_calculate_node_does_not_error_when_upstream_lookup_leaves_field_null():
    # Regression: a CALCULATE formula used to fail the whole step
    # ("null value in formula") whenever one of its fields was null —
    # e.g. a LOOKUP that matched nothing for this record and left its
    # enriched field null (missing_strategy continue_null, the default).
    # It's now treated as 0, same as if an admin had typed 0 in by hand.
    ref = reference_store.upload_version("ccy_ref_null_calc", [{"Currency": "USD", "Threshold": 2.0}], "tester")
    wf = Workflow(
        nodes=[
            WorkflowNode(id="in", type=NodeType.INPUT),
            WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=LookupConfig(
                lookup_type=LookupType.EXACT, reference_file_id=ref.id,
                join_keys=[{"source": "currency", "reference": "Currency"}],
                fields=[LookupFieldMap(source_column="Threshold", output_field="Threshold")],
            )),
            WorkflowNode(id="calc", type=NodeType.CALCULATE, calculate=DeriveSpec(
                output_field="Ratio", formula=_op("subtract", [_field("Deviation"), _field("Threshold")]))),
        ],
        edges=[WorkflowEdge(source="in", target="lk"), WorkflowEdge(source="lk", target="calc")],
    )
    results, _, summary = workflow_engine.run_workflow(
        wf, [{"trade_id": 1, "currency": "EUR", "Deviation": 7.0}],  # EUR has no reference row -> Threshold stays null
        reference_store.reference_loader, record_id_field="trade_id",
    )
    calc_step = next(s for s in results[0].trail if s.node_type == NodeType.CALCULATE)
    assert calc_step.status == "ok"
    assert results[0].final_record["Ratio"] == 7.0  # 7.0 - 0 (null treated as 0)


def _self_group_workflow(group_by_field: str, selector=None, missing_strategy=MissingLookupStrategy.CONTINUE_NULL,
                          default_values=None) -> Workflow:
    lookup = LookupConfig(
        lookup_type=LookupType.SELF_GROUP, group_by_field=group_by_field, selector=selector,
        fields=[LookupFieldMap(source_column="pnl", output_field="parent_pnl"),
                LookupFieldMap(source_column="threshold", output_field="parent_threshold")],
        missing_strategy=missing_strategy, default_values=default_values or {},
    )
    nodes = [WorkflowNode(id="in", type=NodeType.INPUT), WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=lookup)]
    return Workflow(nodes=nodes, edges=[WorkflowEdge(source="in", target="lk")])


def test_self_group_lookup_broadcasts_parent_row_to_siblings():
    # Mirrors the legacy FxoValidator's LN Murex/Margin grouping: rows
    # sharing a deal reference, one flagged as parent, whose PnL/threshold
    # should be visible on every row in the group — not just the parent's
    # own record — so downstream CALCULATE/CONDITION nodes can evaluate
    # against it per row.
    selector = ConditionGroup(operator="AND", children=[
        Condition(field="is_parent", operator=Operator.EQ, value=ValueRef(type="static", value="Y")),
    ])
    wf = _self_group_workflow("dealref", selector=selector)
    rows = [
        {"trade_id": 1, "dealref": "D1", "is_parent": "Y", "pnl": 1000.0, "threshold": 500.0},
        {"trade_id": 2, "dealref": "D1", "is_parent": "N", "pnl": None, "threshold": None},
        {"trade_id": 3, "dealref": "D1", "is_parent": "N", "pnl": None, "threshold": None},
        {"trade_id": 4, "dealref": "D2", "is_parent": "N", "pnl": 10.0, "threshold": 1.0},  # no parent in D2
    ]
    results, diagnostics, summary = workflow_engine.run_workflow(wf, rows, reference_store.reference_loader,
                                                                   record_id_field="trade_id")
    by_id = {r.record_id: r for r in results}
    assert by_id[1].final_record["parent_pnl"] == 1000.0
    assert by_id[2].final_record["parent_pnl"] == 1000.0  # broadcast from D1's parent
    assert by_id[3].final_record["parent_threshold"] == 500.0
    assert by_id[4].final_record["parent_pnl"] is None  # D2 has no row satisfying the selector
    assert diagnostics[0].successful_lookups == 3
    assert diagnostics[0].lookup_failures == 1


def test_self_group_lookup_falls_back_to_first_row_without_a_selector():
    wf = _self_group_workflow("dealref", selector=None)
    rows = [
        {"trade_id": 1, "dealref": "D1", "pnl": 42.0, "threshold": 7.0},
        {"trade_id": 2, "dealref": "D1", "pnl": 99.0, "threshold": 8.0},
    ]
    results, _, _ = workflow_engine.run_workflow(wf, rows, reference_store.reference_loader, record_id_field="trade_id")
    by_id = {r.record_id: r for r in results}
    assert by_id[2].final_record["parent_pnl"] == 42.0  # first row of the group, not its own


def test_self_group_lookup_missing_strategy_default_when_group_key_absent():
    wf = _self_group_workflow("dealref", missing_strategy=MissingLookupStrategy.DEFAULT,
                               default_values={"parent_pnl": 0.0, "parent_threshold": 0.0})
    rows = [{"trade_id": 1, "dealref": "", "pnl": 5.0, "threshold": 1.0}]  # blank group key -> excluded from grouping
    results, _, _ = workflow_engine.run_workflow(wf, rows, reference_store.reference_loader, record_id_field="trade_id")
    assert results[0].final_record["parent_pnl"] == 0.0


def test_self_group_lookup_sum_aggregate_across_group():
    # Mirrors the legacy FxoValidator's TH structure grouping (OAR-FXO-004):
    # sum PnL across every deal sharing a structure id (not just one
    # representative deal's own PnL), while the threshold is broadcast
    # from the group's first row same as any other self_group field.
    lookup = LookupConfig(
        lookup_type=LookupType.SELF_GROUP, group_by_field="structure_id",
        fields=[
            LookupFieldMap(source_column="pnl", output_field="total_pnl", aggregate="sum"),
            LookupFieldMap(source_column="threshold", output_field="structure_threshold"),
        ],
    )
    wf = Workflow(nodes=[WorkflowNode(id="in", type=NodeType.INPUT), WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=lookup)],
                  edges=[WorkflowEdge(source="in", target="lk")])
    rows = [
        {"trade_id": 1, "structure_id": "S1", "pnl": 100.0, "threshold": 500.0},
        {"trade_id": 2, "structure_id": "S1", "pnl": 250.0, "threshold": None},
        {"trade_id": 3, "structure_id": "S1", "pnl": 200.0, "threshold": None},
        {"trade_id": 4, "structure_id": "S2", "pnl": None, "threshold": 10.0},  # no numeric pnl anywhere in S2
    ]
    results, _, _ = workflow_engine.run_workflow(wf, rows, reference_store.reference_loader, record_id_field="trade_id")
    by_id = {r.record_id: r for r in results}
    assert by_id[1].final_record["total_pnl"] == 550.0  # 100 + 250 + 200, not just row 1's own 100
    assert by_id[2].final_record["total_pnl"] == 550.0  # broadcast to every row in S1
    assert by_id[1].final_record["structure_threshold"] == 500.0  # plain broadcast from the group's first row
    assert by_id[4].final_record["total_pnl"] is None  # sum of zero numeric values -> no data, not 0.0


def test_self_group_lookup_composite_group_by_only_groups_when_every_field_matches():
    # BTB (back-to-back) trade detection: two legs only count as a pair
    # when BOTH CCY and Tenor match, not just CCY. group_by_fields is the
    # composite extension beyond the single required group_by_field.
    lookup = LookupConfig(
        lookup_type=LookupType.SELF_GROUP, group_by_field="ccy", group_by_fields=["tenor"],
        fields=[
            LookupFieldMap(source_column="is_rtl", output_field="rtl_count", aggregate="sum"),
            LookupFieldMap(source_column="is_other", output_field="other_count", aggregate="sum"),
            LookupFieldMap(source_column="trade_id", output_field="leg_count", aggregate="count"),
            LookupFieldMap(source_column="notional", output_field="notional_min", aggregate="min"),
            LookupFieldMap(source_column="notional", output_field="notional_max", aggregate="max"),
        ],
    )
    wf = Workflow(nodes=[WorkflowNode(id="in", type=NodeType.INPUT), WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=lookup)],
                  edges=[WorkflowEdge(source="in", target="lk")])
    rows = [
        # Same CCY, same Tenor -> a genuine pair.
        {"trade_id": 1, "ccy": "USD", "tenor": "5Y", "notional": 100.0, "is_rtl": 1, "is_other": 0},
        {"trade_id": 2, "ccy": "USD", "tenor": "5Y", "notional": 100.0, "is_rtl": 0, "is_other": 1},
        # Same CCY but a DIFFERENT tenor -> must stay isolated, not merged
        # into the USD/5Y group above (the exact bug composite grouping
        # fixes: CCY alone would have wrongly pulled this in).
        {"trade_id": 3, "ccy": "USD", "tenor": "10Y", "notional": 50.0, "is_rtl": 1, "is_other": 0},
    ]
    results, _, _ = workflow_engine.run_workflow(wf, rows, reference_store.reference_loader, record_id_field="trade_id")
    by_id = {r.record_id: r for r in results}
    assert by_id[1].final_record["leg_count"] == 2.0
    assert by_id[2].final_record["leg_count"] == 2.0
    assert by_id[1].final_record["rtl_count"] == 1.0
    assert by_id[1].final_record["other_count"] == 1.0
    assert by_id[1].final_record["notional_min"] == by_id[1].final_record["notional_max"] == 100.0
    # Trade 3 never grouped with 1/2 despite sharing CCY — its own group
    # (USD/10Y) has only itself in it.
    assert by_id[3].final_record["leg_count"] == 1.0
    assert by_id[3].final_record["other_count"] == 0.0


def test_self_group_lookup_single_field_unaffected_when_group_by_fields_empty():
    # Backward compatibility: every rule authored before composite
    # grouping existed has group_by_fields == [] (the default) and must
    # behave exactly as before -- single-field grouping, no behavior change.
    wf = _self_group_workflow("dealref", selector=None)
    rows = [
        {"trade_id": 1, "dealref": "D1", "pnl": 42.0, "threshold": 7.0},
        {"trade_id": 2, "dealref": "D1", "pnl": 99.0, "threshold": 8.0},
    ]
    results, _, _ = workflow_engine.run_workflow(wf, rows, reference_store.reference_loader, record_id_field="trade_id")
    by_id = {r.record_id: r for r in results}
    assert by_id[2].final_record["parent_pnl"] == 42.0  # first row of the group, not its own


def test_self_group_lookup_sees_an_upstream_transform_nodes_derived_field():
    # Regression for a real reported bug: a TRANSFORM node deriving a
    # field (e.g. a value_map flag) earlier in the SAME workflow used to
    # be invisible to a later self_group LOOKUP's aggregate entirely --
    # not a wrong type, the field was never computed on the raw rows
    # self_group groups over (its index is built once, up front, from the
    # pristine input rows -- see _self_group_reference_rows). The flag was
    # correctly 1/0 on each record's own final_record, but the self_group
    # `sum` aggregate over it silently came back None for every row.
    transform = {"field": "counterparty", "op": "value_map",
                 "rules": [{"contains": "RTL", "value": "1"}], "default": "0", "output_field": "is_rtl_leg"}
    lookup = LookupConfig(
        lookup_type=LookupType.SELF_GROUP, group_by_field="ccy",
        fields=[LookupFieldMap(source_column="is_rtl_leg", output_field="rtl_leg_count", aggregate="sum")],
    )
    wf = Workflow(
        nodes=[
            WorkflowNode(id="in", type=NodeType.INPUT),
            WorkflowNode(id="tf", type=NodeType.TRANSFORM, transform=transform),
            WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=lookup),
        ],
        edges=[WorkflowEdge(source="in", target="tf"), WorkflowEdge(source="tf", target="lk")],
    )
    rows = [
        {"trade_id": 1, "ccy": "USD", "counterparty": "RTL"},
        {"trade_id": 2, "ccy": "USD", "counterparty": "MIDLLOH"},
    ]
    results, _, _ = workflow_engine.run_workflow(wf, rows, reference_store.reference_loader, record_id_field="trade_id")
    by_id = {r.record_id: r for r in results}
    assert by_id[1].final_record["is_rtl_leg"] == "1"  # the transform itself always worked on the record's own fields
    assert by_id[1].final_record["rtl_leg_count"] == 1.0  # the self_group aggregate now sees it too
    assert by_id[2].final_record["rtl_leg_count"] == 1.0  # broadcast across the group


def test_self_group_lookup_sees_an_upstream_calculate_nodes_derived_field():
    calc = DeriveSpec(output_field="notional_usd", formula=_op("multiply", [_field("notional"), _field("fx_rate")]))
    lookup = LookupConfig(
        lookup_type=LookupType.SELF_GROUP, group_by_field="ccy",
        fields=[LookupFieldMap(source_column="notional_usd", output_field="total_notional_usd", aggregate="sum")],
    )
    wf = Workflow(
        nodes=[
            WorkflowNode(id="in", type=NodeType.INPUT),
            WorkflowNode(id="calc", type=NodeType.CALCULATE, calculate=calc),
            WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=lookup),
        ],
        edges=[WorkflowEdge(source="in", target="calc"), WorkflowEdge(source="calc", target="lk")],
    )
    rows = [
        {"trade_id": 1, "ccy": "EUR", "notional": 100.0, "fx_rate": 1.1},
        {"trade_id": 2, "ccy": "EUR", "notional": 50.0, "fx_rate": 1.1},
    ]
    results, _, _ = workflow_engine.run_workflow(wf, rows, reference_store.reference_loader, record_id_field="trade_id")
    by_id = {r.record_id: r for r in results}
    assert by_id[1].final_record["total_notional_usd"] == pytest.approx(165.0)  # (100+50)*1.1
    assert by_id[2].final_record["total_notional_usd"] == pytest.approx(165.0)


def test_self_group_lookup_downstream_transform_still_not_visible_to_grouping():
    # A TRANSFORM node AFTER the self_group LOOKUP in the canvas must NOT
    # be replayed into its grouping -- only genuinely upstream nodes
    # should be, otherwise this fix would be reading the pipeline's
    # future state rather than its past.
    transform_after = {"field": "ccy", "op": "lower", "output_field": "ccy_lower"}
    lookup = LookupConfig(
        lookup_type=LookupType.SELF_GROUP, group_by_field="ccy",
        fields=[LookupFieldMap(source_column="trade_id", output_field="leg_count", aggregate="count")],
    )
    wf = Workflow(
        nodes=[
            WorkflowNode(id="in", type=NodeType.INPUT),
            WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=lookup),
            WorkflowNode(id="tf", type=NodeType.TRANSFORM, transform=transform_after),
        ],
        edges=[WorkflowEdge(source="in", target="lk"), WorkflowEdge(source="lk", target="tf")],
    )
    rows = [{"trade_id": 1, "ccy": "USD"}, {"trade_id": 2, "ccy": "USD"}]
    results, _, _ = workflow_engine.run_workflow(wf, rows, reference_store.reference_loader, record_id_field="trade_id")
    by_id = {r.record_id: r for r in results}
    assert by_id[1].final_record["leg_count"] == 2.0  # grouping itself still works
    assert by_id[1].final_record["ccy_lower"] == "usd"  # the downstream transform still runs normally afterward


def test_self_group_lookup_first_aggregate_skips_blank_representative_row():
    # OAR-FXO-004's threshold: the group's first row happens to have a
    # blank threshold, but a later row in the same structure has one —
    # "first" should find that non-null value rather than broadcasting the
    # representative (first) row's own blank one.
    lookup = LookupConfig(
        lookup_type=LookupType.SELF_GROUP, group_by_field="structure_id",
        fields=[LookupFieldMap(source_column="threshold", output_field="structure_threshold", aggregate="first")],
    )
    wf = Workflow(nodes=[WorkflowNode(id="in", type=NodeType.INPUT), WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=lookup)],
                  edges=[WorkflowEdge(source="in", target="lk")])
    rows = [
        {"trade_id": 1, "structure_id": "S1", "threshold": None},
        {"trade_id": 2, "structure_id": "S1", "threshold": 750.0},
        {"trade_id": 3, "structure_id": "S1", "threshold": 900.0},
    ]
    results, _, _ = workflow_engine.run_workflow(wf, rows, reference_store.reference_loader, record_id_field="trade_id")
    assert results[0].final_record["structure_threshold"] == 750.0  # not row 1's own None, not row 3's 900


def test_self_group_lookup_two_aggregates_on_same_source_column_dont_clobber():
    # Regression: sum and count of the same source_column ("pnl") used to
    # be written into the representative row under that one shared key, so
    # whichever field mapping's aggregate ran last silently overwrote the
    # other's — both output fields would end up equal.
    lookup = LookupConfig(
        lookup_type=LookupType.SELF_GROUP, group_by_field="dealref",
        fields=[
            LookupFieldMap(source_column="pnl", output_field="total_pnl", aggregate="sum"),
            LookupFieldMap(source_column="pnl", output_field="deal_count", aggregate="count"),
        ],
    )
    wf = Workflow(nodes=[WorkflowNode(id="in", type=NodeType.INPUT), WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=lookup)],
                  edges=[WorkflowEdge(source="in", target="lk")])
    rows = [
        {"trade_id": 1, "dealref": "D1", "pnl": 100.0},
        {"trade_id": 2, "dealref": "D1", "pnl": 50.0},
        {"trade_id": 3, "dealref": "D1", "pnl": 25.0},
    ]
    results, _, _ = workflow_engine.run_workflow(wf, rows, reference_store.reference_loader, record_id_field="trade_id")
    fr = results[0].final_record
    assert fr["total_pnl"] == 175.0
    assert fr["deal_count"] == 3.0


def test_parse_csv_text_strips_whitespace_from_header_names():
    # Regression: a space after the comma in the header ("Currency,
    # Threshold") is a completely ordinary export shape, but used to
    # produce a row keyed ' Threshold' (leading space) that silently
    # never matched a LOOKUP field mapping's source_column of
    # "Threshold" — picked from the UI's own column dropdown, which is
    # itself built from these same (dirty) keys, so it matched AT
    # CONFIG TIME but silently broke the moment the file was next
    # uploaded/synced with even slightly different header whitespace.
    rows = reference_store.parse_csv_text("Currency, Threshold\nUSD,5\n")
    assert rows == [{"Currency": "USD", "Threshold": "5"}]


def test_dirty_header_reference_file_enriches_correctly_into_condition_node():
    # The actual reported regression, reproduced end-to-end exactly as a
    # real rule hits it: LOOKUP -> CALCULATE -> CONDITION, with the
    # reference file's own header carrying ordinary incidental whitespace
    # (as parse_csv_text() would actually hand upload_version() — not
    # hand-built clean dicts). Before the fix, Threshold enriched to None
    # even though the join matched, so Deviation > Threshold always
    # evaluated false and the rule never matched.
    rows = reference_store.parse_csv_text("Currency, Threshold\nUSD,2.0\nEUR,3.0\n")
    ref = reference_store.upload_version("ccy_ref_dirty", rows, "tester")
    wf = _demo_workflow(ref.id)
    records = [{"trade_id": 1, "currency": "USD", "Deviation": 6.0}]
    results, _, summary = workflow_engine.run_workflow(wf, records, reference_store.reference_loader,
                                                         record_id_field="trade_id")
    assert summary.matched == 1
    assert results[0].final_record["Threshold"] == "2.0"
    assert results[0].outcome.get("Alert") is True


def test_workflow_engine_end_to_end(tmp_path):
    ref = reference_store.upload_version(
        "ccy_ref", [{"Currency": "USD", "Threshold": 2.0}, {"Currency": "EUR", "Threshold": 3.0}], "tester")
    rows = [
        {"trade_id": 1, "currency": "USD", "Deviation": 6.0},   # breaches 2.0 -> match
        {"trade_id": 2, "currency": "USD", "Deviation": 1.0},   # under threshold -> no match
        {"trade_id": 3, "currency": "JPY", "Deviation": 6.0},   # no ref row -> default 5.0, 6>5 -> match
    ]
    wf = _demo_workflow(ref.id)
    results, diagnostics, summary = workflow_engine.run_workflow(wf, rows, reference_store.reference_loader,
                                                                   record_id_field="trade_id")
    assert summary.total_records == 3
    assert summary.matched == 2
    matched_ids = {r.record_id for r in results if r.matched}
    assert matched_ids == {1, 3}
    assert diagnostics[0].successful_lookups == 2
    assert diagnostics[0].lookup_failures == 1


# --------------------------------------------------------------------------
# day_partitioned_source — generalized RiverIndex (LookupConfig.
# reference_source="day_partitioned"): a reference file resolved per
# record from its own COB date, rather than one static reference file
# --------------------------------------------------------------------------

def test_resolve_path_substitutes_strftime_formatted_day(tmp_path):
    template = str(tmp_path / "%Y%m%d" / "All trades.csv")
    path = day_partitioned_source.resolve_path(template, "2026-09-24")
    assert path == str(tmp_path / "20260924" / "All trades.csv")


def test_resolve_path_handles_strftime_codes_anywhere_including_the_filename(tmp_path):
    template = str(tmp_path / "%Y" / "%B" / "trades_%Y%m%d.csv")
    path = day_partitioned_source.resolve_path(template, "2026-09-24")
    assert path == str(tmp_path / "2026" / "September" / "trades_20260924.csv")


def test_resolve_path_returns_none_for_unparseable_day():
    assert day_partitioned_source.resolve_path("/x/%Y%m%d/f.csv", "not-a-date") is None


def test_load_day_rows_scans_past_preamble_to_find_header(tmp_path):
    day_dir = tmp_path / "20260924"
    day_dir.mkdir()
    (day_dir / "All trades.csv").write_text(
        "River extract — generated 2026-09-24\n"
        "UTI,Notional\n"
        "ABC,1000000\n"
        "XYZ,2000000\n"
    )
    template = str(tmp_path / "%Y%m%d" / "All trades.csv")
    rows = day_partitioned_source.load_day_rows(template, "2026-09-24", ["UTI"])
    assert rows == [{"UTI": "ABC", "Notional": "1000000"}, {"UTI": "XYZ", "Notional": "2000000"}]


def test_load_day_rows_strips_whitespace_from_header_names(tmp_path):
    # Regression for the actual reported bug: a space after the comma in
    # the header ("UTI, Notional") is a completely ordinary export shape,
    # but used to produce a row keyed ' Notional' (leading space) that
    # silently never matched a hand-configured source_column of
    # "Notional" — the join matched fine, but that one enrichment field
    # always came back blank even though the column had real data.
    day_dir = tmp_path / "20260924"
    day_dir.mkdir()
    (day_dir / "All trades.csv").write_text("UTI, Notional\nABC,1000000\n")
    template = str(tmp_path / "%Y%m%d" / "All trades.csv")
    rows = day_partitioned_source.load_day_rows(template, "2026-09-24", ["UTI"])
    assert rows == [{"UTI": "ABC", "Notional": "1000000"}]


def test_whitespace_dirty_header_enriches_correctly_end_to_end(tmp_path):
    day_dir = tmp_path / "20260924"
    day_dir.mkdir()
    (day_dir / "All trades.csv").write_text("UTI, Notional\nABC,1000000\n")
    template = str(tmp_path / "%Y%m%d" / "All trades.csv")
    cfg = LookupConfig(
        lookup_type=LookupType.EXACT, reference_source="day_partitioned",
        day_partition_path_template=template, day_partition_field="d",
        join_keys=[{"source": "UTI", "reference": "UTI"}],
        fields=[LookupFieldMap(source_column="Notional", output_field="RiverNotional")],
    )
    idx = day_partitioned_source.get_day_index(template, "2026-09-24", cfg)
    outcome = lookup_engine.apply_lookup({"UTI": "ABC"}, idx)
    assert outcome.status == "matched"
    assert outcome.fields_added == {"RiverNotional": "1000000"}  # not None


def test_peek_columns_returns_the_real_header(tmp_path):
    day_dir = tmp_path / "20260924"
    day_dir.mkdir()
    (day_dir / "All trades.csv").write_text(
        "River extract — generated 2026-09-24\nUTI,Notional\nABC,1000000\n"
    )
    template = str(tmp_path / "%Y%m%d" / "All trades.csv")
    columns, error = day_partitioned_source.peek_columns(template, "2026-09-24")
    assert columns == ["UTI", "Notional"]
    assert error is None


def test_peek_columns_strips_whitespace_too(tmp_path):
    day_dir = tmp_path / "20260924"
    day_dir.mkdir()
    (day_dir / "All trades.csv").write_text("UTI, Notional\nABC,1000000\n")
    template = str(tmp_path / "%Y%m%d" / "All trades.csv")
    columns, error = day_partitioned_source.peek_columns(template, "2026-09-24")
    assert columns == ["UTI", "Notional"]
    assert error is None


def test_peek_columns_reports_missing_file(tmp_path):
    template = str(tmp_path / "%Y%m%d" / "All trades.csv")
    columns, error = day_partitioned_source.peek_columns(template, "2026-09-24")
    assert columns == []
    assert error is not None


def test_peek_columns_reports_unparseable_day(tmp_path):
    template = str(tmp_path / "%Y%m%d" / "All trades.csv")
    columns, error = day_partitioned_source.peek_columns(template, "not-a-date")
    assert columns == []
    assert error is not None


def test_load_day_rows_returns_empty_for_missing_file(tmp_path):
    template = str(tmp_path / "%Y%m%d" / "All trades.csv")
    assert day_partitioned_source.load_day_rows(template, "2026-09-24", ["UTI"]) == []


def test_load_day_rows_returns_empty_for_unparseable_day(tmp_path):
    template = str(tmp_path / "%Y%m%d" / "All trades.csv")
    assert day_partitioned_source.load_day_rows(template, "not-a-date", ["UTI"]) == []


def test_load_day_rows_caches_by_mtime_not_re_reading_unless_changed(tmp_path):
    day_dir = tmp_path / "20260924"
    day_dir.mkdir()
    csv_path = day_dir / "All trades.csv"
    csv_path.write_text("UTI,Notional\nABC,1000000\n")
    template = str(tmp_path / "%Y%m%d" / "All trades.csv")

    real_load = day_partitioned_source._load_csv  # noqa: SLF001
    calls = {"n": 0}

    def counting_load(path, key_columns):
        calls["n"] += 1
        return real_load(path, key_columns)

    day_partitioned_source._load_csv = counting_load  # noqa: SLF001
    try:
        for _ in range(5):
            day_partitioned_source.load_day_rows(template, "2026-09-24", ["UTI"])
        assert calls["n"] == 1  # unchanged file -> one real read, rest served from cache

        csv_path.write_text("UTI,Notional\nABC,1000000\nXYZ,2000000\n")
        rows = day_partitioned_source.load_day_rows(template, "2026-09-24", ["UTI"])
        assert calls["n"] == 2  # mtime changed -> re-read
        assert len(rows) == 2
    finally:
        day_partitioned_source._load_csv = real_load  # noqa: SLF001


def test_workflow_lookup_day_partitioned_resolves_each_record_against_its_own_day(tmp_path):
    for day_folder, uti, notional in [("20260924", "ABC", "1000000"), ("20260925", "XYZ", "2000000")]:
        d = tmp_path / day_folder
        d.mkdir()
        (d / "All trades.csv").write_text(f"UTI,Notional\n{uti},{notional}\n")

    lookup = LookupConfig(
        lookup_type=LookupType.EXACT, reference_source="day_partitioned",
        day_partition_path_template=str(tmp_path / "%Y%m%d" / "All trades.csv"),
        day_partition_field="OMRCTRADECLOSEOFBUSINESSDATE",
        join_keys=[{"source": "UTI", "reference": "UTI"}],
        fields=[LookupFieldMap(source_column="Notional", output_field="RiverNotional")],
    )
    wf = Workflow(
        nodes=[WorkflowNode(id="in", type=NodeType.INPUT), WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=lookup)],
        edges=[WorkflowEdge(source="in", target="lk")],
    )
    rows = [
        {"trade_id": 1, "UTI": "ABC", "OMRCTRADECLOSEOFBUSINESSDATE": "2026-09-24"},
        {"trade_id": 2, "UTI": "XYZ", "OMRCTRADECLOSEOFBUSINESSDATE": "2026-09-25"},
        {"trade_id": 3, "UTI": "ABC", "OMRCTRADECLOSEOFBUSINESSDATE": "2026-09-25"},  # right UTI, wrong day -> miss
    ]

    real_load = day_partitioned_source.load_day_rows
    calls = {"n": 0}

    def counting_load(*a, **kw):
        calls["n"] += 1
        return real_load(*a, **kw)

    day_partitioned_source.load_day_rows = counting_load
    try:
        results, _, summary = workflow_engine.run_workflow(wf, rows, reference_store.reference_loader,
                                                             record_id_field="trade_id")
    finally:
        day_partitioned_source.load_day_rows = real_load

    by_id = {r.record_id: r for r in results}
    assert by_id[1].final_record["RiverNotional"] == "1000000"
    assert by_id[2].final_record["RiverNotional"] == "2000000"
    assert by_id[3].final_record.get("RiverNotional") is None  # ABC isn't in the 09-25 file
    assert summary.lookup_failures == 1  # only record 3's lookup actually missed
    # exactly one load per distinct day during priming (2 days in this batch)
    assert calls["n"] == 2


def test_get_day_index_reuses_built_index_until_the_file_changes(tmp_path):
    day_dir = tmp_path / "20260924"
    day_dir.mkdir()
    csv_path = day_dir / "All trades.csv"
    csv_path.write_text("UTI,Notional\nABC,1000000\n")
    template = str(tmp_path / "%Y%m%d" / "All trades.csv")
    cfg = LookupConfig(
        lookup_type=LookupType.EXACT, reference_source="day_partitioned",
        day_partition_path_template=template, day_partition_field="d",
        join_keys=[{"source": "UTI", "reference": "UTI"}],
        fields=[LookupFieldMap(source_column="Notional", output_field="RiverNotional")],
    )

    real_build = lookup_engine.build_index
    calls = {"n": 0}

    def counting_build(rows, config):
        calls["n"] += 1
        return real_build(rows, config)

    lookup_engine.build_index = counting_build
    try:
        idx1 = day_partitioned_source.get_day_index(template, "2026-09-24", cfg)
        idx2 = day_partitioned_source.get_day_index(template, "2026-09-24", cfg)
        assert idx1 is idx2  # same object, not just equal — never rebuilt
        assert calls["n"] == 1

        csv_path.write_text("UTI,Notional\nABC,1000000\nXYZ,2000000\n")
        idx3 = day_partitioned_source.get_day_index(template, "2026-09-24", cfg)
        assert idx3 is not idx1
        assert calls["n"] == 2
    finally:
        lookup_engine.build_index = real_build


def test_get_day_index_never_shares_cache_across_different_field_mappings(tmp_path):
    # Day-partitioned equivalent of the reference_store collision
    # regression below — get_day_index() is keyed by the same
    # lookup_engine.cache_signature(), so two LOOKUP nodes resolving to
    # the same day's file with the same join key but different field
    # mappings had the exact same bug.
    day_dir = tmp_path / "20260924"
    day_dir.mkdir()
    (day_dir / "All trades.csv").write_text("UTI,Notional,Limit\nABC,1000000,50\n")
    template = str(tmp_path / "%Y%m%d" / "All trades.csv")
    cfg_a = LookupConfig(
        lookup_type=LookupType.EXACT, reference_source="day_partitioned",
        day_partition_path_template=template, day_partition_field="d",
        join_keys=[{"source": "UTI", "reference": "UTI"}],
        fields=[LookupFieldMap(source_column="Notional", output_field="RuleA_Notional")],
    )
    cfg_b = LookupConfig(
        lookup_type=LookupType.EXACT, reference_source="day_partitioned",
        day_partition_path_template=template, day_partition_field="d",
        join_keys=[{"source": "UTI", "reference": "UTI"}],
        fields=[LookupFieldMap(source_column="Limit", output_field="RuleB_Limit")],
    )
    idx_a = day_partitioned_source.get_day_index(template, "2026-09-24", cfg_a)
    idx_b = day_partitioned_source.get_day_index(template, "2026-09-24", cfg_b)
    assert idx_a is not idx_b

    outcome_a = lookup_engine.apply_lookup({"UTI": "ABC"}, idx_a)
    outcome_b = lookup_engine.apply_lookup({"UTI": "ABC"}, idx_b)
    assert outcome_a.fields_added == {"RuleA_Notional": "1000000"}
    assert outcome_b.fields_added == {"RuleB_Limit": "50"}


def test_get_day_index_composite_reference_key_end_to_end(tmp_path):
    # The day's file splits what the dataset treats as one "Curve" value
    # across two of its own columns — reference_columns() flattening both
    # into the CSV header-scan's key_columns is what makes this resolve
    # at all (the old `[jk["reference"] for jk in ...]` would have tried
    # to .upper() a list and crashed _find_header_line()).
    day_dir = tmp_path / "20260924"
    day_dir.mkdir()
    (day_dir / "TP Curve.csv").write_text("CcyCode,CurveType,Rate\nUSD,OIS,1.55\nEUR,OIS,2.25\n")
    template = str(tmp_path / "%Y%m%d" / "TP Curve.csv")
    cfg = LookupConfig(
        lookup_type=LookupType.EXACT, reference_source="day_partitioned",
        day_partition_path_template=template, day_partition_field="d",
        join_keys=[{"source": "curve", "reference": ["CcyCode", "CurveType"]}],
        fields=[LookupFieldMap(source_column="Rate", output_field="Rate")],
    )
    idx = day_partitioned_source.get_day_index(template, "2026-09-24", cfg)
    outcome = lookup_engine.apply_lookup({"curve": "USDOIS"}, idx)
    assert outcome.status == "matched"
    assert outcome.fields_added == {"Rate": "1.55"}


# --------------------------------------------------------------------------
# day_partitioned_source — xlsx support (a day's file can be a password-
# protected .xlsx with two unrelated tables on one sheet, exactly like a
# static reference file — reuses reference_store.parse_xlsx_rows())
# --------------------------------------------------------------------------

def test_load_day_rows_xlsx_reads_both_column_ranges_as_independent_sources(tmp_path, monkeypatch):
    plain = _make_xlsx_bytes(
        "TP Market Data",
        [("Site", "COF"), ("LDN", 1.5), ("NYC", 2.5)],
        second_table=[("Site", "VOF"), ("LDN", 9.1), ("NYC", 9.2)],
        second_table_gap=1,
    )
    day_dir = tmp_path / "20261124"
    day_dir.mkdir()
    xlsx_path = day_dir / "TP Market Data.xlsx"
    xlsx_path.write_bytes(_encrypt_xlsx_bytes(plain, "tp-secret"))
    template = str(tmp_path / "%Y%m%d" / "TP Market Data.xlsx")
    monkeypatch.setattr(day_partitioned_source, "get_genie_auth_client",
                         lambda user_psid: type("C", (), {"get_pass_value": lambda self, pk: "tp-secret"})())

    left = day_partitioned_source.load_day_rows(
        template, "2026-11-24", ["Site"],
        sheet_name="TP Market Data", column_range="A:B", password_env_var="TP_XLSX_PW",
    )
    right = day_partitioned_source.load_day_rows(
        template, "2026-11-24", ["Site"],
        sheet_name="TP Market Data", column_range="D:E", password_env_var="TP_XLSX_PW",
    )
    assert left == [{"Site": "LDN", "COF": 1.5}, {"Site": "NYC", "COF": 2.5}]
    assert right == [{"Site": "LDN", "VOF": 9.1}, {"Site": "NYC", "VOF": 9.2}]


def test_load_day_rows_infers_xlsx_format_from_extension(tmp_path, monkeypatch):
    plain = _make_xlsx_bytes("Sheet1", [("Site", "Rate"), ("LDN", 1.0)])
    day_dir = tmp_path / "20261124"
    day_dir.mkdir()
    xlsx_path = day_dir / "rates.xlsx"
    xlsx_path.write_bytes(plain)  # no password this time
    template = str(tmp_path / "%Y%m%d" / "rates.xlsx")

    rows = day_partitioned_source.load_day_rows(template, "2026-11-24", ["Site"])  # no source_format given
    assert rows == [{"Site": "LDN", "Rate": 1.0}]


def test_get_day_index_reads_xlsx_via_config_fields(tmp_path, monkeypatch):
    # day_partition_password_env_var now names a Genie Auth passkey,
    # resolved via get_genie_auth_client(user_psid).get_pass_value(...) —
    # NOT a plain OS env var (confirmed by monkeypatching the real env var
    # below to something else; if the old os.getenv() path were still
    # live, this test would read the wrong password and fail to decrypt).
    plain = _make_xlsx_bytes("TP Market Data", [("Site", "COF"), ("LDN", 1.5)])
    day_dir = tmp_path / "20261124"
    day_dir.mkdir()
    xlsx_path = day_dir / "TP Market Data.xlsx"
    xlsx_path.write_bytes(_encrypt_xlsx_bytes(plain, "tp-secret"))
    template = str(tmp_path / "%Y%m%d" / "TP Market Data.xlsx")
    monkeypatch.setenv("TP_XLSX_PW2", "not-the-real-password")

    calls = []

    class _FakeGenieClient:
        def get_pass_value(self, passkey):
            calls.append(passkey)
            return "tp-secret"

    monkeypatch.setattr(day_partitioned_source, "get_genie_auth_client", lambda user_psid: _FakeGenieClient())

    cfg = LookupConfig(
        lookup_type=LookupType.EXACT, reference_source="day_partitioned",
        day_partition_path_template=template, day_partition_field="d",
        day_partition_sheet_name="TP Market Data", day_partition_column_range="A:B",
        day_partition_password_env_var="TP_XLSX_PW2",
        join_keys=[{"source": "site", "reference": "Site"}],
        fields=[LookupFieldMap(source_column="COF", output_field="CofRate")],
    )
    idx = day_partitioned_source.get_day_index(template, "2026-11-24", cfg, user_psid="alice")
    outcome = lookup_engine.apply_lookup({"site": "LDN"}, idx)
    assert outcome.status == "matched"
    assert outcome.fields_added == {"CofRate": 1.5}
    assert calls == ["TP_XLSX_PW2"]  # the field's value was treated as a passkey NAME, not read as an env var


def test_peek_columns_xlsx_returns_real_header(tmp_path, monkeypatch):
    plain = _make_xlsx_bytes("TP Market Data", [("Site", "COF"), ("LDN", 1.5)])
    day_dir = tmp_path / "20261124"
    day_dir.mkdir()
    xlsx_path = day_dir / "TP Market Data.xlsx"
    xlsx_path.write_bytes(_encrypt_xlsx_bytes(plain, "tp-secret"))
    template = str(tmp_path / "%Y%m%d" / "TP Market Data.xlsx")

    columns, error = day_partitioned_source.peek_columns(
        template, "2026-11-24", sheet_name="TP Market Data", column_range="A:B", password="tp-secret",
    )
    assert columns == ["Site", "COF"]
    assert error is None


def test_peek_columns_xlsx_wrong_password_reports_error_not_exception(tmp_path):
    plain = _make_xlsx_bytes("Sheet1", [("Site", "COF"), ("LDN", 1.5)])
    day_dir = tmp_path / "20261124"
    day_dir.mkdir()
    xlsx_path = day_dir / "rates.xlsx"
    xlsx_path.write_bytes(_encrypt_xlsx_bytes(plain, "right-pw"))
    template = str(tmp_path / "%Y%m%d" / "rates.xlsx")

    columns, error = day_partitioned_source.peek_columns(
        template, "2026-11-24", sheet_name="Sheet1", password="wrong-pw",
    )
    assert columns == []
    assert error is not None


def test_get_lookup_index_reuses_built_index_within_ttl():
    ref = reference_store.upload_version("idx_ttl_test", [{"Currency": "USD", "Threshold": 2.0}], "tester")
    cfg = LookupConfig(
        lookup_type=LookupType.EXACT,
        join_keys=[{"source": "currency", "reference": "Currency"}],
        fields=[LookupFieldMap(source_column="Threshold", output_field="Threshold")],
    )
    idx0 = reference_store.get_lookup_index(ref.id, None, cfg)  # warm the cache (real S3 traffic)

    with _S3CallCounter() as counter:
        idx1 = reference_store.get_lookup_index(ref.id, None, cfg)
        idx2 = reference_store.get_lookup_index(ref.id, None, cfg)
    assert idx1 is idx0 is idx2
    assert counter.n == 0  # fully served from cache, no S3 calls at all


def test_get_lookup_index_picks_up_a_new_version_once_stale(monkeypatch):
    ref = reference_store.upload_version("idx_ttl_test2", [{"Currency": "USD", "Threshold": 2.0}], "tester")
    cfg = LookupConfig(
        lookup_type=LookupType.EXACT,
        join_keys=[{"source": "currency", "reference": "Currency"}],
        fields=[LookupFieldMap(source_column="Threshold", output_field="Threshold")],
    )
    idx1 = reference_store.get_lookup_index(ref.id, None, cfg)
    assert idx1.reference_rows[0]["Threshold"] == 2.0

    reference_store.upload_version("idx_ttl_test2", [{"Currency": "USD", "Threshold": 9.0}], "tester", file_id=ref.id)
    monkeypatch.setattr(reference_store, "_INDEX_CACHE_TTL_SECONDS", 0.0)
    idx2 = reference_store.get_lookup_index(ref.id, None, cfg)
    assert idx2 is not idx1
    assert idx2.reference_rows[0]["Threshold"] == 9.0


def test_get_lookup_index_never_shares_cache_across_different_field_mappings():
    # Regression for a real production incident: two LOOKUP nodes (e.g.
    # two different rules) pointing at the same reference file/version
    # with the same join key but DIFFERENT field mappings used to collide
    # on the same cache entry — lookup_engine.cache_signature() only
    # hashed lookup_type + join_keys, not the rest of the config, so
    # whichever node built the cached LookupIndex first had its `fields`
    # (and missing_strategy/priority_strategy/etc., all read straight off
    # the CACHED LookupIndex.config by apply_lookup()) silently served to
    # every other node sharing that key. Symptom matched exactly what was
    # reported: the lookup "matched", the reference data was genuinely
    # present, but the enriched field a downstream CONDITION node read
    # was missing/wrong for some rules and not others, depending on cache
    # warm-up order.
    ref = reference_store.upload_version(
        "shared_ref_diff_fields", [{"Currency": "USD", "Threshold": 2.0, "Limit": 99.0}], "tester")
    cfg_a = LookupConfig(
        lookup_type=LookupType.EXACT,
        join_keys=[{"source": "currency", "reference": "Currency"}],
        fields=[LookupFieldMap(source_column="Threshold", output_field="RuleA_Threshold")],
    )
    cfg_b = LookupConfig(
        lookup_type=LookupType.EXACT,
        join_keys=[{"source": "currency", "reference": "Currency"}],
        fields=[LookupFieldMap(source_column="Limit", output_field="RuleB_Limit")],
    )
    idx_a = reference_store.get_lookup_index(ref.id, None, cfg_a)
    idx_b = reference_store.get_lookup_index(ref.id, None, cfg_b)
    assert idx_a is not idx_b

    outcome_a = lookup_engine.apply_lookup({"currency": "USD"}, idx_a)
    outcome_b = lookup_engine.apply_lookup({"currency": "USD"}, idx_b)
    assert outcome_a.fields_added == {"RuleA_Threshold": 2.0}
    assert outcome_b.fields_added == {"RuleB_Limit": 99.0}

    # Identical configs still share one cached object — the fix must not
    # cost the whole point of this cache (avoiding a rebuild per call).
    idx_a_again = reference_store.get_lookup_index(ref.id, None, cfg_a)
    assert idx_a_again is idx_a


def test_evaluate_record_reuses_day_partitioned_index_across_many_calls(tmp_path):
    # The actual regression this change fixes: evaluate_record() (the live
    # per-trade entry point) used to rebuild the whole LookupIndex on every
    # single call — this asserts it's built once and reused, the same
    # shape the legacy RiverIndex-based validators already had.
    day_dir = tmp_path / "20260924"
    day_dir.mkdir()
    (day_dir / "All trades.csv").write_text("UTI,Notional\nABC,1000000\n")
    template = str(tmp_path / "%Y%m%d" / "All trades.csv")

    lookup = LookupConfig(
        lookup_type=LookupType.EXACT, reference_source="day_partitioned",
        day_partition_path_template=template, day_partition_field="OMRCTRADECLOSEOFBUSINESSDATE",
        join_keys=[{"source": "UTI", "reference": "UTI"}],
        fields=[LookupFieldMap(source_column="Notional", output_field="RiverNotional")],
    )
    rule = _rule(rule_id="PERFCHECK1", name="PERFCHECK1", workflow=Workflow(
        nodes=[WorkflowNode(id="in", type=NodeType.INPUT), WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=lookup)],
        edges=[WorkflowEdge(source="in", target="lk")],
    ))
    rule_store.upsert_rule(rule, "tester")
    rule.status = RuleStatus.PUBLISHED
    rule_store.upsert_rule(rule, "tester")

    real_build = lookup_engine.build_index
    calls = {"n": 0}

    def counting_build(rows, config):
        calls["n"] += 1
        return real_build(rows, config)

    lookup_engine.build_index = counting_build
    try:
        for i in range(20):
            result = product_engine.evaluate_record(
                TEST_PRODUCT, {"trade_id": i, "UTI": "ABC", "OMRCTRADECLOSEOFBUSINESSDATE": "2026-09-24"}, "tester",
            )
            assert result.matched is True
    finally:
        lookup_engine.build_index = real_build

    assert calls["n"] == 1  # built once (first trade), reused for every subsequent trade


def test_upsert_rule_encrypts_a_typed_day_partition_password_and_clears_the_plaintext(monkeypatch):
    from cryptography.fernet import Fernet
    monkeypatch.setenv("REFERENCE_SECRETS_KEY", Fernet.generate_key().decode())

    lookup = LookupConfig(
        lookup_type=LookupType.EXACT, reference_source="day_partitioned",
        day_partition_path_template="/mnt/x/%Y%m%d/TP Market Data.xlsx", day_partition_field="d",
        day_partition_sheet_name="TP Market Data", day_partition_column_range="A:I",
        day_partition_password="typed-in-plaintext",
        join_keys=[{"source": "UTI", "reference": "UTI"}],
        fields=[LookupFieldMap(source_column="Rate", output_field="Rate")],
    )
    rule = _rule(rule_id="DPXLSXPW1", name="DPXLSXPW1", workflow=Workflow(
        nodes=[WorkflowNode(id="in", type=NodeType.INPUT), WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=lookup)],
        edges=[WorkflowEdge(source="in", target="lk")],
    ))
    rule_store.upsert_rule(rule, "tester")

    saved_lookup = rule.workflow.nodes[1].lookup
    assert saved_lookup.day_partition_password is None  # plaintext never persisted
    assert saved_lookup.day_partition_encrypted_password is not None
    assert saved_lookup.day_partition_encrypted_password != "typed-in-plaintext"
    assert secret_crypto.decrypt_secret(saved_lookup.day_partition_encrypted_password) == "typed-in-plaintext"

    # Saving again with no new password untouched keeps the same ciphertext
    # (the UI never re-sends the plaintext once it's been encrypted).
    rule_store.upsert_rule(rule, "tester")
    assert rule.workflow.nodes[1].lookup.day_partition_encrypted_password == saved_lookup.day_partition_encrypted_password


def test_upsert_rule_switching_to_genie_passkey_clears_the_old_stored_encrypted_password(monkeypatch):
    # Regression: an admin who previously typed/stored a day-partition
    # password, then switches this LOOKUP to a Genie passkey name instead,
    # must not have the OLD encrypted password silently keep winning —
    # _day_partition_excel_password()'s precedence (password > encrypted >
    # Genie passkey) would otherwise never reach the Genie tier at all.
    from cryptography.fernet import Fernet
    monkeypatch.setenv("REFERENCE_SECRETS_KEY", Fernet.generate_key().decode())

    lookup = LookupConfig(
        lookup_type=LookupType.EXACT, reference_source="day_partitioned",
        day_partition_path_template="/mnt/x/%Y%m%d/TP Market Data.xlsx", day_partition_field="d",
        day_partition_password="typed-in-plaintext",
        join_keys=[{"source": "UTI", "reference": "UTI"}],
        fields=[LookupFieldMap(source_column="Rate", output_field="Rate")],
    )
    rule = _rule(rule_id="DPXLSXPW3", name="DPXLSXPW3", workflow=Workflow(
        nodes=[WorkflowNode(id="in", type=NodeType.INPUT), WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=lookup)],
        edges=[WorkflowEdge(source="in", target="lk")],
    ))
    rule_store.upsert_rule(rule, "tester")
    assert rule.workflow.nodes[1].lookup.day_partition_encrypted_password is not None

    # Admin clears the typed password and fills in a Genie passkey name instead.
    rule.workflow.nodes[1].lookup.day_partition_password_env_var = "SOME_GENIE_PASSKEY"
    rule_store.upsert_rule(rule, "tester")

    saved = rule.workflow.nodes[1].lookup
    assert saved.day_partition_encrypted_password is None  # old ciphertext cleared
    assert saved.day_partition_password_env_var == "SOME_GENIE_PASSKEY"


def test_upsert_rule_rejects_day_partition_password_and_env_var_together():
    lookup = LookupConfig(
        lookup_type=LookupType.EXACT, reference_source="day_partitioned",
        day_partition_path_template="/mnt/x/%Y%m%d/TP Market Data.xlsx", day_partition_field="d",
        day_partition_password_env_var="TP_XLSX_PW",
        day_partition_password="also-typed",
        join_keys=[{"source": "UTI", "reference": "UTI"}],
        fields=[LookupFieldMap(source_column="Rate", output_field="Rate")],
    )
    rule = _rule(rule_id="DPXLSXPW2", name="DPXLSXPW2", workflow=Workflow(
        nodes=[WorkflowNode(id="in", type=NodeType.INPUT), WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=lookup)],
        edges=[WorkflowEdge(source="in", target="lk")],
    ))
    with pytest.raises(ValueError):
        rule_store.upsert_rule(rule, "tester")


def test_dry_run_explainability_keeps_matches_past_the_sample_cap():
    # Regression: matched/not-matched record traces used to be kept only for
    # the first `explain_sample_cap` rows BY RAW DATASET POSITION. On a
    # dataset where every match happens to fall past that position (common
    # once a filter/lookup thins a large dataset down to a handful of real
    # matches), the explainability list would show zero matched records even
    # though the summary correctly counted them — exactly the "3 matched but
    # only 1 shown" symptom reported against a 1,479-row dry run. Matched and
    # not-matched traces must now be capped independently so a match is never
    # crowded out by not-matched rows that merely appear earlier.
    ref = reference_store.upload_version(
        "ccy_ref2", [{"Currency": "USD", "Threshold": 2.0}], "tester")
    rows = (
        [{"trade_id": i, "currency": "USD", "Deviation": 1.0} for i in range(6)]  # 6 non-matches first
        + [{"trade_id": 100 + i, "currency": "USD", "Deviation": 6.0} for i in range(2)]  # 2 matches, past the cap
    )
    wf = _demo_workflow(ref.id)
    results, _, summary = workflow_engine.run_workflow(
        wf, rows, reference_store.reference_loader, record_id_field="trade_id", explain_sample_cap=3,
    )
    assert summary.total_records == 8
    assert summary.matched == 2
    assert summary.matched_shown == 2  # neither dropped, despite both landing past index 3
    matched_ids = {r.record_id for r in results if r.matched}
    assert matched_ids == {100, 101}
    assert summary.not_matched == 6
    assert summary.not_matched_shown == 3  # not-matched bucket capped independently


def test_dry_run_full_mode_caps_detailed_records_but_not_summary_counts(monkeypatch):
    # A "full"/entire-dataset dry run must not keep a complete per-node trail
    # for every production-scale record (the actual cost on a large dataset
    # — file I/O is already cached per day/version) — only the UI-facing
    # detail list is bounded; summary counts and match rate must still
    # reflect every record.
    monkeypatch.setattr(dry_run_service, "_FULL_MODE_EXPLAIN_CAP", 3)
    ref = reference_store.upload_version("ccy_ref_cap", [{"Currency": "USD", "Threshold": 2.0}], "tester")
    rows = [{"trade_id": i, "currency": "USD", "Deviation": 6.0} for i in range(20)]  # all 20 match
    ds = dataset_store.put("UPLOAD", {"product_type": "CapTest"}, rows)
    rule = _rule(rule_id="DRYRUNCAP1", name="DRYRUNCAP1", workflow=_demo_workflow(ref.id))
    rule_store.upsert_rule(rule, "tester")

    result = dry_run_service.run_dry_run(rule, ds.id, "tester", "full", record_id_field="trade_id")
    assert result.summary.total_records == 20
    assert result.summary.matched == 20  # every record counted, not just the kept sample
    assert result.summary.matched_shown == 3  # but only the cap's worth of detail is kept
    assert len(result.records) == 3


def test_dry_run_sample_mode_is_not_capped_by_the_full_mode_default(monkeypatch):
    # An explicit sample_1000 pull already bounds the INPUT before
    # run_workflow ever runs — the admin asked to see that many records in
    # detail, so the full-mode cap must not additionally truncate it.
    monkeypatch.setattr(dry_run_service, "_FULL_MODE_EXPLAIN_CAP", 3)
    ref = reference_store.upload_version("ccy_ref_cap2", [{"Currency": "USD", "Threshold": 2.0}], "tester")
    rows = [{"trade_id": i, "currency": "USD", "Deviation": 6.0} for i in range(10)]
    ds = dataset_store.put("UPLOAD", {"product_type": "CapTest2"}, rows)
    rule = _rule(rule_id="DRYRUNCAP2", name="DRYRUNCAP2", workflow=_demo_workflow(ref.id))
    rule_store.upsert_rule(rule, "tester")

    result = dry_run_service.run_dry_run(rule, ds.id, "tester", "sample_1000", record_id_field="trade_id")
    assert result.summary.matched == 10
    assert result.summary.matched_shown == 10  # not capped at 3 like "full" mode would be
    assert len(result.records) == 10


def test_dry_run_results_store_evicts_oldest_past_the_cap(monkeypatch):
    monkeypatch.setattr(dry_run_service, "_MAX_STORED_DRY_RUNS", 2)
    ref = reference_store.upload_version("ccy_ref_evict", [{"Currency": "USD", "Threshold": 2.0}], "tester")
    rule = _rule(rule_id="DRYRUNEVICT1", name="DRYRUNEVICT1", workflow=_demo_workflow(ref.id))
    rule_store.upsert_rule(rule, "tester")
    ds = dataset_store.put("UPLOAD", {"product_type": "EvictTest"}, [{"trade_id": 1, "currency": "USD"}])

    ids = []
    for i in range(4):
        result = dry_run_service.run_dry_run(rule, ds.id, "tester", "full", record_id_field="trade_id")
        ids.append(result.id)
        import time as _time
        _time.sleep(0.001)  # ensure strictly increasing created_at for a deterministic oldest-first eviction

    assert len(dry_run_service._results) == 2  # noqa: SLF001
    assert dry_run_service.get_dry_run(ids[0]) is None  # oldest two evicted
    assert dry_run_service.get_dry_run(ids[1]) is None
    assert dry_run_service.get_dry_run(ids[2]) is not None
    assert dry_run_service.get_dry_run(ids[3]) is not None


def test_workflow_topo_order_falls_back_on_cycle():
    nodes = [WorkflowNode(id="a", type=NodeType.INPUT), WorkflowNode(id="b", type=NodeType.INPUT)]
    edges = [WorkflowEdge(source="a", target="b"), WorkflowEdge(source="b", target="a")]
    wf = Workflow(nodes=nodes, edges=edges)
    order = workflow_engine.topo_order(wf)
    assert len(order) == 2  # doesn't drop nodes even on a cycle


def test_has_cycle_detects_a_cycle_that_topo_orders_fallback_would_otherwise_hide():
    """topo_order()'s own cycle fallback always returns a full-length list
    (by design, so execution never silently drops a node) — which means
    comparing its return length to len(workflow.nodes) can NEVER detect a
    cycle. has_cycle() is the real check validation needs instead."""
    nodes = [WorkflowNode(id="a", type=NodeType.INPUT), WorkflowNode(id="b", type=NodeType.INPUT)]
    cyclic = Workflow(nodes=nodes, edges=[WorkflowEdge(source="a", target="b"), WorkflowEdge(source="b", target="a")])
    acyclic = Workflow(nodes=nodes, edges=[WorkflowEdge(source="a", target="b")])
    assert workflow_engine.has_cycle(cyclic) is True
    assert workflow_engine.has_cycle(acyclic) is False


# --------------------------------------------------------------------------
# validation_service
# --------------------------------------------------------------------------

def test_validation_catches_missing_dataset_column():
    result = validation_service.validate_dataset([{"a": 1}], ["a", "b"])
    assert not result.ok
    assert any("b" in e for e in result.errors)


def test_validation_workflow_flags_unavailable_field():
    rule = _rule(rule_id="R1", name="R1", required_columns=["Currency"], workflow=Workflow(
        nodes=[WorkflowNode(id="in", type=NodeType.INPUT),
               WorkflowNode(id="cond", type=NodeType.CONDITION, condition=ConditionGroup(
                   operator="AND", children=[Condition(field="Nonexistent", operator=Operator.EQ,
                                                        value=ValueRef(type="static", value=1))]))],
        edges=[WorkflowEdge(source="in", target="cond")],
    ))
    result = validation_service.validate_workflow(rule, {})
    assert not result.ok
    assert any("Nonexistent" in e for e in result.errors)


def test_validate_lookup_config_composite_reference_key_reports_missing_column():
    ref = reference_store.upload_version("curve_ref_missing", [{"CcyCode": "USD", "Threshold": 2.0}], "tester")
    cfg = LookupConfig(
        lookup_type=LookupType.EXACT, reference_file_id=ref.id,
        join_keys=[{"source": "curve", "reference": ["CcyCode", "CurveType"]}],  # CurveType doesn't exist
        fields=[LookupFieldMap(source_column="Threshold", output_field="Threshold")],
    )
    result = validation_service.ValidationResult()
    validation_service.validate_lookup_config("Node", cfg, result)
    assert not result.ok
    assert any("CurveType" in e for e in result.errors)


def test_validate_lookup_config_composite_reference_key_passes_when_both_columns_exist():
    ref = reference_store.upload_version(
        "curve_ref_ok", [{"CcyCode": "USD", "CurveType": "OIS", "Threshold": 2.0}], "tester",
    )
    cfg = LookupConfig(
        lookup_type=LookupType.EXACT, reference_file_id=ref.id,
        join_keys=[{"source": "curve", "reference": ["CcyCode", "CurveType"]}],
        fields=[LookupFieldMap(source_column="Threshold", output_field="Threshold")],
    )
    result = validation_service.ValidationResult()
    validation_service.validate_lookup_config("Node", cfg, result)
    assert result.ok


def test_validation_between_requires_two_values():
    rule = _rule(rule_id="R2", name="R2", required_columns=["x"], workflow=Workflow(
        nodes=[WorkflowNode(id="in", type=NodeType.INPUT),
               WorkflowNode(id="cond", type=NodeType.CONDITION, condition=ConditionGroup(
                   operator="AND", children=[Condition(field="x", operator=Operator.BETWEEN)]))],
        edges=[WorkflowEdge(source="in", target="cond")],
    ))
    result = validation_service.validate_workflow(rule, {})
    assert not result.ok


# --------------------------------------------------------------------------
# reference_store — path-based sources (configure_source/sync_now), and
# reference_sync_scheduler's automatic refresh tick
# --------------------------------------------------------------------------

def test_configure_source_syncs_immediately_and_records_source_metadata(tmp_path):
    csv_path = tmp_path / "ccy.csv"
    csv_path.write_text("Currency,Threshold\nUSD,2.0\nEUR,3.0\n")

    f = reference_store.configure_source("ccy_path", str(csv_path), None, "tester")
    assert f.source_mode == "path"
    assert f.source_path == str(csv_path)
    assert f.last_sync_error is None
    assert f.last_synced_at is not None
    assert f.latest.version == 1
    assert f.latest.records == 2


def test_sync_now_creates_a_new_version_on_each_call(tmp_path):
    csv_path = tmp_path / "ccy.csv"
    csv_path.write_text("Currency,Threshold\nUSD,2.0\n")
    f = reference_store.configure_source("ccy_path2", str(csv_path), None, "tester")
    assert f.latest.version == 1

    csv_path.write_text("Currency,Threshold\nUSD,2.0\nEUR,3.0\n")
    f = reference_store.sync_now(f.id, "tester")
    assert f.latest.version == 2
    assert f.latest.records == 2


def test_configure_source_with_bad_path_raises_but_still_registers_the_file():
    with pytest.raises(ValueError):
        reference_store.configure_source("ccy_path3", "/nonexistent/path/x.csv", None, "tester")
    f = reference_store.find_by_name("ccy_path3")
    assert f is not None
    assert f.source_mode == "path"
    assert f.last_sync_error is not None
    assert f.versions == []


def test_sync_now_missing_path_records_error_without_crashing(tmp_path):
    csv_path = tmp_path / "ccy.csv"
    csv_path.write_text("Currency,Threshold\nUSD,2.0\n")
    f = reference_store.configure_source("ccy_path4", str(csv_path), None, "tester")
    assert f.last_sync_error is None

    csv_path.unlink()
    with pytest.raises(ValueError):
        reference_store.sync_now(f.id, "tester")
    f2 = reference_store.get_file(f.id)
    assert f2.last_sync_error is not None
    assert f2.latest.version == 1  # no new (broken) version created


def test_scheduler_tick_syncs_when_due_and_skips_when_not(tmp_path):
    import time

    csv_path = tmp_path / "ccy.csv"
    csv_path.write_text("Currency,Threshold\nUSD,2.0\n")
    f = reference_store.configure_source("ccy_auto", str(csv_path), 10, "tester")  # every 10 minutes
    assert f.latest.version == 1

    reference_sync_scheduler._tick()  # noqa: SLF001
    assert reference_store.get_file(f.id).latest.version == 1  # not due yet

    idx = reference_store._load_index()  # noqa: SLF001
    idx[f.id]["last_synced_at"] = time.time() - 700  # > 10 minutes ago
    reference_store._save_index(idx)  # noqa: SLF001
    csv_path.write_text("Currency,Threshold\nUSD,2.0\nEUR,3.0\n")

    reference_sync_scheduler._tick()  # noqa: SLF001
    assert reference_store.get_file(f.id).latest.version == 2


def test_scheduler_tick_ignores_upload_mode_and_disabled_auto_refresh():
    reference_store.upload_version("plain_upload", [{"a": "1"}], "tester")
    reference_sync_scheduler._tick()  # noqa: SLF001 — should be a no-op, not raise


# --------------------------------------------------------------------------
# reference_store — xlsx path-based sources (password-protected, optional
# column range) — fixtures built fully in-process via openpyxl + the
# msoffcrypto-tool encrypt path, no checked-in binary file needed.
# --------------------------------------------------------------------------

def _make_xlsx_bytes(sheet_name, rows, second_table=None, second_table_gap=1):
    """Builds a plain (unencrypted) .xlsx in memory. `rows` is a list of
    row-tuples including the header row. `second_table`, if given, is
    written starting `second_table_gap` blank columns after `rows`' own
    width — reproducing the real file's "two tables separated by a blank
    spacer column" layout."""
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_name
    for r in rows:
        ws.append(list(r))
    if second_table:
        width = len(rows[0])
        start_col = width + second_table_gap + 1  # 1-indexed
        for i, r in enumerate(second_table, start=1):
            for j, v in enumerate(r):
                ws.cell(row=i, column=start_col + j, value=v)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _encrypt_xlsx_bytes(plain_bytes, password):
    import msoffcrypto

    office_file = msoffcrypto.OfficeFile(io.BytesIO(plain_bytes))
    out = io.BytesIO()
    office_file.encrypt(password, out)
    return out.getvalue()


def test_sync_now_xlsx_correct_password_parses_configured_column_range(tmp_path, monkeypatch):
    plain = _make_xlsx_bytes("Sheet1", [
        ("Currency", "Threshold"),
        ("USD", 2.0),
        ("EUR", 3.0),
    ])
    xlsx_path = tmp_path / "ccy.xlsx"
    xlsx_path.write_bytes(_encrypt_xlsx_bytes(plain, "secret123"))
    monkeypatch.setenv("TEST_XLSX_PW", "secret123")

    f = reference_store.configure_source(
        "ccy_xlsx", str(xlsx_path), None, "tester",
        sheet_name="Sheet1", column_range="A:B", password_env_var="TEST_XLSX_PW",
    )
    assert f.last_sync_error is None
    assert f.latest.columns == ["Currency", "Threshold"]
    assert f.latest.records == 2
    rows = reference_store.get_rows(f.id)
    assert rows == [{"Currency": "USD", "Threshold": 2.0}, {"Currency": "EUR", "Threshold": 3.0}]


def test_sync_now_xlsx_wrong_password_records_clear_error_without_crashing(tmp_path, monkeypatch):
    plain = _make_xlsx_bytes("Sheet1", [("Currency", "Threshold"), ("USD", 2.0)])
    xlsx_path = tmp_path / "ccy.xlsx"
    xlsx_path.write_bytes(_encrypt_xlsx_bytes(plain, "right-password"))
    monkeypatch.setenv("TEST_XLSX_PW", "wrong-password")

    with pytest.raises(ValueError):
        reference_store.configure_source(
            "ccy_xlsx_wrongpw", str(xlsx_path), None, "tester",
            sheet_name="Sheet1", password_env_var="TEST_XLSX_PW",
        )
    f = reference_store.find_by_name("ccy_xlsx_wrongpw")
    assert f.last_sync_error is not None
    assert f.versions == []


def test_sync_now_xlsx_missing_password_env_var_names_it_in_the_error(tmp_path, monkeypatch):
    plain = _make_xlsx_bytes("Sheet1", [("Currency", "Threshold"), ("USD", 2.0)])
    xlsx_path = tmp_path / "ccy.xlsx"
    xlsx_path.write_bytes(_encrypt_xlsx_bytes(plain, "secret123"))
    monkeypatch.delenv("TEST_XLSX_PW_UNSET", raising=False)

    with pytest.raises(ValueError, match="TEST_XLSX_PW_UNSET"):
        reference_store.configure_source(
            "ccy_xlsx_nopw", str(xlsx_path), None, "tester",
            sheet_name="Sheet1", password_env_var="TEST_XLSX_PW_UNSET",
        )

    # The scheduler's own swallow-ValueError tick must not crash either.
    reference_sync_scheduler._tick()  # noqa: SLF001


def test_sync_now_xlsx_unknown_sheet_name_lists_the_real_sheets(tmp_path, monkeypatch):
    plain = _make_xlsx_bytes("TP Market Data", [("Currency", "Threshold"), ("USD", 2.0)])
    xlsx_path = tmp_path / "tp.xlsx"
    xlsx_path.write_bytes(plain)  # unencrypted — password_env_var left unset

    with pytest.raises(ValueError, match="TP Market Data"):
        reference_store.configure_source(
            "tp_xlsx_badsheet", str(xlsx_path), None, "tester", sheet_name="DoesNotExist",
        )


def test_sync_now_xlsx_two_tables_one_sheet_read_independently_via_column_range(tmp_path):
    table_a = [("SITE", "Currency", "Tenor"), ("LN", "USD", "1Y"), ("LN", "EUR", "2Y")]
    table_b = [("SITE", "Curve Name"), ("LN", "TP-USD"), ("LN", "TP-EUR"), ("LN", "TP-GBP")]
    plain = _make_xlsx_bytes("TP Market Data", table_a, second_table=table_b)
    xlsx_path = tmp_path / "tp_two_tables.xlsx"
    xlsx_path.write_bytes(plain)

    f_a = reference_store.configure_source(
        "tp_table_a", str(xlsx_path), None, "tester", sheet_name="TP Market Data", column_range="A:C",
    )
    f_b = reference_store.configure_source(
        "tp_table_b", str(xlsx_path), None, "tester", sheet_name="TP Market Data", column_range="E:F",
    )

    assert f_a.latest.columns == ["SITE", "Currency", "Tenor"]
    assert f_a.latest.records == 2
    rows_a = reference_store.get_rows(f_a.id)
    assert "Curve Name" not in rows_a[0]

    assert f_b.latest.columns == ["SITE", "Curve Name"]
    assert f_b.latest.records == 3  # table B has one more row than table A
    rows_b = reference_store.get_rows(f_b.id)
    assert "Currency" not in rows_b[0]
    assert "Tenor" not in rows_b[0]


def test_sync_now_xlsx_blank_join_key_cell_matches_a_sources_own_blank_value(tmp_path):
    """Regression test for the None-vs-"" mismatch between openpyxl (blank
    cell -> None) and lookup_engine._key_tuple()'s str(raw) (no None
    handling) — without parse_xlsx_rows()'s normalization, a blank xlsx
    cell would become the literal string "None", a different dict key
    than CSV's own blank-cell convention ("")."""
    plain = _make_xlsx_bytes("Sheet1", [("Code", "Value"), ("USD", "dollar"), ("", "blank-code")])
    xlsx_path = tmp_path / "blanks.xlsx"
    xlsx_path.write_bytes(plain)

    f = reference_store.configure_source("blanks_xlsx", str(xlsx_path), None, "tester", sheet_name="Sheet1")
    rows = reference_store.get_rows(f.id)
    assert rows[1]["Code"] == ""  # not the string "None"

    cfg = LookupConfig(lookup_type=LookupType.EXACT, reference_file_id=f.id,
                        join_keys=[{"source": "trade_code", "reference": "Code"}],
                        fields=[LookupFieldMap(source_column="Value", output_field="value")])
    idx = lookup_engine.build_index(rows, cfg)
    outcome = lookup_engine.apply_lookup({"trade_code": ""}, idx, None)
    assert outcome.status == "matched"
    assert outcome.fields_added == {"value": "blank-code"}


# --------------------------------------------------------------------------
# secret_crypto — Fernet-based encrypt-at-rest for a typed-in xlsx password
# --------------------------------------------------------------------------

def test_encrypt_decrypt_secret_round_trips(monkeypatch):
    from cryptography.fernet import Fernet

    monkeypatch.setenv("REFERENCE_SECRETS_KEY", Fernet.generate_key().decode())
    ciphertext = secret_crypto.encrypt_secret("hunter2")
    assert ciphertext != "hunter2"
    assert secret_crypto.decrypt_secret(ciphertext) == "hunter2"


def test_decrypt_secret_with_a_different_key_raises_clear_error(monkeypatch):
    from cryptography.fernet import Fernet

    monkeypatch.setenv("REFERENCE_SECRETS_KEY", Fernet.generate_key().decode())
    ciphertext = secret_crypto.encrypt_secret("hunter2")

    monkeypatch.setenv("REFERENCE_SECRETS_KEY", Fernet.generate_key().decode())
    with pytest.raises(ValueError, match="REFERENCE_SECRETS_KEY"):
        secret_crypto.decrypt_secret(ciphertext)


def test_encrypt_secret_without_the_key_env_var_names_it_in_the_error(monkeypatch):
    monkeypatch.delenv("REFERENCE_SECRETS_KEY", raising=False)
    with pytest.raises(ValueError, match="REFERENCE_SECRETS_KEY"):
        secret_crypto.encrypt_secret("hunter2")


# --------------------------------------------------------------------------
# reference_store — xlsx password as a typed-in, encrypted-at-rest value
# (the alternative to password_env_var), and deleting a reference file
# with an in-use warning
# --------------------------------------------------------------------------

def test_sync_now_xlsx_typed_password_encrypted_at_rest(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet

    monkeypatch.setenv("REFERENCE_SECRETS_KEY", Fernet.generate_key().decode())
    plain = _make_xlsx_bytes("Sheet1", [("Currency", "Threshold"), ("USD", 2.0)])
    xlsx_path = tmp_path / "ccy_typed.xlsx"
    xlsx_path.write_bytes(_encrypt_xlsx_bytes(plain, "typed-secret"))

    f = reference_store.configure_source(
        "ccy_xlsx_typed", str(xlsx_path), None, "tester",
        sheet_name="Sheet1", password="typed-secret",
    )
    assert f.last_sync_error is None
    assert f.latest.records == 1
    assert f.password_configured is True
    assert f.encrypted_password is not None
    assert f.encrypted_password != "typed-secret"  # never stored as plaintext
    assert f.password_env_var is None


def test_configure_source_rejects_both_password_options_at_once(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet

    monkeypatch.setenv("REFERENCE_SECRETS_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("SOME_PW_VAR", "irrelevant")
    plain = _make_xlsx_bytes("Sheet1", [("Currency", "Threshold"), ("USD", 2.0)])
    xlsx_path = tmp_path / "ccy_both.xlsx"
    xlsx_path.write_bytes(plain)

    with pytest.raises(ValueError, match="not both"):
        reference_store.configure_source(
            "ccy_xlsx_both", str(xlsx_path), None, "tester",
            password_env_var="SOME_PW_VAR", password="typed-secret",
        )


def test_reference_file_api_response_never_contains_the_ciphertext(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet

    monkeypatch.setenv("REFERENCE_SECRETS_KEY", Fernet.generate_key().decode())
    plain = _make_xlsx_bytes("Sheet1", [("Currency", "Threshold"), ("USD", 2.0)])
    xlsx_path = tmp_path / "ccy_dump.xlsx"
    xlsx_path.write_bytes(_encrypt_xlsx_bytes(plain, "typed-secret"))
    f = reference_store.configure_source(
        "ccy_xlsx_dump", str(xlsx_path), None, "tester", sheet_name="Sheet1", password="typed-secret",
    )

    dumped = f.model_dump(exclude={"encrypted_password"})
    assert "encrypted_password" not in dumped
    assert dumped["password_configured"] is True


# --------------------------------------------------------------------------
# .xlsb (Excel Binary Workbook) support — a different binary format
# openpyxl cannot open at all, read instead via pyxlsb. No real .xlsb
# binary was available to author for these tests (pyxlsb is read-only,
# and the available LibreOffice build has no .xlsb export filter), so
# `pyxlsb.open_workbook` is monkeypatched with a fake built from pyxlsb's
# own Cell(r, c, v) namedtuple shape — this exercises reference_store.py's
# OWN glue code (sheet resolution, column_range slicing, blank/header
# handling) against pyxlsb's real API, the same trust boundary already
# drawn around openpyxl/msoffcrypto (trusted to parse real bytes
# correctly; not re-tested here).
# --------------------------------------------------------------------------

def _fake_xlsb_workbook(sheets: dict):
    """`sheets` maps sheet name -> grid (list of rows, each a list of raw
    cell values, None for blank) — mirrors what pyxlsb.open_workbook()
    returns: `.sheets` is a plain name list, `.get_sheet()` resolves a
    case-insensitive name or a 1-based index, and `.rows()` yields each
    row as a list of `Cell(r, c, v)` namedtuples already indexed by
    absolute 0-based column number."""
    from pyxlsb.worksheet import Cell

    class _FakeSheet:
        def __init__(self, name, grid):
            self.name = name
            self._grid = grid
            self.closed = False

        def rows(self, sparse=False):
            for r, row in enumerate(self._grid):
                yield [Cell(r, c, v) for c, v in enumerate(row)]

        def close(self):
            self.closed = True

    class _FakeWorkbook:
        def __init__(self):
            self.closed = False

        @property
        def sheets(self):
            return list(sheets.keys())

        def get_sheet(self, idx):
            if isinstance(idx, str):
                for name in sheets:
                    if name.lower() == idx.lower():
                        return _FakeSheet(name, sheets[name])
                raise IndexError(idx)
            name = list(sheets.keys())[idx - 1]
            return _FakeSheet(name, sheets[name])

        def close(self):
            self.closed = True

    return _FakeWorkbook()


def test_parse_xlsx_rows_xlsb_two_tables_via_column_range(monkeypatch):
    import pyxlsb

    grid = {
        "TP Market Data": [
            ["Site", "COF", None, "Site", "VOF"],
            ["LDN", 1.55, None, "LDN", 9.11],
            ["NYC", 2.35, None, "NYC", 9.22],
        ],
    }
    monkeypatch.setattr(pyxlsb, "open_workbook", lambda source: _fake_xlsb_workbook(grid))

    left = reference_store.parse_xlsx_rows("tp.xlsb", "TP Market Data", "A:B", source_format="xlsb")
    right = reference_store.parse_xlsx_rows("tp.xlsb", "TP Market Data", "D:E", source_format="xlsb")
    assert left == [{"Site": "LDN", "COF": 1.55}, {"Site": "NYC", "COF": 2.35}]
    assert right == [{"Site": "LDN", "VOF": 9.11}, {"Site": "NYC", "VOF": 9.22}]


def test_parse_xlsx_rows_infers_xlsb_from_extension(monkeypatch):
    import pyxlsb

    grid = {"Sheet1": [["A", "B"], [1, 2]]}
    monkeypatch.setattr(pyxlsb, "open_workbook", lambda source: _fake_xlsb_workbook(grid))

    rows = reference_store.parse_xlsx_rows("whatever.xlsb", "Sheet1", None)  # no source_format given
    assert rows == [{"A": 1, "B": 2}]


def test_parse_xlsx_rows_xlsb_unknown_sheet_lists_real_sheets(monkeypatch):
    import pyxlsb

    grid = {"Sheet1": [["A"], [1]]}
    monkeypatch.setattr(pyxlsb, "open_workbook", lambda source: _fake_xlsb_workbook(grid))

    with pytest.raises(ValueError, match="Sheet1"):
        reference_store.parse_xlsx_rows("x.xlsb", "NoSuchSheet", None, source_format="xlsb")


def test_parse_xlsx_rows_xlsb_blank_cells_normalize_to_empty_string(monkeypatch):
    import pyxlsb

    grid = {"Sheet1": [["UTI", "Notional"], ["ABC", None], [None, None]]}
    monkeypatch.setattr(pyxlsb, "open_workbook", lambda source: _fake_xlsb_workbook(grid))

    rows = reference_store.parse_xlsx_rows("x.xlsb", "Sheet1", None, source_format="xlsb")
    assert rows == [{"UTI": "ABC", "Notional": ""}]  # fully-blank second row skipped


def test_sync_now_xlsb_password_protected_decrypts_then_parses(tmp_path, monkeypatch):
    """The password-resolve-and-decrypt step is shared, format-agnostic
    code already covered by the xlsx password tests above — this test's
    job is only to confirm that decrypted output actually reaches the
    xlsb reader branch (not just the xlsx one), by faking both
    msoffcrypto's decrypt and pyxlsb's read."""
    import msoffcrypto
    import pyxlsb

    grid = {"Sheet1": [["Currency", "Threshold"], ["USD", 2.0]]}
    monkeypatch.setattr(pyxlsb, "open_workbook", lambda source: _fake_xlsb_workbook(grid))

    class _FakeOfficeFile:
        def __init__(self, fh):
            pass

        def load_key(self, password, verify_password):
            assert password == "secret123"

        def decrypt(self, out):
            out.write(b"irrelevant-bytes")  # content doesn't matter — pyxlsb.open_workbook is faked too

    monkeypatch.setattr(msoffcrypto, "OfficeFile", _FakeOfficeFile)
    monkeypatch.setenv("TEST_XLSB_PW", "secret123")

    xlsb_path = tmp_path / "ccy.xlsb"
    xlsb_path.write_bytes(b"not-really-encrypted-bytes")  # only ever opened, never really parsed

    rows = reference_store.parse_xlsx_rows(str(xlsb_path), "Sheet1", None, password_env_var="TEST_XLSB_PW")
    assert rows == [{"Currency": "USD", "Threshold": 2.0}]


def test_get_day_index_reads_xlsb_via_extension_inference(tmp_path, monkeypatch):
    import pyxlsb

    grid = {"TP Market Data": [["Site", "COF"], ["LDN", 1.55]]}
    monkeypatch.setattr(pyxlsb, "open_workbook", lambda source: _fake_xlsb_workbook(grid))

    day_dir = tmp_path / "20261124"
    day_dir.mkdir()
    (day_dir / "TP Market Data.xlsb").write_bytes(b"fake-xlsb-bytes")  # content irrelevant, reader is faked
    template = str(tmp_path / "%Y%m%d" / "TP Market Data.xlsb")

    cfg = LookupConfig(
        lookup_type=LookupType.EXACT, reference_source="day_partitioned",
        day_partition_path_template=template, day_partition_field="d",
        day_partition_sheet_name="TP Market Data", day_partition_column_range="A:B",
        join_keys=[{"source": "site", "reference": "Site"}],
        fields=[LookupFieldMap(source_column="COF", output_field="CofRate")],
    )
    idx = day_partitioned_source.get_day_index(template, "2026-11-24", cfg)
    outcome = lookup_engine.apply_lookup({"site": "LDN"}, idx)
    assert outcome.status == "matched"
    assert outcome.fields_added == {"CofRate": 1.55}


def _rule_using_ref(rule_id, file_id):
    return _rule(rule_id=rule_id, name="Uses ref", workflow=Workflow(nodes=[
        WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=LookupConfig(
            lookup_type=LookupType.EXACT, reference_file_id=file_id,
            join_keys=[{"source": "a", "reference": "a"}],
            fields=[LookupFieldMap(source_column="b", output_field="b")],
        )),
    ]))


def test_find_rules_using_finds_a_published_rule_whose_lookup_references_the_file():
    yaml_service.save_rules([_rule_using_ref("USES_REF", "ref_in_use")], actor="tester")

    hits = reference_store.find_rules_using("ref_in_use")
    assert (TEST_PRODUCT, "USES_REF") in hits
    assert reference_store.find_rules_using("ref_not_used_anywhere") == []


def test_find_rules_using_finds_a_draft_rule_too():
    """A freshly-created or edited rule lives in draft_store until it's
    published — yaml_service.load_rules() alone would miss it, wrongly
    showing a reference file as unused while a draft rule's LOOKUP node
    already points at it (reproduced live via the actual create-rule API
    before this was fixed to go through rule_store.list_rules())."""
    rule = _rule_using_ref("USES_REF_DRAFT", "ref_in_use_draft")
    assert rule.status == RuleStatus.DRAFT
    rule_store.upsert_rule(rule, actor="tester")

    hits = reference_store.find_rules_using("ref_in_use_draft")
    assert (TEST_PRODUCT, "USES_REF_DRAFT") in hits


# --------------------------------------------------------------------------
# yaml_service — round trip, atomic write, preserving unrelated content,
# per-product isolation, and the rule_id -> product index
# --------------------------------------------------------------------------

def test_yaml_round_trip_and_preserves_unrelated_keys():
    rule = _rule(rule_id="A1", name="Rule A1")
    yaml_service.save_rules([rule], actor="tester")

    raw = yaml_service.load_raw(TEST_PRODUCT)
    raw["some_unrelated_section"] = {"kept": True}
    raw["rules"].append({"rule_id": "LEGACY", "product": TEST_PRODUCT, "name": "Legacy rule", "status": "DRAFT",
                          "enabled": True, "priority": 100, "conflict_handling": "first_match",
                          "authoring_mode": "visual", "interpretation_notes": [],
                          "workflow": {"nodes": [], "edges": []}, "required_columns": [],
                          "version": 1, "created_by": "x", "created_at": 0, "updated_by": "x",
                          "updated_at": 0, "notes": "", "approvals": [], "depends_on": []})
    s3_store.put_text(yaml_service._rules_file(TEST_PRODUCT), yaml_service.dump_to_text(raw))  # noqa: SLF001

    rule.name = "Rule A1 (edited)"
    yaml_service.save_rules([rule], actor="tester2")

    raw2 = yaml_service.load_raw(TEST_PRODUCT)
    assert raw2["some_unrelated_section"] == {"kept": True}
    ids = {r["rule_id"] for r in raw2["rules"]}
    assert ids == {"A1", "LEGACY"}
    a1 = next(r for r in raw2["rules"] if r["rule_id"] == "A1")
    assert a1["name"] == "Rule A1 (edited)"


def test_yaml_service_survives_concurrent_read_write():
    """Regression for a real production incident: exception_analysis calls
    into product_engine (and therefore yaml_service.load_rules()) once per
    trade, dispatched across a thread pool — so many threads read (and,
    less often, write) the same product's YAML at once. ruamel's YAML()
    instances hold mutable parser/emitter state across a single load()/
    dump() call; a shared module-level instance used from multiple threads
    corrupts that state and produces exactly the errors seen in prod
    ("string index out of range", "mapping values are not allowed here").
    yaml_service._new_yaml() (a fresh instance per call) is the fix — this
    test hammers it with concurrent readers and writers and asserts every
    read succeeds and parses, and the file is never left unparseable."""
    import threading

    product = "CONCURRENCY_TEST"
    yaml_service._ensure_dirs(product)  # noqa: SLF001
    yaml_service._atomic_write(product, {  # noqa: SLF001
        "schema_version": 1, "product": product,
        "rules": [{"rule_id": "SEED", "name": "seed"}],
    })

    errors: list = []
    errors_lock = threading.Lock()

    def writer(marker: int) -> None:
        try:
            raw = {
                "schema_version": 1, "product": product,
                "rules": [
                    {"rule_id": f"R{marker}_{i}", "name": "x" * 2000,
                     "notes": "colon: value, dash - text"}
                    for i in range(10)
                ],
            }
            yaml_service._atomic_write(product, raw)  # noqa: SLF001
        except Exception as exc:  # pragma: no cover - failure path under test
            with errors_lock:
                errors.append(("write", marker, exc))

    def reader(marker: int) -> None:
        try:
            for _ in range(15):
                data = yaml_service.load_raw(product)
                assert isinstance(data, dict)
                assert isinstance(data.get("rules"), list)
        except Exception as exc:  # pragma: no cover - failure path under test
            with errors_lock:
                errors.append(("read", marker, exc))

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
    threads += [threading.Thread(target=reader, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    final = yaml_service.load_raw(product)  # must still parse after the race
    assert len(final.get("rules", [])) > 0


def test_load_rules_cache_never_serves_stale_data():
    """load_rules() is now cached (see yaml_service._load_plain_rules_cached)
    to fix the real production slowdown: every evaluate_record()/
    evaluate_rows() call re-reads and re-parses YAML from disk with no
    caching, unlike the old rules_singleton the hardcoded validators used.
    This asserts the cache is still always correct: a save (or a rollback-
    style direct _atomic_write) must be visible on the very next
    load_rules() call, never stale by even one read. Exercises
    yaml_service.save_rules()/delete_rule() directly — rule_store's
    pre-submission statuses now route to draft_store instead, which is
    covered separately (see the "local working copy" test section)."""
    rule = _rule(rule_id="CACHE1", name="v1", priority=10)
    yaml_service.save_rules([rule], actor="tester")

    rules, _ = yaml_service.load_rules(TEST_PRODUCT)
    assert next(r for r in rules if r.rule_id == "CACHE1").name == "v1"

    rule.name = "v2"
    yaml_service.save_rules([rule], actor="tester")
    rules, _ = yaml_service.load_rules(TEST_PRODUCT)
    assert next(r for r in rules if r.rule_id == "CACHE1").name == "v2"

    yaml_service.delete_rule("CACHE1", TEST_PRODUCT, actor="tester")
    rules, _ = yaml_service.load_rules(TEST_PRODUCT)
    assert all(r.rule_id != "CACHE1" for r in rules)

    # A direct _atomic_write (what version_service.rollback_to does) must
    # also invalidate correctly, not just save_rules()/delete_rule().
    raw = yaml_service.load_raw(TEST_PRODUCT)
    raw["rules"].append({
        "rule_id": "CACHE2", "product": TEST_PRODUCT, "name": "rolled back",
        "status": "DRAFT", "enabled": True, "priority": 5,
        "conflict_handling": "first_match", "authoring_mode": "visual",
        "interpretation_notes": [], "workflow": {"nodes": [], "edges": []},
        "required_columns": [], "version": 1, "created_by": "x", "created_at": 0,
        "updated_by": "x", "updated_at": 0, "notes": "", "approvals": [], "depends_on": [],
    })
    yaml_service._ensure_dirs(TEST_PRODUCT)  # noqa: SLF001
    yaml_service._atomic_write(TEST_PRODUCT, raw)  # noqa: SLF001
    rules, _ = yaml_service.load_rules(TEST_PRODUCT)
    assert any(r.rule_id == "CACHE2" for r in rules)


def test_load_rules_cache_avoids_repeated_disk_reads():
    """The whole point of the cache: repeated load_rules() calls for an
    unchanged product must not keep hitting S3 — not even a HEAD — while
    still inside the bounded-staleness TTL window. Patches s3_store.head/
    get_text to count calls against this product's key specifically."""
    rule = _rule(rule_id="CACHEPERF1", name="x")
    rule_store.upsert_rule(rule, "tester")
    yaml_service.load_rules(TEST_PRODUCT)  # warm the cache

    key = yaml_service._rules_file(TEST_PRODUCT)  # noqa: SLF001
    real_head, real_get_text = s3_store.head, s3_store.get_text
    call_count = {"n": 0}

    def counting_head(k, *args, **kwargs):
        if k == key:
            call_count["n"] += 1
        return real_head(k, *args, **kwargs)

    def counting_get_text(k, *args, **kwargs):
        if k == key:
            call_count["n"] += 1
        return real_get_text(k, *args, **kwargs)

    s3_store.head = counting_head
    s3_store.get_text = counting_get_text
    try:
        for _ in range(20):
            yaml_service.load_rules(TEST_PRODUCT)
    finally:
        s3_store.head = real_head
        s3_store.get_text = real_get_text

    assert call_count["n"] == 0


def test_yaml_inspect_reports_parse_errors_without_crashing():
    s3_store.put_text(yaml_service._rules_file(TEST_PRODUCT),  # noqa: SLF001
                       "rules:\n  - rule_id: 'bad rule!'\n    name: Bad\n")  # invalid rule_id chars
    report = yaml_service.inspect_yaml(TEST_PRODUCT)
    assert report["rule_count"] == 1
    assert report["parsed_ok"] == 0
    assert len(report["parse_errors"]) == 1


def test_yaml_products_are_isolated_files():
    product_registry.create_product("OTHERPROD", "Other Product", "", "tester")
    yaml_service.save_rules([_rule(rule_id="P1", name="P1")], actor="tester")
    yaml_service.save_rules([_rule(rule_id="P2", name="P2", product="OTHERPROD")], actor="tester")

    testprod_rules, _ = yaml_service.load_rules(TEST_PRODUCT)
    otherprod_rules, _ = yaml_service.load_rules("OTHERPROD")
    assert {r.rule_id for r in testprod_rules} == {"P1"}
    assert {r.rule_id for r in otherprod_rules} == {"P2"}


def test_rule_id_to_product_index_resolves_without_scanning():
    yaml_service.save_rules([_rule(rule_id="IDX1", name="Indexed")], actor="tester")
    assert yaml_service.resolve_product("IDX1") == TEST_PRODUCT
    assert yaml_service.resolve_product("NOPE") is None


# --------------------------------------------------------------------------
# yaml_service.rename_product_rules — fixes a product registered under a
# code that doesn't match what the validator integration actually calls
# it (spec: GenericValidator resolves everything by this code, so a
# mismatch fails validation outright)
# --------------------------------------------------------------------------

def test_rename_product_rules_pure_rename_moves_rules_and_index():
    yaml_service.save_rules([_rule(rule_id="RN1", name="RN1"), _rule(rule_id="RN2", name="RN2")], actor="tester")
    version_service.publish_snapshot(TEST_PRODUCT, "tester", "d", ["RN1", "RN2"])

    moved = yaml_service.rename_product_rules(TEST_PRODUCT, "NEW_CODE", "tester")
    assert moved == 2

    old_rules, _ = yaml_service.load_rules(TEST_PRODUCT)
    new_rules, _ = yaml_service.load_rules("NEW_CODE")
    assert old_rules == []
    assert {r.rule_id for r in new_rules} == {"RN1", "RN2"}
    assert all(r.product == "NEW_CODE" for r in new_rules)
    assert yaml_service.resolve_product("RN1") == "NEW_CODE"
    assert not s3_store.exists(yaml_service._rules_file(TEST_PRODUCT))  # noqa: SLF001

    # version history moved with it on a pure rename
    assert version_service.next_version_number("NEW_CODE") == 2
    assert version_service.next_version_number(TEST_PRODUCT) == 1  # nothing left behind


def test_rename_product_rules_merge_combines_with_existing_target():
    product_registry.create_product("OTHERPROD", "Other Product", "", "tester")
    yaml_service.save_rules([_rule(rule_id="RN3", name="RN3")], actor="tester")
    yaml_service.save_rules([_rule(rule_id="RN4", name="RN4", product="OTHERPROD")], actor="tester")

    moved = yaml_service.rename_product_rules(TEST_PRODUCT, "OTHERPROD", "tester")
    assert moved == 1

    merged_rules, _ = yaml_service.load_rules("OTHERPROD")
    assert {r.rule_id for r in merged_rules} == {"RN3", "RN4"}
    old_rules, _ = yaml_service.load_rules(TEST_PRODUCT)
    assert old_rules == []


def test_rename_product_rules_collision_raises_and_writes_nothing():
    product_registry.create_product("OTHERPROD", "Other Product", "", "tester")
    yaml_service.save_rules([_rule(rule_id="DUP", name="from source")], actor="tester")
    yaml_service.save_rules([_rule(rule_id="DUP", name="from target", product="OTHERPROD")], actor="tester")

    with pytest.raises(ValueError):
        yaml_service.rename_product_rules(TEST_PRODUCT, "OTHERPROD", "tester")

    # nothing written on either side
    source_rules, _ = yaml_service.load_rules(TEST_PRODUCT)
    target_rules, _ = yaml_service.load_rules("OTHERPROD")
    assert {r.rule_id for r in source_rules} == {"DUP"}
    assert {r.rule_id for r in target_rules} == {"DUP"}
    assert next(r for r in target_rules if r.rule_id == "DUP").name == "from target"


def test_rename_product_rules_leaves_version_history_in_place_on_merge():
    product_registry.create_product("OTHERPROD", "Other Product", "", "tester")
    yaml_service.save_rules([_rule(rule_id="RN5", name="RN5")], actor="tester")
    yaml_service.save_rules([_rule(rule_id="RN6", name="RN6", product="OTHERPROD")], actor="tester")
    version_service.publish_snapshot(TEST_PRODUCT, "tester", "d", ["RN5"])
    version_service.publish_snapshot("OTHERPROD", "tester", "d", ["RN6"])

    yaml_service.rename_product_rules(TEST_PRODUCT, "OTHERPROD", "tester")

    # target's own version numbering is untouched by the merge
    assert version_service.next_version_number("OTHERPROD") == 2
    # source's version history is left on disk, not deleted or spliced in
    assert version_service.get_version(TEST_PRODUCT, 1) is not None


def test_rename_product_rules_empty_product_returns_zero():
    assert yaml_service.rename_product_rules(TEST_PRODUCT, "NEW_CODE", "tester") == 0


def test_rename_product_rules_renames_oar_convention_ids():
    old_id = f"OAR-{TEST_PRODUCT}-001"
    yaml_service.save_rules([_rule(rule_id=old_id, name="conventional")], actor="tester")

    moved = yaml_service.rename_product_rules(TEST_PRODUCT, "NEW_CODE", "tester")
    assert moved == 1

    new_id = "OAR-NEW_CODE-001"
    new_rules, _ = yaml_service.load_rules("NEW_CODE")
    assert {r.rule_id for r in new_rules} == {new_id}
    assert next(r for r in new_rules if r.rule_id == new_id).product == "NEW_CODE"

    # the stale old id no longer resolves — it was removed from the index,
    # not left pointing at a product that no longer has a rule under it
    assert yaml_service.resolve_product(old_id) is None
    assert yaml_service.resolve_product(new_id) == "NEW_CODE"


def test_rename_product_rules_leaves_custom_ids_unchanged():
    yaml_service.save_rules([_rule(rule_id="FX_DEVIATION_HIGH_RISK", name="custom")], actor="tester")

    moved = yaml_service.rename_product_rules(TEST_PRODUCT, "NEW_CODE", "tester")
    assert moved == 1

    new_rules, _ = yaml_service.load_rules("NEW_CODE")
    assert {r.rule_id for r in new_rules} == {"FX_DEVIATION_HIGH_RISK"}
    assert yaml_service.resolve_product("FX_DEVIATION_HIGH_RISK") == "NEW_CODE"


def test_rename_product_rules_collision_checked_against_renamed_ids():
    # the source's rule_id, once renamed to the OAR-{new_code}-NNN
    # convention, collides with an id already sitting under the target —
    # even though the raw, un-renamed source id ("OAR-TESTPROD-001") never
    # collides with anything. The collision guard must check the ids the
    # rename would actually produce, not the ones being renamed away.
    product_registry.create_product("OTHERPROD", "Other Product", "", "tester")
    yaml_service.save_rules(
        [_rule(rule_id=f"OAR-{TEST_PRODUCT}-001", name="source")], actor="tester"
    )
    yaml_service.save_rules(
        [_rule(rule_id="OAR-OTHERPROD-001", name="target", product="OTHERPROD")], actor="tester"
    )

    with pytest.raises(ValueError):
        yaml_service.rename_product_rules(TEST_PRODUCT, "OTHERPROD", "tester")

    # nothing written on either side
    source_rules, _ = yaml_service.load_rules(TEST_PRODUCT)
    target_rules, _ = yaml_service.load_rules("OTHERPROD")
    assert {r.rule_id for r in source_rules} == {f"OAR-{TEST_PRODUCT}-001"}
    assert {r.rule_id for r in target_rules} == {"OAR-OTHERPROD-001"}


# --------------------------------------------------------------------------
# rule_store — lifecycle transitions, product-scoped lookup
# --------------------------------------------------------------------------

def test_get_rule_resolves_product_automatically():
    # A fresh rule stays DRAFT -> local-only, so this resolves via
    # draft_store (which carries its own product) rather than the S3
    # rule_id index — test_submit_writes_through_to_s3_and_clears_local_draft
    # below covers the S3-index resolution path for a submitted rule.
    rule_store.upsert_rule(_rule(rule_id="L0", name="L0"), "tester")
    found = rule_store.get_rule("L0")  # no product passed
    assert found is not None and found.product == TEST_PRODUCT


def test_lifecycle_illegal_transition_rejected():
    rule = _rule(rule_id="L1", name="L1")
    rule_store.upsert_rule(rule, "tester")
    with pytest.raises(ValueError):
        rule_store.transition(rule, RuleStatus.PUBLISHED, "tester", Role.ADMIN)


def test_lifecycle_happy_path():
    rule = _rule(rule_id="L2", name="L2")
    rule_store.upsert_rule(rule, "tester")
    rule = rule_store.transition(rule, RuleStatus.VALIDATED, "admin", Role.ADMIN)
    rule = rule_store.transition(rule, RuleStatus.DRY_RUN_COMPLETED, "admin", Role.ADMIN)
    rule = rule_store.transition(rule, RuleStatus.PENDING_APPROVAL, "admin", Role.ADMIN)
    rule = rule_store.transition(rule, RuleStatus.APPROVED, "admin", Role.ADMIN)
    rule = rule_store.transition(rule, RuleStatus.PUBLISHED, "admin", Role.ADMIN)
    assert rule.status == RuleStatus.PUBLISHED
    assert len(rule.approvals) == 5


# --------------------------------------------------------------------------
# rule_store — local (pre-submission) working copy vs. S3, see draft_store.py
# --------------------------------------------------------------------------

class _S3CallCounter:
    """Counts s3_store.get_text/put_text/head calls while active, so a test
    can assert a code path never touched S3 at all."""

    def __enter__(self):
        self.n = 0
        self._real = (s3_store.get_text, s3_store.put_text, s3_store.head)

        def wrap(fn):
            def wrapped(*a, **kw):
                self.n += 1
                return fn(*a, **kw)
            return wrapped

        s3_store.get_text, s3_store.put_text, s3_store.head = (wrap(f) for f in self._real)
        return self

    def __exit__(self, *exc):
        s3_store.get_text, s3_store.put_text, s3_store.head = self._real


def test_draft_rule_creation_and_edits_never_touch_s3():
    with _S3CallCounter() as counter:
        rule = _rule(rule_id="LOCAL1", name="v1")
        rule_store.upsert_rule(rule, "tester")
        rule.name = "v2"
        rule_store.upsert_rule(rule, "tester")
    assert counter.n == 0
    assert draft_store.get("LOCAL1") is not None
    s3_rules, _ = yaml_service.load_rules(TEST_PRODUCT)
    assert "LOCAL1" not in {r.rule_id for r in s3_rules}


def test_validate_and_dry_run_status_bumps_stay_local():
    rule = _rule(rule_id="LOCAL2", name="LOCAL2")
    rule_store.upsert_rule(rule, "tester")
    with _S3CallCounter() as counter:
        rule = rule_store.transition(rule, RuleStatus.VALIDATED, "tester", Role.ADMIN)
        rule = rule_store.transition(rule, RuleStatus.DRY_RUN_COMPLETED, "tester", Role.ADMIN)
    assert counter.n == 0
    assert draft_store.get("LOCAL2").status == RuleStatus.DRY_RUN_COMPLETED


def test_submit_writes_through_to_s3_and_clears_local_draft():
    rule = _rule(rule_id="LOCAL3", name="LOCAL3")
    rule_store.upsert_rule(rule, "tester")
    rule = rule_store.transition(rule, RuleStatus.VALIDATED, "tester", Role.ADMIN)
    rule = rule_store.transition(rule, RuleStatus.DRY_RUN_COMPLETED, "tester", Role.ADMIN)
    rule = rule_store.transition(rule, RuleStatus.PENDING_APPROVAL, "tester", Role.ADMIN)

    assert draft_store.get("LOCAL3") is None  # promoted — no longer local-only
    s3_rules, _ = yaml_service.load_rules(TEST_PRODUCT)
    assert "LOCAL3" in {r.rule_id for r in s3_rules}
    assert yaml_service.resolve_product("LOCAL3") == TEST_PRODUCT  # S3 index resolves it now


def test_reediting_a_published_rule_goes_local_until_resubmitted():
    rule = _rule(rule_id="LOCAL4", name="v1")
    rule_store.upsert_rule(rule, "tester")
    rule.status = RuleStatus.PUBLISHED
    rule_store.upsert_rule(rule, "tester")  # S3-resident, as a real publish would leave it

    edited = rule.model_copy(deep=True)
    edited.name = "v2 (amended)"
    edited.status = RuleStatus.DRAFT  # what __init__.update_rule() does on an APPROVED/PUBLISHED edit
    with _S3CallCounter() as counter:
        rule_store.upsert_rule(edited, "tester")
    assert counter.n == 0

    s3_rules, _ = yaml_service.load_rules(TEST_PRODUCT)
    assert next(r for r in s3_rules if r.rule_id == "LOCAL4").status == RuleStatus.PUBLISHED
    assert next(r for r in s3_rules if r.rule_id == "LOCAL4").name == "v1"
    assert draft_store.get("LOCAL4").name == "v2 (amended)"
    # the merged read-path favors the local draft over the stale S3 copy
    assert rule_store.get_rule("LOCAL4").name == "v2 (amended)"


def test_build_product_yaml_text_includes_local_draft_content():
    rule = _rule(rule_id="LOCAL5", name="LOCAL5", notes="only in the local draft")
    rule_store.upsert_rule(rule, "tester")

    assert "LOCAL5" not in yaml_service.rules_yaml_text(TEST_PRODUCT)
    assert "LOCAL5" in rule_store.build_product_yaml_text(TEST_PRODUCT)


def test_structural_diff_fields_ignores_priority_and_bookkeeping():
    before = _rule(rule_id="FT1", name="FT1", priority=50, notes="old notes")
    after = before.model_copy(deep=True)
    after.priority = 10
    after.notes = "new notes"
    after.version += 1
    assert rule_store.structural_diff_fields(before, after) == set()


def test_structural_diff_fields_ignores_dataset_id():
    # Regression found via end-to-end testing: the workspace UI's "Bound
    # dataset" selector submits whatever dataset it's currently showing on
    # every Save — including a priority-only one — so a rule could pick up
    # a dataset_id it never had (e.g. left over from browsing another rule
    # earlier in the session) and lose fast-track eligibility for a change
    # that never touched its actual evaluation logic. dataset_id is never
    # read by evaluate_record()/evaluate_product() (both take it as an
    # explicit call argument), so it belongs with the other bookkeeping
    # fields here.
    before = _rule(rule_id="FT1B", name="FT1B", priority=50, dataset_id=None)
    after = before.model_copy(deep=True)
    after.priority = 10
    after.dataset_id = "ds_whatever_the_ui_happened_to_show"
    assert rule_store.structural_diff_fields(before, after) == set()


def test_structural_diff_fields_catches_a_logic_change():
    before = _rule(rule_id="FT2", name="FT2", priority=50)
    after = before.model_copy(deep=True)
    after.priority = 10  # also changes priority, alongside a real logic edit
    after.conflict_handling = ConflictHandling.ALL_MATCHING
    assert "conflict_handling" in rule_store.structural_diff_fields(before, after)


def test_structural_diff_fields_priority_only_edit_on_self_group_rule():
    # Regression: structural_diff_fields does a full model_dump JSON diff on
    # the whole Rule, treating `workflow` as one opaque blob — it was never
    # node-type-specific, so a rule built from the newer primitives (self-
    # group LOOKUP with an aggregate, multi-step CALCULATE) needs no special
    # handling here. Confirms that stays true as those primitives get used
    # by the next round of product migrations.
    lookup = LookupConfig(
        lookup_type=LookupType.SELF_GROUP, group_by_field="structure_id",
        fields=[
            LookupFieldMap(source_column="pnl", output_field="total_pnl", aggregate="sum"),
            LookupFieldMap(source_column="threshold", output_field="max_threshold", aggregate="max"),
        ],
    )
    workflow = Workflow(
        nodes=[
            WorkflowNode(id="in", type=NodeType.INPUT),
            WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=lookup),
            WorkflowNode(id="abs", type=NodeType.CALCULATE, calculate=DeriveSpec(
                output_field="pnl_abs",
                formula={"kind": "operation", "op": "abs", "operands": [{"kind": "field", "field": "total_pnl"}]})),
            WorkflowNode(id="cond", type=NodeType.CONDITION, condition=ConditionGroup(operator="AND", children=[
                Condition(field="pnl_abs", operator=Operator.LTE, value=ValueRef(type="column", name="max_threshold")),
            ])),
            WorkflowNode(id="out", type=NodeType.OUTCOME, outcomes=[
                OutcomeAction(field="Reason", value=ValueRef(type="static", value="SG-FT")),
            ]),
        ],
        edges=[WorkflowEdge(source="in", target="lk"), WorkflowEdge(source="lk", target="abs"),
               WorkflowEdge(source="abs", target="cond"), WorkflowEdge(source="cond", target="out")],
    )
    before = _rule(rule_id="FTSG1", name="FTSG1", priority=50, workflow=workflow)
    after = before.model_copy(deep=True)
    after.priority = 10  # priority-only edit
    assert rule_store.structural_diff_fields(before, after) == set()

    # A real edit inside the self-group LOOKUP's aggregate is still caught.
    after2 = before.model_copy(deep=True)
    after2.workflow.nodes[1].lookup.fields[1].aggregate = "min"
    assert "workflow" in rule_store.structural_diff_fields(before, after2)


def test_fast_track_submit_rejected_without_eligibility():
    rule = _rule(rule_id="FT3", name="FT3", status=RuleStatus.DRAFT, fast_track_eligible=False)
    rule_store.upsert_rule(rule, "tester")
    with pytest.raises(ValueError, match="cannot submit directly"):
        rule_store.transition(rule, RuleStatus.PENDING_APPROVAL, "admin", Role.ADMIN)


def test_fast_track_submit_allowed_when_eligible():
    # Simulates what update_rule does: a PUBLISHED rule demoted to DRAFT by
    # a priority-only edit is marked fast_track_eligible, so it can jump
    # straight to PENDING_APPROVAL without a fresh validate/dry-run pass.
    rule = _rule(rule_id="FT4", name="FT4", status=RuleStatus.DRAFT, fast_track_eligible=True)
    rule_store.upsert_rule(rule, "tester")
    rule = rule_store.transition(rule, RuleStatus.PENDING_APPROVAL, "admin", Role.ADMIN)
    assert rule.status == RuleStatus.PENDING_APPROVAL


def test_next_rule_id_starts_at_001_for_a_fresh_product():
    assert rule_store.next_rule_id(TEST_PRODUCT) == f"OAR-{TEST_PRODUCT}-001"


def test_next_rule_id_ignores_draft_rules():
    rule = _rule(rule_id=f"OAR-{TEST_PRODUCT}-001", name="draft only")
    rule_store.upsert_rule(rule, "tester")  # stays DRAFT — never approved
    assert rule_store.next_rule_id(TEST_PRODUCT) == f"OAR-{TEST_PRODUCT}-001"


def test_next_rule_id_increments_past_approved_and_published_rules():
    r1 = _rule(rule_id=f"OAR-{TEST_PRODUCT}-001", name="one")
    rule_store.upsert_rule(r1, "tester")
    r1 = rule_store.transition(r1, RuleStatus.VALIDATED, "admin", Role.ADMIN)
    r1 = rule_store.transition(r1, RuleStatus.DRY_RUN_COMPLETED, "admin", Role.ADMIN)
    r1 = rule_store.transition(r1, RuleStatus.PENDING_APPROVAL, "admin", Role.ADMIN)
    r1 = rule_store.transition(r1, RuleStatus.APPROVED, "admin", Role.ADMIN)  # approved, not yet published
    assert rule_store.next_rule_id(TEST_PRODUCT) == f"OAR-{TEST_PRODUCT}-002"

    r1 = rule_store.transition(r1, RuleStatus.PUBLISHED, "admin", Role.ADMIN)
    assert rule_store.next_rule_id(TEST_PRODUCT) == f"OAR-{TEST_PRODUCT}-002"  # unchanged by publish itself

    r2 = _rule(rule_id=f"OAR-{TEST_PRODUCT}-002", name="two", status=RuleStatus.PUBLISHED)
    rule_store.upsert_rule(r2, "tester")
    assert rule_store.next_rule_id(TEST_PRODUCT) == f"OAR-{TEST_PRODUCT}-003"


def test_set_enabled_is_independent_of_lifecycle_status():
    rule = _rule(rule_id="L3", name="L3")
    rule_store.upsert_rule(rule, "tester")
    assert rule.enabled is True
    rule = rule_store.set_enabled(rule, False, "admin")
    assert rule.enabled is False
    assert rule.status == RuleStatus.DRAFT  # unaffected


def test_version_publish_and_rollback_is_additive():
    rule = _rule(rule_id="V1", name="V1")
    rule_store.upsert_rule(rule, "tester")
    v1 = version_service.publish_snapshot(TEST_PRODUCT, "tester", "first", ["V1"])
    assert v1.version == 1
    v2 = version_service.rollback_to(TEST_PRODUCT, 1, "admin")
    assert v2.version == 2  # rollback creates a new version, never deletes v1
    assert version_service.get_version(TEST_PRODUCT, 1) is not None


def test_versions_are_independent_per_product():
    product_registry.create_product("OTHERPROD2", "Other 2", "", "tester")
    rule_store.upsert_rule(_rule(rule_id="VP1", name="VP1"), "tester")
    rule_store.upsert_rule(_rule(rule_id="VP2", name="VP2", product="OTHERPROD2"), "tester")
    version_service.publish_snapshot(TEST_PRODUCT, "tester", "d", ["VP1"])
    version_service.publish_snapshot(TEST_PRODUCT, "tester", "d2", ["VP1"])
    version_service.publish_snapshot("OTHERPROD2", "tester", "d", ["VP2"])
    assert version_service.next_version_number(TEST_PRODUCT) == 3
    assert version_service.next_version_number("OTHERPROD2") == 2


# --------------------------------------------------------------------------
# product_registry
# --------------------------------------------------------------------------

def test_product_registry_seeded_from_asset_classes():
    codes = {p.code for p in product_registry.list_products()}
    assert {"CASH_BONDS", "GFX_CASH", "IRD", "MM"} <= codes


def test_product_enable_disable():
    product_registry.set_enabled(TEST_PRODUCT, False, "admin")
    assert product_registry.get_product(TEST_PRODUCT).enabled is False
    product_registry.set_enabled(TEST_PRODUCT, True, "admin")
    assert product_registry.get_product(TEST_PRODUCT).enabled is True


def test_set_enabled_refreshes_cache_so_read_after_write_is_never_stale():
    # Regression for the bounded-staleness read cache added to speed up
    # evaluate_record()'s per-trade get_product() call: within the TTL
    # window, get_product()/list_products()/is_known_product() must still
    # see a write that just happened, not up to 30s-old cached data.
    product_registry.get_product(TEST_PRODUCT)  # warm the cache
    product_registry.set_enabled(TEST_PRODUCT, False, "admin")
    with _S3CallCounter() as counter:
        assert product_registry.get_product(TEST_PRODUCT).enabled is False
        assert product_registry.is_known_product(TEST_PRODUCT) is True
        assert any(p.code == TEST_PRODUCT and p.enabled is False for p in product_registry.list_products())
    assert counter.n == 0  # served from the refreshed cache, no extra S3 calls


def test_product_create_duplicate_rejected():
    with pytest.raises(ValueError):
        product_registry.create_product(TEST_PRODUCT, "dup", "", "tester")


def test_rename_product_pure_rename_moves_config_and_drops_old_code():
    product_registry.set_enabled(TEST_PRODUCT, False, "admin")
    product, merged = product_registry.rename_product(TEST_PRODUCT, "RENAMED_CODE", "admin")
    assert merged is False
    assert product.code == "RENAMED_CODE"
    assert product.enabled is False  # config carried over, not reset
    assert product_registry.get_product(TEST_PRODUCT) is None
    assert product_registry.get_product("RENAMED_CODE") is not None


def test_rename_product_merge_keeps_target_config_authoritative():
    product_registry.create_product("REALCODE", "Real Product", "the correct one", "admin")
    product_registry.set_enabled("REALCODE", False, "admin")  # target's own config
    product, merged = product_registry.rename_product(TEST_PRODUCT, "REALCODE", "admin")
    assert merged is True
    assert product.code == "REALCODE"
    assert product.enabled is False  # target's config wins, not TEST_PRODUCT's
    assert product_registry.get_product(TEST_PRODUCT) is None


def test_rename_product_unregistered_old_code_registers_new_code_fresh():
    # old_code doesn't have to be a registered product — the other real
    # shape this fixes is a rules directory that was never registered at
    # all (an orphan, e.g. GFXCASH next to the registered GFX_CASH). The
    # route layer (not this function) is what refuses a pure typo — see
    # the route's own guard requiring old_code to be registered OR have
    # rules on disk.
    product, merged = product_registry.rename_product("NO_SUCH_PRODUCT", "FRESH_CODE", "admin")
    assert merged is False
    assert product.code == "FRESH_CODE"
    assert product_registry.get_product("NO_SUCH_PRODUCT") is None


def test_rename_product_same_code_raises():
    with pytest.raises(ValueError):
        product_registry.rename_product(TEST_PRODUCT, TEST_PRODUCT.lower(), "admin")


def test_rename_product_does_not_resurrect_asset_class_seeded_code():
    # Regression for the actual reported bug: renaming AWAY from a code
    # that's also one of ASSET_CLASSES's seeded defaults (CASH_BONDS is
    # one — see app/core/asset_classes.py) must not have it silently
    # reappear the next time anything calls _load() (e.g. the very next
    # GET /products the frontend's own post-rename reload() makes).
    product_registry.rename_product("CASH_BONDS", "CASHBONDS_FIXED", "admin")
    assert product_registry.get_product("CASH_BONDS") is None
    # simulate the frontend's reload() — any ordinary read call
    product_registry.list_products()
    product_registry.get_product("CASH_BONDS")
    assert product_registry.get_product("CASH_BONDS") is None
    assert product_registry.get_product("CASHBONDS_FIXED") is not None


def test_create_product_clears_rename_tombstone():
    product_registry.rename_product(TEST_PRODUCT, "RENAMED_AWAY", "admin")
    assert product_registry.get_product(TEST_PRODUCT) is None
    # deliberately re-creating the old code should work, not be silently
    # blocked by its own earlier rename
    product_registry.create_product(TEST_PRODUCT, "Recreated", "", "admin")
    assert product_registry.get_product(TEST_PRODUCT) is not None


def test_delete_product_removes_the_registry_entry():
    product_registry.delete_product(TEST_PRODUCT, "admin")
    assert product_registry.get_product(TEST_PRODUCT) is None


def test_delete_product_unknown_code_raises():
    with pytest.raises(ValueError):
        product_registry.delete_product("NO_SUCH_PRODUCT", "admin")


def test_delete_product_does_not_resurrect_asset_class_seeded_code():
    # Same regression rename_product() already guards against — deleting
    # a code that's also one of ASSET_CLASSES's seeded defaults must not
    # have it silently reappear on the next ordinary read.
    product_registry.delete_product("CASH_BONDS", "admin")
    assert product_registry.get_product("CASH_BONDS") is None
    product_registry.list_products()
    assert product_registry.get_product("CASH_BONDS") is None


def test_delete_product_route_cascades_to_draft_and_published_rules():
    draft = _rule(rule_id="DELPROD-DRAFT", name="Draft rule")  # status defaults to DRAFT
    rule_store.upsert_rule(draft, "tester")
    published = _rule(rule_id="DELPROD-PUB", name="Published rule", status=RuleStatus.PUBLISHED)
    rule_store.upsert_rule(published, "tester")
    assert {r.rule_id for r in rule_store.list_rules(TEST_PRODUCT)} >= {"DELPROD-DRAFT", "DELPROD-PUB"}

    # Mirrors the route handler's own cascade (not an HTTP call — the
    # route is a thin wrapper over exactly these two calls).
    rules = rule_store.list_rules(TEST_PRODUCT)
    for r in rules:
        rule_store.delete_rule(r.rule_id, "admin", TEST_PRODUCT)
    product_registry.delete_product(TEST_PRODUCT, "admin")

    assert product_registry.get_product(TEST_PRODUCT) is None
    assert rule_store.get_rule("DELPROD-DRAFT") is None
    assert rule_store.get_rule("DELPROD-PUB") is None


def test_product_reason_codes_and_rule_count_aggregate_correctly():
    # Mirrors GET /products/{code}'s own one-liners exactly — the route
    # has no extraction logic of its own, just this composition over
    # rule_store.list_rules() + explain_service.extract_reason_code().
    def _outcome_rule(rule_id, reason):
        return _rule(rule_id=rule_id, name=rule_id, workflow=Workflow(nodes=[
            WorkflowNode(id="out", type=NodeType.OUTCOME, outcomes=[
                OutcomeAction(field="Reason", value=ValueRef(type="static", value=reason)),
            ]),
        ]))

    rule_store.upsert_rule(_outcome_rule("RC-1", "MKD-TP Curve"), "tester")
    rule_store.upsert_rule(_outcome_rule("RC-2", "MKD-TP Curve"), "tester")
    rule_store.upsert_rule(_outcome_rule("RC-3", "OTHER-CODE"), "tester")

    all_rules = rule_store.list_rules(TEST_PRODUCT)
    reason_codes = sorted({rc for r in all_rules if (rc := explain_service.extract_reason_code(r))})
    assert len(all_rules) == 3
    assert reason_codes == ["MKD-TP Curve", "OTHER-CODE"]


def test_consistency_report_flags_orphaned_dir_with_rules():
    yaml_service.save_rules([_rule(rule_id="ORPH1", name="ORPH1", product="ORPHAN_CODE")], actor="tester")
    report = product_registry.consistency_report()
    assert {"code": "ORPHAN_CODE", "rule_count": 1} in report["orphaned_with_rules"]
    assert TEST_PRODUCT not in [o["code"] for o in report["orphaned_with_rules"]]


def test_consistency_report_separates_empty_scaffold_dirs_from_real_orphans():
    # A stray key under the product's prefix (e.g. a leftover history
    # backup) with no live business_rules.yml — the S3 equivalent of an
    # empty-but-created local directory.
    s3_store.put_text(f"{yaml_service._product_dir('EMPTY_SCAFFOLD')}/_history/.keep", "")  # noqa: SLF001
    report = product_registry.consistency_report()
    assert "EMPTY_SCAFFOLD" in report["empty_scaffold_dirs"]
    assert "EMPTY_SCAFFOLD" not in [o["code"] for o in report["orphaned_with_rules"]]


def test_consistency_report_registered_without_rules_is_informational():
    report = product_registry.consistency_report()
    assert TEST_PRODUCT in report["registered_without_rules"]


# --------------------------------------------------------------------------
# product_engine — the generic_validator: multi-rule evaluation + fail-safe
# --------------------------------------------------------------------------

def _pub_rule(rule_id: str, threshold: float, priority: int = 100,
              conflict: ConflictHandling = ConflictHandling.FIRST_MATCH) -> Rule:
    rule = _rule(rule_id=rule_id, name=rule_id, priority=priority, conflict_handling=conflict, workflow=Workflow(
        nodes=[
            WorkflowNode(id="in", type=NodeType.INPUT),
            WorkflowNode(id="cond", type=NodeType.CONDITION, condition=ConditionGroup(operator="AND", children=[
                Condition(field="deviation", operator=Operator.GT, value=ValueRef(type="static", value=threshold)),
            ])),
            WorkflowNode(id="out", type=NodeType.OUTCOME, outcomes=[
                OutcomeAction(field="Reason", value=ValueRef(type="static", value=rule_id)),
            ]),
        ],
        edges=[WorkflowEdge(source="in", target="cond"), WorkflowEdge(source="cond", target="out")],
    ))
    rule_store.upsert_rule(rule, "tester")
    rule.status = RuleStatus.PUBLISHED
    return rule_store.upsert_rule(rule, "tester")


def _dataset(rows):
    return dataset_store.put("TEST", {"product_type": TEST_PRODUCT}, rows).id


def test_product_engine_fail_safe_when_disabled():
    _pub_rule("PR1", threshold=5.0)
    product_registry.set_enabled(TEST_PRODUCT, False, "admin")
    ds = _dataset([{"id": 1, "deviation": 1.0}, {"id": 2, "deviation": 9.0}])
    result = product_engine.evaluate_product(TEST_PRODUCT, ds, "tester", record_id_field="id")
    assert result.summary.fail_safe_triggered is True
    assert result.summary.matched == 2  # alerts everything


def test_product_engine_fail_safe_when_no_active_rules():
    ds = _dataset([{"id": 1, "deviation": 1.0}])
    result = product_engine.evaluate_product(TEST_PRODUCT, ds, "tester", record_id_field="id")
    assert result.summary.fail_safe_triggered is True
    assert "no active" in result.summary.fail_safe_reason


def test_product_engine_first_match_priority_order():
    _pub_rule("LOW_PRIORITY_NUM_WINS", threshold=1.0, priority=1)   # matches deviation=9 first (evaluated first)
    _pub_rule("HIGH_PRIORITY_NUM_LOSES", threshold=1.0, priority=50)
    ds = _dataset([{"id": 1, "deviation": 9.0}])
    result = product_engine.evaluate_product(TEST_PRODUCT, ds, "tester", record_id_field="id")
    assert result.summary.fail_safe_triggered is False
    assert result.records[0].matched_rule_id == "LOW_PRIORITY_NUM_WINS"


def test_product_engine_all_matching_merges_outcomes():
    _pub_rule("RULE_A", threshold=1.0, priority=1, conflict=ConflictHandling.ALL_MATCHING)
    _pub_rule("RULE_B", threshold=1.0, priority=2, conflict=ConflictHandling.ALL_MATCHING)
    ds = _dataset([{"id": 1, "deviation": 9.0}])
    result = product_engine.evaluate_product(TEST_PRODUCT, ds, "tester", record_id_field="id")
    assert set(result.records[0].matched_rule_ids) == {"RULE_A", "RULE_B"}


def test_product_engine_disabled_rule_excluded_from_active_set():
    rule = _pub_rule("TOGGLE_ME", threshold=1.0)
    rule_store.set_enabled(rule, False, "admin")
    ds = _dataset([{"id": 1, "deviation": 9.0}])
    result = product_engine.evaluate_product(TEST_PRODUCT, ds, "tester", record_id_field="id")
    assert result.summary.fail_safe_triggered is True  # zero *active* (published+enabled) rules left


def test_product_engine_evaluate_rows_matches_evaluate_product():
    """evaluate_rows() (the in-memory-list path a real exception_analysis
    caller uses, since it already holds pre-filtered/pre-transformed rows
    rather than a registered dataset_id) must give byte-identical per-record
    results to evaluate_product() for the same rows — it's the same code
    now, just entered without a dataset_store round trip."""
    _pub_rule("ROWS1", threshold=1.0)
    rows = [{"id": 1, "deviation": 9.0}, {"id": 2, "deviation": 0.1}]
    ds = _dataset(rows)
    via_dataset = product_engine.evaluate_product(TEST_PRODUCT, ds, "tester", record_id_field="id")
    via_rows = product_engine.evaluate_rows(TEST_PRODUCT, rows, "tester", record_id_field="id")
    assert [r.model_dump(mode="json") for r in via_rows.records] == [r.model_dump(mode="json") for r in via_dataset.records]
    assert via_rows.summary.model_dump(mode="json") == via_dataset.summary.model_dump(mode="json")


def test_product_engine_evaluate_rows_dataset_id_defaults_to_none():
    _pub_rule("ROWS2", threshold=1.0)
    result = product_engine.evaluate_rows(TEST_PRODUCT, [{"id": 1, "deviation": 9.0}], "tester", record_id_field="id")
    assert result.dataset_id is None


def test_product_engine_evaluate_rows_fail_safe_when_disabled():
    _pub_rule("ROWS3", threshold=1.0)
    product_registry.set_enabled(TEST_PRODUCT, False, "admin")
    result = product_engine.evaluate_rows(TEST_PRODUCT, [{"id": 1, "deviation": 9.0}], "tester", record_id_field="id")
    assert result.summary.fail_safe_triggered is True
    assert result.summary.matched == 1


def test_product_engine_evaluate_rows_unregistered_product_raises():
    with pytest.raises(ValueError):
        product_engine.evaluate_rows("NOT_A_REAL_PRODUCT", [{"id": 1}], "tester")


# --------------------------------------------------------------------------
# condition_engine — MATCHES_PATTERN (legacy _match_pattern/fnmatch parity)
# --------------------------------------------------------------------------

def test_matches_pattern_glob_is_case_sensitive():
    cond = Condition(field="product_type", operator=Operator.MATCHES_PATTERN, value=ValueRef(type="static", value="*SWAP*"))
    assert condition_engine.eval_condition(cond, {"product_type": "IR_SWAP"}).result is True
    assert condition_engine.eval_condition(cond, {"product_type": "ir_swap"}).result is False
    assert condition_engine.eval_condition(cond, {"product_type": "BOND"}).result is False


# --------------------------------------------------------------------------
# workflow_engine — coalesce transform (legacy _pick canonical/raw fallback)
# --------------------------------------------------------------------------

def test_coalesce_transform_prefers_canonical_then_falls_back():
    node = WorkflowNode(id="n", type=NodeType.TRANSFORM,
                         transform={"op": "coalesce", "output_field": "deal_level",
                                    "fields": ["deal_level", "epe_deal_level"]})
    status, fields = workflow_engine._apply_transform(node, {"deal_level": None, "epe_deal_level": 7})
    assert status == "ok" and fields == {"deal_level": 7}

    status, fields = workflow_engine._apply_transform(node, {"deal_level": 0, "epe_deal_level": 7})
    assert fields == {"deal_level": 0}  # 0 is a real value, not treated as missing

    status, fields = workflow_engine._apply_transform(node, {})
    assert fields == {"deal_level": None}


def test_concat_transform_joins_fields_with_no_separator():
    node = WorkflowNode(id="n", type=NodeType.TRANSFORM,
                         transform={"op": "concat", "output_field": "curve_key",
                                    "fields": ["ccy", "curve_type"]})
    status, fields = workflow_engine._apply_transform(node, {"ccy": "USD", "curve_type": "OIS"})
    assert status == "ok" and fields == {"curve_key": "USDOIS"}


def test_concat_transform_joins_fields_with_a_separator():
    node = WorkflowNode(id="n", type=NodeType.TRANSFORM,
                         transform={"op": "concat", "output_field": "curve_key", "separator": "-",
                                    "fields": ["ccy", "curve_type"]})
    status, fields = workflow_engine._apply_transform(node, {"ccy": "USD", "curve_type": "OIS"})
    assert fields == {"curve_key": "USD-OIS"}


def test_concat_transform_blank_field_contributes_empty_string_not_none():
    node = WorkflowNode(id="n", type=NodeType.TRANSFORM,
                         transform={"op": "concat", "output_field": "curve_key",
                                    "fields": ["ccy", "curve_type"]})
    status, fields = workflow_engine._apply_transform(node, {"ccy": "USD", "curve_type": None})
    assert fields == {"curve_key": "USD"}  # not "USDNone"


def test_concat_transform_end_to_end_via_run_workflow():
    lookup_ref = reference_store.upload_version(
        "curve_key_lookup", [{"CurveKey": "USDOIS", "Rate": 1.55}], "tester",
    )
    wf = Workflow(
        nodes=[
            WorkflowNode(id="in", type=NodeType.INPUT),
            WorkflowNode(id="tx", type=NodeType.TRANSFORM, transform={
                "op": "concat", "output_field": "curve_key", "fields": ["ccy", "curve_type"],
            }),
            WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=LookupConfig(
                lookup_type=LookupType.EXACT, reference_file_id=lookup_ref.id,
                join_keys=[{"source": "curve_key", "reference": "CurveKey"}],
                fields=[LookupFieldMap(source_column="Rate", output_field="Rate")],
            )),
        ],
        edges=[WorkflowEdge(source="in", target="tx"), WorkflowEdge(source="tx", target="lk")],
    )
    results, _, summary = workflow_engine.run_workflow(
        wf, [{"trade_id": 1, "ccy": "USD", "curve_type": "OIS"}],
        reference_store.reference_loader, record_id_field="trade_id",
    )
    assert summary.matched == 1
    assert results[0].final_record["curve_key"] == "USDOIS"
    assert results[0].final_record["Rate"] == 1.55


def test_date_diff_days_transform_basic_case():
    node = WorkflowNode(id="n", type=NodeType.TRANSFORM, transform={
        "op": "date_diff_days", "output_field": "tenor_days",
        "end_field": "maturity_date", "start_field": "trade_date",
    })
    status, fields = workflow_engine._apply_transform(
        node, {"maturity_date": "2026-04-15", "trade_date": "2026-01-15"})
    assert status == "ok" and fields == {"tenor_days": 90}


def test_date_diff_days_transform_negative_when_reversed():
    node = WorkflowNode(id="n", type=NodeType.TRANSFORM, transform={
        "op": "date_diff_days", "output_field": "tenor_days",
        "end_field": "maturity_date", "start_field": "trade_date",
    })
    status, fields = workflow_engine._apply_transform(
        node, {"maturity_date": "2026-01-15", "trade_date": "2026-04-15"})
    assert status == "ok" and fields == {"tenor_days": -90}


def test_date_diff_days_transform_missing_field_is_an_error_not_zero():
    node = WorkflowNode(id="n", type=NodeType.TRANSFORM, transform={
        "op": "date_diff_days", "output_field": "tenor_days",
        "end_field": "maturity_date", "start_field": "trade_date",
    })
    status, fields = workflow_engine._apply_transform(
        node, {"maturity_date": "2026-04-15", "trade_date": None})
    assert status == "error" and fields == {}


def test_date_diff_days_transform_non_canonical_date_is_an_error():
    # Needs a parse_date step first — not another format-guessing entry point.
    node = WorkflowNode(id="n", type=NodeType.TRANSFORM, transform={
        "op": "date_diff_days", "output_field": "tenor_days",
        "end_field": "maturity_date", "start_field": "trade_date",
    })
    status, fields = workflow_engine._apply_transform(
        node, {"maturity_date": "15/04/2026", "trade_date": "2026-01-15"})
    assert status == "error" and fields == {}


def test_tenor_calculated_coalesce_then_date_diff_days_end_to_end():
    # The actual motivating recipe: Tenor Calculated = Maturity Date minus
    # Trade Date, falling back to COB Date only when Trade Date is missing
    # — one TRANSFORM node, two chained entries (coalesce then
    # date_diff_days), no new node type needed.
    wf = Workflow(
        nodes=[
            WorkflowNode(id="in", type=NodeType.INPUT),
            WorkflowNode(id="tx", type=NodeType.TRANSFORM, transform={"transforms": [
                {"op": "coalesce", "output_field": "effective_start_date",
                 "fields": ["trade_date", "cob_date"]},
                {"op": "date_diff_days", "output_field": "TenorCalculated",
                 "end_field": "maturity_date", "start_field": "effective_start_date"},
            ]}),
        ],
        edges=[WorkflowEdge(source="in", target="tx")],
    )
    results, _, summary = workflow_engine.run_workflow(
        wf, [
            {"trade_id": 1, "maturity_date": "2026-04-15", "trade_date": "2026-01-15", "cob_date": "2026-01-10"},
            {"trade_id": 2, "maturity_date": "2026-04-15", "trade_date": None, "cob_date": "2026-01-10"},
        ],
        reference_store.reference_loader, record_id_field="trade_id",
    )
    by_id = {r.record_id: r.final_record for r in results}
    assert by_id[1]["TenorCalculated"] == 90  # used trade_date
    assert by_id[2]["TenorCalculated"] == 95  # trade_date missing -> fell back to cob_date


def _transform_node(**cfg):
    return WorkflowNode(id="n", type=NodeType.TRANSFORM, transform=cfg)


def test_trim_transform_strips_whitespace():
    node = _transform_node(op="trim", field="book", output_field="book")
    status, fields = workflow_engine._apply_transform(node, {"book": "  HKFXO_052  "})
    assert status == "ok" and fields == {"book": "HKFXO_052"}


def test_substring_transform_start_and_end():
    node = _transform_node(op="substring", field="book", output_field="prefix", start=0, end=3)
    status, fields = workflow_engine._apply_transform(node, {"book": "HKFXO_052"})
    assert fields == {"prefix": "HKF"}


def test_substring_transform_open_ended_when_no_end():
    node = _transform_node(op="substring", field="book", output_field="suffix", start=6)
    status, fields = workflow_engine._apply_transform(node, {"book": "HKFXO_052"})
    assert fields == {"suffix": "052"}


def test_split_transform_picks_segment_by_index():
    node = _transform_node(op="split", field="book", output_field="suffix", delimiter="_", index=1)
    status, fields = workflow_engine._apply_transform(node, {"book": "HKFXO_052"})
    assert fields == {"suffix": "052"}


def test_split_transform_out_of_range_index_yields_none_not_error():
    node = _transform_node(op="split", field="book", output_field="suffix", delimiter="_", index=5)
    status, fields = workflow_engine._apply_transform(node, {"book": "HKFXO_052"})
    assert status == "ok" and fields == {"suffix": None}


def test_replace_transform():
    node = _transform_node(op="replace", field="book", output_field="book", find="_", replace_with="-")
    status, fields = workflow_engine._apply_transform(node, {"book": "HKFXO_052"})
    assert fields == {"book": "HKFXO-052"}


def test_round_transform_precision_falls_back_when_blank():
    node = _transform_node(op="round", field="pct", output_field="pct", precision="")
    status, fields = workflow_engine._apply_transform(node, {"pct": 2.34567})
    assert status == "ok" and fields == {"pct": 2.35}


def test_value_map_transform_first_matching_rule_wins():
    node = _transform_node(op="value_map", field="region_desc", output_field="region_code", rules=[
        {"contains": "LONDON", "value": "LN"},
        {"contains": "JAPAN", "value": "JP"},
    ], default="UNKNOWN")
    status, fields = workflow_engine._apply_transform(node, {"region_desc": "London (LN) Branch"})
    assert status == "ok" and fields == {"region_code": "LN"}


def test_value_map_transform_falls_back_to_default_when_no_rule_matches():
    node = _transform_node(op="value_map", field="region_desc", output_field="region_code", rules=[
        {"contains": "LONDON", "value": "LN"},
    ], default="UNKNOWN")
    status, fields = workflow_engine._apply_transform(node, {"region_desc": "Sydney office"})
    assert status == "ok" and fields == {"region_code": "UNKNOWN"}


def test_value_map_transform_without_default_returns_original_value():
    node = _transform_node(op="value_map", field="region_desc", output_field="region_code", rules=[
        {"contains": "LONDON", "value": "LN"},
    ])
    status, fields = workflow_engine._apply_transform(node, {"region_desc": "Sydney office"})
    assert status == "ok" and fields == {"region_code": "Sydney office"}


# --------------------------------------------------------------------------
# models — IDENTIFIER field type gets starts_with/ends_with (e.g. a trade
# ID or book code prefix/suffix check), not just exact/IN matching
# --------------------------------------------------------------------------

def test_identifier_field_type_offers_starts_with_and_ends_with():
    ops = OPERATORS_BY_TYPE[FieldType.IDENTIFIER]
    assert Operator.STARTS_WITH in ops
    assert Operator.ENDS_WITH in ops


def test_starts_with_and_ends_with_evaluate_correctly_on_an_identifier_field():
    record = {"book": "HKFXO_052"}

    starts = Condition(field="book", operator=Operator.STARTS_WITH,
                        value=ValueRef(type="static", value="HKFXO"))
    assert condition_engine.eval_condition(starts, record).result is True

    ends = Condition(field="book", operator=Operator.ENDS_WITH,
                      value=ValueRef(type="static", value="_052"))
    assert condition_engine.eval_condition(ends, record).result is True

    no_match = Condition(field="book", operator=Operator.STARTS_WITH,
                          value=ValueRef(type="static", value="LDNIR"))
    assert condition_engine.eval_condition(no_match, record).result is False


# --------------------------------------------------------------------------
# workflow_engine — parse_date transform (normalizes to canonical YYYY-MM-DD
# so a derived/cleaned-up date field becomes comparable via BEFORE/AFTER/ON)
# --------------------------------------------------------------------------

def test_parse_date_transform_explicit_mdy_format():
    node = _transform_node(op="parse_date", field="trade_date_us", output_field="trade_date",
                            input_format="mdy")
    status, fields = workflow_engine._apply_transform(node, {"trade_date_us": "01/15/2026"})
    assert status == "ok" and fields == {"trade_date": "2026-01-15"}


def test_parse_date_transform_dmy_dash_format():
    node = _transform_node(op="parse_date", field="trade_date_eu", output_field="trade_date",
                            input_format="dmy_dash")
    status, fields = workflow_engine._apply_transform(node, {"trade_date_eu": "15-01-2026"})
    assert status == "ok" and fields == {"trade_date": "2026-01-15"}


def test_parse_date_transform_day_month_name_year_format():
    node = _transform_node(op="parse_date", field="trade_date", output_field="trade_date_iso",
                            input_format="d_mon_y")
    status, fields = workflow_engine._apply_transform(node, {"trade_date": "15-Jan-2026"})
    assert status == "ok" and fields == {"trade_date_iso": "2026-01-15"}


def test_parse_date_transform_epoch_seconds():
    node = _transform_node(op="parse_date", field="ts", output_field="trade_date",
                            input_format="epoch_seconds")
    status, fields = workflow_engine._apply_transform(node, {"ts": 1768435200})  # 2026-01-15T00:00:00Z
    assert status == "ok" and fields == {"trade_date": "2026-01-15"}


def test_parse_date_transform_epoch_millis():
    node = _transform_node(op="parse_date", field="ts", output_field="trade_date",
                            input_format="epoch_millis")
    status, fields = workflow_engine._apply_transform(node, {"ts": 1768435200000})
    assert status == "ok" and fields == {"trade_date": "2026-01-15"}


def test_parse_date_transform_custom_pattern():
    node = _transform_node(op="parse_date", field="trade_date", output_field="trade_date_iso",
                            input_format="custom", custom_pattern="%d.%m.%Y")
    status, fields = workflow_engine._apply_transform(node, {"trade_date": "15.01.2026"})
    assert status == "ok" and fields == {"trade_date_iso": "2026-01-15"}


def test_parse_date_transform_unparseable_value_yields_error_status():
    node = _transform_node(op="parse_date", field="trade_date_us", output_field="trade_date",
                            input_format="mdy")
    status, fields = workflow_engine._apply_transform(node, {"trade_date_us": "not-a-date"})
    assert status == "error" and fields == {}


def test_parse_date_transform_wrong_format_selected_yields_error_status():
    # "15/01/2026" doesn't fit %m/%d/%Y (no month 15) — must fail loudly,
    # never silently guess a different format.
    node = _transform_node(op="parse_date", field="trade_date", output_field="trade_date_iso",
                            input_format="mdy")
    status, fields = workflow_engine._apply_transform(node, {"trade_date": "15/01/2026"})
    assert status == "error" and fields == {}


def test_parse_date_transform_feeds_before_after_comparison_end_to_end():
    """A date normalized by parse_date is immediately usable by
    condition_engine's BEFORE/AFTER/ON — the concrete end-to-end proof
    that comparing two (now-normalized) date fields works."""
    node_a = _transform_node(op="parse_date", field="date_a_us", output_field="date_a", input_format="mdy")
    node_b = _transform_node(op="parse_date", field="date_b_us", output_field="date_b", input_format="mdy")
    record = {"date_a_us": "01/15/2026", "date_b_us": "02/20/2026"}
    _, fields_a = workflow_engine._apply_transform(node_a, record)
    _, fields_b = workflow_engine._apply_transform(node_b, record)
    record.update(fields_a)
    record.update(fields_b)

    cond = Condition(field="date_a", operator=Operator.BEFORE,
                      value=ValueRef(type="column", name="date_b"))
    assert condition_engine.eval_condition(cond, record).result is True

    cond_after = Condition(field="date_b", operator=Operator.AFTER,
                            value=ValueRef(type="column", name="date_a"))
    assert condition_engine.eval_condition(cond_after, record).result is True


def test_date_field_vs_field_comparison_already_works_on_raw_untouched_columns():
    """Locks in today's already-working behavior: two raw ISO date columns
    (no TRANSFORM needed) compare correctly via BEFORE/AFTER/ON with the
    other side as a column ValueRef, not just a static literal."""
    record = {"settle_date": "2026-01-10", "trade_date": "2026-01-05"}

    before = Condition(field="trade_date", operator=Operator.BEFORE,
                        value=ValueRef(type="column", name="settle_date"))
    assert condition_engine.eval_condition(before, record).result is True

    after = Condition(field="settle_date", operator=Operator.AFTER,
                       value=ValueRef(type="column", name="trade_date"))
    assert condition_engine.eval_condition(after, record).result is True

    on = Condition(field="trade_date", operator=Operator.ON,
                    value=ValueRef(type="column", name="trade_date"))
    assert condition_engine.eval_condition(on, record).result is True


# --------------------------------------------------------------------------
# workflow_engine — date_shift transform (calendar-month/day/week/year
# arithmetic on a date field), composed with before/after to implement
# threshold rules like "more than one month before COB date"
# --------------------------------------------------------------------------

def test_date_shift_transform_months_uses_calendar_months_not_a_fixed_day_count():
    node = _transform_node(op="date_shift", field="cob_date", output_field="shifted", unit="months", amount=-1)
    status, fields = workflow_engine._apply_transform(node, {"cob_date": "2026-03-15"})
    assert status == "ok" and fields == {"shifted": "2026-02-15"}


def test_date_shift_transform_months_clamps_at_a_shorter_target_month():
    node = _transform_node(op="date_shift", field="cob_date", output_field="shifted", unit="months", amount=-1)
    status, fields = workflow_engine._apply_transform(node, {"cob_date": "2026-03-31"})
    assert status == "ok" and fields == {"shifted": "2026-02-28"}


def test_date_shift_transform_years_clamps_feb_29_in_a_non_leap_target_year():
    node = _transform_node(op="date_shift", field="d", output_field="shifted", unit="years", amount=1)
    status, fields = workflow_engine._apply_transform(node, {"d": "2024-02-29"})
    assert status == "ok" and fields == {"shifted": "2025-02-28"}


def test_date_shift_transform_days_and_weeks():
    node_days = _transform_node(op="date_shift", field="d", output_field="shifted", unit="days", amount=-30)
    _, fields_days = workflow_engine._apply_transform(node_days, {"d": "2026-03-15"})
    assert fields_days == {"shifted": "2026-02-13"}

    node_weeks = _transform_node(op="date_shift", field="d", output_field="shifted", unit="weeks", amount=2)
    _, fields_weeks = workflow_engine._apply_transform(node_weeks, {"d": "2026-03-15"})
    assert fields_weeks == {"shifted": "2026-03-29"}


def test_date_shift_transform_rejects_an_unparseable_input_date():
    node = _transform_node(op="date_shift", field="d", output_field="shifted", unit="months", amount=-1)
    status, fields = workflow_engine._apply_transform(node, {"d": "not-a-date"})
    assert status == "error" and fields == {}


def test_long_backdated_deal_rule_end_to_end_shift_then_before():
    """The reported real-world rule: 'if trade date is more than one
    month before COB date, classify as Long Backdated Deal.' Built as
    TRANSFORM(date_shift COB -1 month) -> CONDITION(trade_date before
    shifted) -> OUTCOME, run through the full engine."""
    workflow = Workflow(nodes=[
        WorkflowNode(id="t", type=NodeType.TRANSFORM, transform={
            "field": "cob_date", "op": "date_shift", "output_field": "cob_minus_1mo",
            "unit": "months", "amount": -1}),
        WorkflowNode(id="c", type=NodeType.CONDITION, condition=ConditionGroup(operator="AND", children=[
            Condition(field="trade_date", operator=Operator.BEFORE,
                      value=ValueRef(type="column", name="cob_minus_1mo"))])),
        WorkflowNode(id="out", type=NodeType.OUTCOME, outcomes=[
            OutcomeAction(field="Reason", value=ValueRef(type="static", value="Long Backdated Deal"))]),
    ], edges=[WorkflowEdge(source="t", target="c"), WorkflowEdge(source="c", target="out")])

    rows = [
        {"id": "well_over", "trade_date": "2026-01-10", "cob_date": "2026-03-15"},   # > 1mo before -> flagged
        {"id": "within_1mo", "trade_date": "2026-02-20", "cob_date": "2026-03-15"},  # < 1mo before -> not flagged
        {"id": "exact_boundary", "trade_date": "2026-02-15", "cob_date": "2026-03-15"},  # == 1mo before -> NOT flagged (strict "more than")
        {"id": "1_day_over", "trade_date": "2026-02-14", "cob_date": "2026-03-15"},  # 1 day more than 1mo before -> flagged
    ]
    results, _, _ = workflow_engine.run_workflow(workflow, rows, reference_store.reference_loader, record_id_field="id")
    by_id = {r.record_id: r for r in results}
    assert by_id["well_over"].matched and by_id["well_over"].outcome["Reason"] == "Long Backdated Deal"
    assert not by_id["within_1mo"].matched
    assert not by_id["exact_boundary"].matched
    assert by_id["1_day_over"].matched and by_id["1_day_over"].outcome["Reason"] == "Long Backdated Deal"


def test_node_outputs_tags_date_shift_as_part_of_field_availability():
    node = WorkflowNode(id="t", type=NodeType.TRANSFORM, transform={
        "field": "cob_date", "op": "date_shift", "output_field": "cob_minus_1mo", "unit": "months", "amount": -1})
    assert workflow_engine.node_outputs(node) == ["cob_minus_1mo"]


# --------------------------------------------------------------------------
# normalize_tenor transform — a plain single-value op (transform_ops.py),
# so it's reachable from a TRANSFORM node, a LOOKUP field mapping, AND a
# LOOKUP join key's own transform (unlike concat/coalesce, which had to be
# special-cased in workflow_engine._apply_single_transform).
# --------------------------------------------------------------------------

def test_normalize_tenor_numeric_day_count_to_short_code():
    node = _transform_node(op="normalize_tenor", field="tenor_days", output_field="tenor")
    assert workflow_engine._apply_transform(node, {"tenor_days": 30})[1] == {"tenor": "1M"}
    assert workflow_engine._apply_transform(node, {"tenor_days": 365})[1] == {"tenor": "1Y"}
    assert workflow_engine._apply_transform(node, {"tenor_days": 90})[1] == {"tenor": "3M"}
    assert workflow_engine._apply_transform(node, {"tenor_days": 10})[1] == {"tenor": "10D"}


def test_normalize_tenor_alias_strings_including_mixed_components():
    node = _transform_node(op="normalize_tenor", field="tenor_raw", output_field="tenor")
    assert workflow_engine._apply_transform(node, {"tenor_raw": "1WK"})[1] == {"tenor": "1W"}
    assert workflow_engine._apply_transform(node, {"tenor_raw": "18M"})[1] == {"tenor": "18M"}
    # 3Y6M = 3*365 + 6*30 = 1275 days exactly under this deliberately simple
    # ×365/×30 convention — not an exact Y/M/W multiple, so it falls back to
    # raw days (a documented divergence from a 365.25-day-year convention,
    # which would instead land on ~1,277.5 days).
    assert workflow_engine._apply_transform(node, {"tenor_raw": "3Y6M"})[1] == {"tenor": "1275D"}


def test_normalize_tenor_special_codes_and_overridable_spt_snx_lag():
    node = _transform_node(op="normalize_tenor", field="tenor_raw", output_field="tenor")
    assert workflow_engine._apply_transform(node, {"tenor_raw": "TDY"})[1] == {"tenor": "0D"}
    assert workflow_engine._apply_transform(node, {"tenor_raw": "TOM"})[1] == {"tenor": "1D"}
    assert workflow_engine._apply_transform(node, {"tenor_raw": "O/N"})[1] == {"tenor": "1D"}
    assert workflow_engine._apply_transform(node, {"tenor_raw": "SPT"})[1] == {"tenor": "2D"}
    assert workflow_engine._apply_transform(node, {"tenor_raw": "SNX"})[1] == {"tenor": "3D"}

    custom_node = _transform_node(op="normalize_tenor", field="tenor_raw", output_field="tenor",
                                   spt_days=5, snx_days=4)
    assert workflow_engine._apply_transform(custom_node, {"tenor_raw": "SPT"})[1] == {"tenor": "5D"}
    assert workflow_engine._apply_transform(custom_node, {"tenor_raw": "SNX"})[1] == {"tenor": "4D"}


def test_normalize_tenor_unparseable_value_yields_error_status():
    node = _transform_node(op="normalize_tenor", field="tenor_raw", output_field="tenor")
    status, fields = workflow_engine._apply_transform(node, {"tenor_raw": "GARBAGE"})
    assert status == "error" and fields == {}


def test_normalize_tenor_as_a_join_key_transform_matches_numeric_to_short_code():
    # The actual motivating case: the dataset's Tenor is a numeric day
    # count, the reference file's Tenor column is already a normalized
    # short code — normalize_tenor on the join key's own transform (not a
    # separate upstream TRANSFORM node) makes them match directly, applied
    # symmetrically to both sides by lookup_engine._key_tuple().
    ref_rows = [{"Tenor": "1M", "Rate": 1.55}, {"Tenor": "3M", "Rate": 2.35}]
    cfg = _cfg(join_keys=[{"source": "tenor_days", "reference": "Tenor", "transform": {"op": "normalize_tenor"}}],
               fields=[LookupFieldMap(source_column="Rate", output_field="Rate")])
    idx = lookup_engine.build_index(ref_rows, cfg)
    out = lookup_engine.apply_lookup({"tenor_days": 30}, idx)
    assert out.status == "matched" and out.fields_added["Rate"] == 1.55


_PNL_THRESHOLD_BLOB = (
    "SALES_MGN_BPS:0.5|SALES_MGN:50000|BENCHMARK_WIDENING:0.05|"
    "SALES_MGN_INT_RATE_RATIO:0.5|PL_NOTIONAL_RATIO:0.0001|BENCHMARK_DEVIATION:0.05|PL:50000"
)


def test_extract_kv_finds_the_key_regardless_of_position():
    node = _transform_node(op="extract_kv", field="blob", output_field="deviation", key="BENCHMARK_DEVIATION")
    status, fields = workflow_engine._apply_transform(node, {"blob": _PNL_THRESHOLD_BLOB})
    assert status == "ok" and fields == {"deviation": "0.05"}

    # First pair in the string, not just a middle one.
    node2 = _transform_node(op="extract_kv", field="blob", output_field="bps", key="SALES_MGN_BPS")
    status2, fields2 = workflow_engine._apply_transform(node2, {"blob": _PNL_THRESHOLD_BLOB})
    assert fields2 == {"bps": "0.5"}

    # Last pair in the string.
    node3 = _transform_node(op="extract_kv", field="blob", output_field="pl", key="PL")
    status3, fields3 = workflow_engine._apply_transform(node3, {"blob": _PNL_THRESHOLD_BLOB})
    assert fields3 == {"pl": "50000"}


def test_extract_kv_missing_key_yields_null_not_an_error():
    node = _transform_node(op="extract_kv", field="blob", output_field="missing", key="NOT_A_REAL_KEY")
    status, fields = workflow_engine._apply_transform(node, {"blob": _PNL_THRESHOLD_BLOB})
    assert status == "ok" and fields == {"missing": None}


def test_extract_kv_custom_delimiters():
    node = _transform_node(op="extract_kv", field="blob", output_field="x", key="A",
                            pair_delimiter=";", kv_delimiter="=")
    status, fields = workflow_engine._apply_transform(node, {"blob": "A=1;B=2;C=3"})
    assert status == "ok" and fields == {"x": "1"}


def test_extract_kv_skips_malformed_pair_without_failing_the_rest():
    node = _transform_node(op="extract_kv", field="blob", output_field="x", key="B")
    status, fields = workflow_engine._apply_transform(node, {"blob": "garbage-no-colon|B:2"})
    assert status == "ok" and fields == {"x": "2"}


def test_extract_kv_requires_a_key_configured():
    node = _transform_node(op="extract_kv", field="blob", output_field="x")
    status, fields = workflow_engine._apply_transform(node, {"blob": _PNL_THRESHOLD_BLOB})
    assert status == "error"


def test_extract_kv_chained_with_cast_numeric_end_to_end_via_run_workflow():
    wf = Workflow(
        nodes=[
            WorkflowNode(id="in", type=NodeType.INPUT),
            WorkflowNode(id="tx", type=NodeType.TRANSFORM, transform={"transforms": [
                {"field": "omrctradePnlthreshold", "op": "extract_kv", "output_field": "deviation_threshold",
                 "key": "BENCHMARK_DEVIATION"},
                {"field": "deviation_threshold", "op": "cast_numeric", "output_field": "deviation_threshold"},
            ]}),
        ],
        edges=[WorkflowEdge(source="in", target="tx")],
    )
    results, _, summary = workflow_engine.run_workflow(
        wf, [{"trade_id": 1, "omrctradePnlthreshold": _PNL_THRESHOLD_BLOB}],
        reference_store.reference_loader, record_id_field="trade_id",
    )
    assert summary.matched == 1
    assert results[0].final_record["deviation_threshold"] == 0.05
    assert isinstance(results[0].final_record["deviation_threshold"], float)


def test_parse_date_transform_tolerates_trailing_time_component():
    """A "date" column that's really a midnight timestamp in the source
    system (e.g. "15-01-2026 00:00:00" against a date-only DD-MM-YYYY
    pattern, or an ISO "...T00:00:00Z" suffix) still parses — stripping
    a trailing time-of-day doesn't change the date's meaning, unlike
    guessing between two date orderings, so this is safe to do without a
    format option for it."""
    node = _transform_node(op="parse_date", field="trade_date", output_field="trade_date_iso",
                            input_format="dmy_dash")
    status, fields = workflow_engine._apply_transform(node, {"trade_date": "15-01-2026 00:00:00"})
    assert status == "ok" and fields == {"trade_date_iso": "2026-01-15"}

    node2 = _transform_node(op="parse_date", field="trade_date", output_field="trade_date_iso",
                             input_format="dmy_dash")
    status2, fields2 = workflow_engine._apply_transform(node2, {"trade_date": "15-01-2026T00:00:00Z"})
    assert status2 == "ok" and fields2 == {"trade_date_iso": "2026-01-15"}


def test_parse_date_transform_still_errors_when_the_date_itself_is_wrong_shape():
    # No trailing time component to strip — a genuine format mismatch must
    # still fail loudly, not be silently masked by the new leniency.
    node = _transform_node(op="parse_date", field="trade_date", output_field="trade_date_iso",
                            input_format="dmy_dash")
    status, fields = workflow_engine._apply_transform(node, {"trade_date": "2026-01-15"})
    assert status == "error" and fields == {}


# --------------------------------------------------------------------------
# workflow_engine — TRANSFORM failure visibility in the dry-run trail
# (a parse/cast failure used to leave the trail's `detail` blank, so an
# admin only ever learned "the field is missing" from a node two steps
# downstream, with no clue why — _apply_transform_detailed() now reports
# the actual reason)
# --------------------------------------------------------------------------

def test_apply_transform_detailed_reports_the_failure_reason():
    node = _transform_node(op="parse_date", field="trade_date", output_field="trade_date_iso",
                            input_format="mdy")
    status, fields, detail = workflow_engine._apply_transform_detailed(
        node, {"trade_date": "not-a-date"})
    assert status == "error"
    assert fields == {}
    assert "trade_date_iso" in detail and "parse_date" in detail and "trade_date" in detail


def test_apply_transform_detailed_reports_each_failed_entry_in_a_multi_transform():
    node = _transform_node(transforms=[
        {"op": "cast_numeric", "field": "junk", "output_field": "a"},
        {"op": "trim", "field": "book", "output_field": "b"},
    ])
    status, fields, detail = workflow_engine._apply_transform_detailed(
        node, {"junk": "not-a-number", "book": "  HKFXO_052  "})
    assert status == "ok"  # one bad entry still doesn't block the rest
    assert fields == {"b": "HKFXO_052"}
    assert "a" in detail and "cast_numeric" in detail


def test_apply_transform_detailed_is_quiet_on_success():
    node = _transform_node(op="trim", field="book", output_field="book")
    status, fields, detail = workflow_engine._apply_transform_detailed(node, {"book": "  HKFXO_052  "})
    assert status == "ok" and fields == {"book": "HKFXO_052"} and detail == ""


def test_run_workflow_trail_surfaces_the_parse_date_failure_reason():
    """End-to-end: a dry run through run_workflow() puts the real failure
    reason in the TRANSFORM trail step's detail, not a blank string."""
    workflow = Workflow(nodes=[
        WorkflowNode(id="t", type=NodeType.TRANSFORM, transform={
            "field": "trade_date", "op": "parse_date", "output_field": "trade_date_iso",
            "input_format": "mdy"}),
    ])
    results, _, _ = workflow_engine.run_workflow(workflow, [{"trade_date": "not-a-date"}],
                                                  reference_store.reference_loader)
    trail = results[0].trail
    transform_step = next(s for s in trail if s.node_type == NodeType.TRANSFORM)
    assert transform_step.status == "error"
    assert "trade_date" in transform_step.detail and "parse_date" in transform_step.detail


# --------------------------------------------------------------------------
# workflow_engine — node_outputs() must see a multi-column TRANSFORM's
# fields (the original reported bug: validation flagged a field "not
# available at this stage" even though a TRANSFORM upstream produces it,
# because node_outputs() only ever read the legacy single-entry shape)
# --------------------------------------------------------------------------

def test_node_outputs_reports_every_field_of_a_multi_column_transform():
    node = WorkflowNode(id="t", type=NodeType.TRANSFORM, transform={"transforms": [
        {"field": "a_raw", "op": "cast_numeric", "output_field": "a_numeric"},
        {"field": "b_raw", "op": "cast_numeric", "output_field": "b_numeric"},
    ]})
    assert set(workflow_engine.node_outputs(node)) == {"a_numeric", "b_numeric"}


def test_fields_before_node_sees_a_multi_column_transforms_output():
    wf = Workflow(nodes=[
        WorkflowNode(id="in", type=NodeType.INPUT),
        WorkflowNode(id="t", type=NodeType.TRANSFORM, transform={"transforms": [
            {"field": "start_date_raw", "op": "parse_date", "output_field": "start_date_parsed",
             "input_format": "mdy"},
        ]}),
        _cond_node("c", "start_date_parsed", Operator.IS_NOT_NULL, None),
    ], edges=[WorkflowEdge(source="in", target="t"), WorkflowEdge(source="t", target="c")])
    available = workflow_engine.fields_before_node(wf, "c", [])
    assert "start_date_parsed" in available


def test_validate_workflow_accepts_a_condition_fed_by_a_multi_column_transform():
    """End-to-end regression for the reported bug: publishing a rule whose
    CONDITION reads a multi-column TRANSFORM's output must not raise
    'field not available at this stage'."""
    rule = _rule(rule_id="RMCT", name="RMCT", required_columns=["start_date_raw"], workflow=Workflow(
        nodes=[
            WorkflowNode(id="in", type=NodeType.INPUT),
            WorkflowNode(id="t", type=NodeType.TRANSFORM, transform={"transforms": [
                {"field": "start_date_raw", "op": "parse_date", "output_field": "start_date_parsed",
                 "input_format": "mdy"},
            ]}),
            _cond_node("c", "start_date_parsed", Operator.IS_NOT_NULL, None),
            _outcome_node("out"),
        ],
        edges=[WorkflowEdge(source="in", target="t"), WorkflowEdge(source="t", target="c"),
               WorkflowEdge(source="c", target="out")],
    ))
    result = validation_service.validate_workflow(rule, {"start_date_raw": FieldType.STRING})
    assert result.ok, result.errors


# --------------------------------------------------------------------------
# workflow_engine — branching CONDITION nodes (matched / not_matched edges)
# --------------------------------------------------------------------------

def _cond_node(id_, field, op, value):
    kwargs = {} if value is None else {"value": ValueRef(type="static", value=value)}
    return WorkflowNode(id=id_, type=NodeType.CONDITION, condition=ConditionGroup(
        operator="AND", children=[Condition(field=field, operator=op, **kwargs)]))


def _outcome_node(id_, field="Alert", value=True):
    return WorkflowNode(id=id_, type=NodeType.OUTCOME,
                         outcomes=[OutcomeAction(field=field, value=ValueRef(type="static", value=value))])


def test_branching_if_elif_else_reaches_the_right_outcome():
    """Two CONDITIONs chained via not_matched edges — an if/elif/else
    inside ONE workflow."""
    wf = Workflow(nodes=[
        WorkflowNode(id="in", type=NodeType.INPUT),
        _cond_node("a", "amount", Operator.GT, 1000),
        _cond_node("b", "amount", Operator.GT, 100),
        _outcome_node("out_high", "Reason", "HIGH"),
        _outcome_node("out_mid", "Reason", "MID"),
    ], edges=[
        WorkflowEdge(source="in", target="a"),
        WorkflowEdge(source="a", target="out_high", branch="matched"),
        WorkflowEdge(source="a", target="b", branch="not_matched"),
        WorkflowEdge(source="b", target="out_mid", branch="matched"),
        # b's not_matched is deliberately left unwired — falls through to
        # "no match", today's exact pre-branching behavior.
    ])
    results, _, _ = workflow_engine.run_workflow(
        wf, [{"amount": 5000}, {"amount": 500}, {"amount": 5}], reference_store.reference_loader,
        record_id_field=None)
    by_id = {r.record_id: r for r in results}
    assert by_id[0].matched and by_id[0].outcome["Reason"] == "HIGH"
    assert by_id[1].matched and by_id[1].outcome["Reason"] == "MID"
    assert not by_id[2].matched


def test_branching_condition_with_no_not_matched_edge_is_a_full_stop_like_today():
    """Zero regression pin: a CONDITION with NO not_matched wiring behaves
    exactly like every pre-branching workflow — fail = no match, full
    stop, nothing downstream runs."""
    wf = Workflow(nodes=[
        WorkflowNode(id="in", type=NodeType.INPUT),
        _cond_node("a", "amount", Operator.GT, 1000),
        WorkflowNode(id="calc_after", type=NodeType.CALCULATE,
                     calculate=DeriveSpec(output_field="never_set", formula={"kind": "constant", "value": 1})),
        _outcome_node("out"),
    ], edges=[
        WorkflowEdge(source="in", target="a"),
        WorkflowEdge(source="a", target="calc_after"),   # unconditional/legacy — only taken if a matches
        WorkflowEdge(source="calc_after", target="out"),
    ])
    results, _, _ = workflow_engine.run_workflow(wf, [{"amount": 5}], reference_store.reference_loader)
    assert not results[0].matched
    assert "never_set" not in results[0].final_record  # calc_after never ran — liveness stopped it


def test_branching_shared_upstream_transform_runs_once_for_both_downstream_conditions():
    """Fan-out: one TRANSFORM feeds two downstream CONDITION checks via
    ordinary (non-branching) edges — must run exactly once, and both
    branches must see its output."""
    wf = Workflow(nodes=[
        WorkflowNode(id="in", type=NodeType.INPUT),
        WorkflowNode(id="tf", type=NodeType.TRANSFORM, transform={
            "field": "raw", "op": "cast_numeric", "output_field": "amount"}),
        _cond_node("a", "amount", Operator.GT, 1000),
        _cond_node("b", "amount", Operator.GT, 1),
        _outcome_node("out_a", "Reason", "A"),
        _outcome_node("out_b", "Reason", "B"),
    ], edges=[
        WorkflowEdge(source="in", target="tf"),
        WorkflowEdge(source="tf", target="a"),
        WorkflowEdge(source="tf", target="b"),
        WorkflowEdge(source="a", target="out_a", branch="matched"),
        WorkflowEdge(source="b", target="out_b", branch="matched"),
    ])
    results, _, _ = workflow_engine.run_workflow(wf, [{"raw": "5000"}], reference_store.reference_loader)
    tf_steps = [s for s in results[0].trail if s.node_id == "tf"]
    assert len(tf_steps) == 1
    assert results[0].final_record["amount"] == 5000.0


def test_fields_before_node_scopes_availability_to_the_real_branch_not_a_sibling():
    """A field produced only on branch A's TRANSFORM must NOT be reported
    available to branch B's CONDITION, even though a flat/arbitrary topo
    order could place A's TRANSFORM earlier."""
    wf = Workflow(nodes=[
        WorkflowNode(id="in", type=NodeType.INPUT),
        _cond_node("gate", "x", Operator.EQ, 1),
        WorkflowNode(id="tf_a", type=NodeType.TRANSFORM, transform={
            "field": "x", "op": "trim", "output_field": "only_on_branch_a"}),
        _cond_node("cond_b", "only_on_branch_a", Operator.EQ, "1"),
    ], edges=[
        WorkflowEdge(source="in", target="gate"),
        WorkflowEdge(source="gate", target="tf_a", branch="matched"),
        WorkflowEdge(source="gate", target="cond_b", branch="not_matched"),
    ])
    available = workflow_engine.fields_before_node(wf, "cond_b", ["x"])
    assert "only_on_branch_a" not in available


def test_dry_run_trail_only_contains_the_taken_branch_not_the_whole_workflow():
    wf = Workflow(nodes=[
        WorkflowNode(id="in", type=NodeType.INPUT),
        _cond_node("a", "amount", Operator.GT, 1000),
        WorkflowNode(id="untaken_calc", type=NodeType.CALCULATE,
                     calculate=DeriveSpec(output_field="x", formula={"kind": "constant", "value": 1})),
        _outcome_node("out_low", "Reason", "LOW"),
    ], edges=[
        WorkflowEdge(source="in", target="a"),
        WorkflowEdge(source="a", target="untaken_calc", branch="matched"),
        WorkflowEdge(source="a", target="out_low", branch="not_matched"),
    ])
    results, _, _ = workflow_engine.run_workflow(wf, [{"amount": 5}], reference_store.reference_loader)
    visited_ids = {s.node_id for s in results[0].trail}
    assert "untaken_calc" not in visited_ids
    assert results[0].matched and results[0].outcome["Reason"] == "LOW"


def test_branching_cycle_via_not_matched_edge_is_still_caught_as_circular():
    """A careless not_matched edge wired back to an earlier node must
    still trip validate_workflow's existing circular-dependency check."""
    rule = _rule(rule_id="RCYC", name="RCYC", required_columns=["x"], workflow=Workflow(
        nodes=[WorkflowNode(id="in", type=NodeType.INPUT), _cond_node("a", "x", Operator.EQ, 1),
               _cond_node("b", "x", Operator.EQ, 2)],
        edges=[WorkflowEdge(source="in", target="a"),
               WorkflowEdge(source="a", target="b", branch="not_matched"),
               WorkflowEdge(source="b", target="a", branch="not_matched")],
    ))
    result = validation_service.validate_workflow(rule, {"x": FieldType.STRING})
    assert not result.ok and any("circular" in e for e in result.errors)


def test_workflow_edge_rejects_an_invalid_branch_value():
    with pytest.raises(ValidationError):
        WorkflowEdge(source="a", target="b", branch="bogus")


def test_validate_workflow_flags_a_branch_tag_on_a_non_gate_source():
    rule = _rule(rule_id="RBAD", name="RBAD", required_columns=["x"], workflow=Workflow(
        nodes=[WorkflowNode(id="in", type=NodeType.INPUT),
               WorkflowNode(id="t", type=NodeType.TRANSFORM,
                            transform={"field": "x", "op": "trim", "output_field": "x2"}),
               _outcome_node("out")],
        edges=[WorkflowEdge(source="in", target="t"),
               WorkflowEdge(source="t", target="out", branch="not_matched")],
    ))
    result = validation_service.validate_workflow(rule, {"x": FieldType.STRING})
    assert not result.ok
    assert any("branch=" in e and "transform" in e for e in result.errors)


def test_validate_workflow_warns_on_self_group_lookup_with_upstream_gate():
    rule = _rule(rule_id="RSGW", name="RSGW", required_columns=["ccy"], workflow=Workflow(
        nodes=[
            WorkflowNode(id="in", type=NodeType.INPUT),
            _cond_node("gate", "ccy", Operator.EQ, "USD"),
            WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=LookupConfig(
                lookup_type=LookupType.SELF_GROUP, group_by_field="ccy",
                fields=[LookupFieldMap(source_column="ccy", output_field="grouped_ccy", aggregate="first")],
            )),
        ],
        edges=[WorkflowEdge(source="in", target="gate"),
               WorkflowEdge(source="gate", target="lk", branch="matched")],
    ))
    result = validation_service.validate_workflow(rule, {"ccy": FieldType.STRING})
    assert any("self-group" in w and "upstream" in w for w in result.warnings)


# --------------------------------------------------------------------------
# workflow_engine — multi-column TRANSFORM ({"transforms": [...]})
# --------------------------------------------------------------------------

def test_multi_transform_applies_every_entry():
    node = _transform_node(transforms=[
        {"op": "cast_numeric", "field": "notional_raw", "output_field": "notional_numeric"},
        {"op": "cast_numeric", "field": "count_raw", "output_field": "count_numeric"},
    ])
    status, fields = workflow_engine._apply_transform(node, {"notional_raw": "1,000", "count_raw": "3"})
    assert status == "ok"
    assert fields == {"notional_numeric": 1000.0, "count_numeric": 3.0}


def test_multi_transform_later_entry_sees_earlier_entrys_output():
    node = _transform_node(transforms=[
        {"op": "trim", "field": "book", "output_field": "book_trimmed"},
        {"op": "substring", "field": "book_trimmed", "output_field": "book_prefix", "start": 0, "end": 3},
    ])
    status, fields = workflow_engine._apply_transform(node, {"book": "  HKFXO_052  "})
    assert status == "ok"
    assert fields == {"book_trimmed": "HKFXO_052", "book_prefix": "HKF"}


def test_multi_transform_one_entrys_failure_does_not_block_the_rest():
    node = _transform_node(transforms=[
        {"op": "cast_numeric", "field": "junk", "output_field": "a"},
        {"op": "trim", "field": "book", "output_field": "b"},
    ])
    status, fields = workflow_engine._apply_transform(node, {"junk": "not-a-number", "book": "  HKFXO_052  "})
    assert status == "ok"
    assert fields == {"b": "HKFXO_052"}
    assert "a" not in fields


def test_multi_transform_empty_list_falls_back_to_legacy_single_entry_shape():
    node = _transform_node(transforms=[], op="trim", field="book", output_field="book")
    status, fields = workflow_engine._apply_transform(node, {"book": "  HKFXO_052  "})
    assert status == "ok" and fields == {"book": "HKFXO_052"}


def test_multi_transform_visible_to_upstream_derivation_replay_for_self_group():
    workflow = Workflow(nodes=[
        WorkflowNode(id="t", type=NodeType.TRANSFORM, transform={"transforms": [
            {"op": "cast_numeric", "field": "notional_raw", "output_field": "notional_numeric"},
            {"op": "trim", "field": "ccy", "output_field": "ccy"},
        ]}),
        WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=LookupConfig(
            lookup_type=LookupType.SELF_GROUP, group_by_field="ccy",
            fields=[LookupFieldMap(source_column="notional_numeric", output_field="group_notional",
                                    aggregate="sum")],
        )),
    ])
    rows = [
        {"ccy": " USD ", "notional_raw": "1,000"},
        {"ccy": "USD", "notional_raw": "2,000"},
    ]
    pre_rows = workflow_engine._apply_upstream_derivations(workflow, "lk", rows)
    assert all(r.get("notional_numeric") == float(r["notional_raw"].replace(",", "")) for r in pre_rows)
    assert all(r.get("ccy") == "USD" for r in pre_rows)


# --------------------------------------------------------------------------
# ValueRef.type=="template" — outcome commentary rendering
# --------------------------------------------------------------------------

def test_outcome_template_value_renders_against_record():
    workflow = Workflow(
        nodes=[
            WorkflowNode(id="in", type=NodeType.INPUT),
            WorkflowNode(id="out", type=NodeType.OUTCOME, outcomes=[
                OutcomeAction(field="Commentary", value=ValueRef(type="template", value="Region {region} breached.")),
            ]),
        ],
        edges=[WorkflowEdge(source="in", target="out")],
    )
    records, _, _ = workflow_engine.run_workflow(workflow, [{"region": "EMEA"}], lambda *_: None)
    assert records[0].outcome["Commentary"] == "Region EMEA breached."


# --------------------------------------------------------------------------
# explain_service — business-friendly explanation must reflect template
# outcome values (Reason/Commentary authored via the Outcome tab), not
# render them as the literal string "None"
# --------------------------------------------------------------------------

def test_explanation_renders_template_outcome_values_not_none():
    rule = _rule(
        rule_id="EXPLAIN1", name="Explain template outcome",
        workflow=Workflow(
            nodes=[
                WorkflowNode(id="in", type=NodeType.INPUT),
                WorkflowNode(id="out", type=NodeType.OUTCOME, outcomes=[
                    OutcomeAction(field="Alert", value=ValueRef(type="static", value=True)),
                    OutcomeAction(field="Reason", value=ValueRef(type="template", value="OAR-TEST-001")),
                    OutcomeAction(field="Commentary", value=ValueRef(type="template", value="Region {region} breached.")),
                ]),
            ],
            edges=[WorkflowEdge(source="in", target="out")],
        ),
    )
    text = explain_service.generate_explanation(rule)
    assert "Reason = OAR-TEST-001" in text
    assert "Commentary = Region {region} breached." in text
    assert "None" not in text


def test_explanation_lists_every_column_of_a_multi_transform_node():
    rule = _rule(
        rule_id="EXPLAIN2", name="Explain multi transform",
        workflow=Workflow(
            nodes=[
                WorkflowNode(id="in", type=NodeType.INPUT),
                WorkflowNode(id="t", type=NodeType.TRANSFORM, transform={"transforms": [
                    {"field": "notional_raw", "op": "cast_numeric", "output_field": "notional_numeric"},
                    {"field": "count_raw", "op": "cast_numeric", "output_field": "count_numeric"},
                ]}),
            ],
            edges=[WorkflowEdge(source="in", target="t")],
        ),
    )
    text = explain_service.generate_explanation(rule)
    assert "notional_raw (cast_numeric)" in text
    assert "count_raw (cast_numeric)" in text


# --------------------------------------------------------------------------
# explain_service — generate_summary()/extract_reason_code(): the compact,
# one-line fields GET /rules now returns per rule, replacing the legacy OAR
# Business Rules admin screen's raw JSON Params column.
# --------------------------------------------------------------------------

def _outcome_rule(rule_id: str, reason_value: ValueRef, description: str = "",
                   cond: ConditionGroup = None) -> Rule:
    nodes = [WorkflowNode(id="in", type=NodeType.INPUT)]
    edges = [WorkflowEdge(source="in", target="cond" if cond else "out")]
    if cond:
        nodes.append(WorkflowNode(id="cond", type=NodeType.CONDITION, condition=cond))
        edges.append(WorkflowEdge(source="cond", target="out"))
    nodes.append(WorkflowNode(id="out", type=NodeType.OUTCOME, outcomes=[
        OutcomeAction(field="Alert", value=ValueRef(type="static", value=True)),
        OutcomeAction(field="Reason", value=reason_value),
    ]))
    return _rule(rule_id=rule_id, name=rule_id, description=description,
                 workflow=Workflow(nodes=nodes, edges=edges))


def test_generate_summary_uses_authored_description():
    rule = _outcome_rule("SUM1", ValueRef(type="static", value="OAR-X-001"),
                          description="Flags trades booked at par with a stale reference price.")
    assert explain_service.generate_summary(rule) == "Flags trades booked at par with a stale reference price."


def test_generate_summary_falls_back_when_description_is_a_migration_note():
    cond = ConditionGroup(operator="AND", children=[
        Condition(field="region", operator=Operator.EQ, value=ValueRef(type="static", value="JP")),
    ])
    rule = _outcome_rule("SUM2", ValueRef(type="static", value="OAR-X-002"), cond=cond,
                          description="Migrated from FxoValidator.validate_trade() OAR-FXO-001.")
    summary = explain_service.generate_summary(rule)
    assert "Migrated from" not in summary
    assert "region is JP" in summary
    assert "Reason = OAR-X-002" in summary


def test_generate_summary_includes_every_condition_node_not_just_the_first():
    # Regression: a real production rule (OAR-CASH_BONDS-001, "OOS Product
    # Code") has a broad region FILTER, then a separate, more specific
    # CONDITION on bookname/trade-id prefixes. generate_summary() used to
    # stop at the first condition-bearing node, silently dropping the
    # second — the list showed a summary that looked complete but wasn't.
    region_filter = ConditionGroup(operator="AND", children=[
        Condition(field="region", operator=Operator.EQ, value=ValueRef(type="static", value="HS")),
    ])
    book_condition = ConditionGroup(operator="AND", children=[
        Condition(field="bookname", operator=Operator.EQ, value=ValueRef(type="static", value="398-RBM781")),
    ])
    rule = _rule(rule_id="SUM5", name="SUM5", workflow=Workflow(
        nodes=[
            WorkflowNode(id="in", type=NodeType.INPUT),
            WorkflowNode(id="filt", type=NodeType.FILTER, filter=region_filter),
            WorkflowNode(id="cond", type=NodeType.CONDITION, condition=book_condition),
            WorkflowNode(id="out", type=NodeType.OUTCOME, outcomes=[
                OutcomeAction(field="Reason", value=ValueRef(type="static", value="OAR-BRV-OOS Product Code")),
            ]),
        ],
        edges=[WorkflowEdge(source="in", target="filt"), WorkflowEdge(source="filt", target="cond"),
               WorkflowEdge(source="cond", target="out")],
    ))
    summary = explain_service.generate_summary(rule)
    assert "region is HS" in summary
    assert "bookname is 398-RBM781" in summary


def test_generate_summary_notes_self_group():
    lookup = LookupConfig(
        lookup_type=LookupType.SELF_GROUP, group_by_field="dealref",
        fields=[LookupFieldMap(source_column="pnl", output_field="parent_pnl")],
    )
    cond = ConditionGroup(operator="AND", children=[
        Condition(field="parent_pnl", operator=Operator.GT, value=ValueRef(type="static", value=100)),
    ])
    rule = _rule(rule_id="SUM3", name="SUM3", workflow=Workflow(
        nodes=[
            WorkflowNode(id="in", type=NodeType.INPUT),
            WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=lookup),
            WorkflowNode(id="cond", type=NodeType.CONDITION, condition=cond),
            WorkflowNode(id="out", type=NodeType.OUTCOME, outcomes=[
                OutcomeAction(field="Reason", value=ValueRef(type="static", value="OAR-X-003")),
            ]),
        ],
        edges=[WorkflowEdge(source="in", target="lk"), WorkflowEdge(source="lk", target="cond"),
               WorkflowEdge(source="cond", target="out")],
    ))
    summary = explain_service.generate_summary(rule)
    assert summary.startswith("Grouped by dealref: ")


def test_generate_summary_no_logic_configured():
    rule = _rule(rule_id="SUM4", name="SUM4", workflow=Workflow(
        nodes=[WorkflowNode(id="in", type=NodeType.INPUT)], edges=[],
    ))
    assert explain_service.generate_summary(rule) == "No logic configured yet."


def test_extract_reason_code_static_value():
    rule = _outcome_rule("RC1", ValueRef(type="static", value="OAR-BRV-OOS Product Code"))
    assert explain_service.extract_reason_code(rule) == "OAR-BRV-OOS Product Code"


def test_extract_reason_code_dynamic_value_returns_none():
    rule = _outcome_rule("RC2", ValueRef(type="template", value="OAR-{region}-001"))
    assert explain_service.extract_reason_code(rule) is None


def test_extract_reason_code_fixed_template_text_is_not_dynamic():
    """Regression: the Outcome tab UI (NodeConfigPanel.jsx's setReason())
    always stores Reason as type="template", even when the author never
    typed a {field} placeholder — this is the actual authoring path for
    every UI-built rule (real CASH_BONDS rules hit exactly this: the list
    showed "(dynamic)" for a plainly fixed code like "OAR-BRV-OOS Product
    Code"). A template with no placeholder at all must read as fixed."""
    rule = _outcome_rule("RC4", ValueRef(type="template", value="OAR-BRV-OOS Product Code"))
    assert explain_service.extract_reason_code(rule) == "OAR-BRV-OOS Product Code"


def test_extract_reason_code_escaped_braces_are_not_a_placeholder():
    # str.format_map (what render_template actually uses) treats doubled
    # braces as an escaped literal, not a field reference — the reason
    # code detection must agree, not just naively look for "{" in the text.
    rule = _outcome_rule("RC5", ValueRef(type="template", value="Breach on {{THRESHOLD}} set"))
    assert explain_service.extract_reason_code(rule) == "Breach on {{THRESHOLD}} set"


def test_extract_reason_code_no_outcome_node_returns_none():
    rule = _rule(rule_id="RC3", name="RC3", workflow=Workflow(
        nodes=[WorkflowNode(id="in", type=NodeType.INPUT)], edges=[],
    ))
    assert explain_service.extract_reason_code(rule) is None


# --------------------------------------------------------------------------
# product_engine — on_no_match fail-closed posture + evaluate_record
# (the {product}_validator.py migration contract: legacy validators alert
# a fully-unmatched record rather than silently clearing it)
# --------------------------------------------------------------------------

def test_on_no_match_alert_flags_unmatched_records_with_configured_reason_code():
    product_registry.configure_fail_safe(TEST_PRODUCT, on_no_match="alert",
                                          unmatched_reason_code="TP-UNMATCHED",
                                          disabled_reason_code="TP-DISABLED", actor="admin")
    _pub_rule("PR1", threshold=5.0)
    ds = _dataset([{"id": 1, "deviation": 1.0}])  # does not breach threshold -> no rule matches
    result = product_engine.evaluate_product(TEST_PRODUCT, ds, "tester", record_id_field="id")
    assert result.summary.fail_safe_triggered is False  # rules WERE active — this isn't the empty-ruleset fail-safe
    assert result.records[0].matched is True
    assert result.records[0].outcome == {"Alert": True, "Reason": "TP-UNMATCHED"}


def test_on_no_match_clear_is_the_default_and_leaves_unmatched_silent():
    _pub_rule("PR1", threshold=5.0)
    ds = _dataset([{"id": 1, "deviation": 1.0}])
    result = product_engine.evaluate_product(TEST_PRODUCT, ds, "tester", record_id_field="id")
    assert result.records[0].matched is False
    assert result.records[0].outcome == {}


def test_disabled_reason_code_used_in_fail_safe_result():
    product_registry.configure_fail_safe(TEST_PRODUCT, on_no_match="alert",
                                          unmatched_reason_code="TP-UNMATCHED",
                                          disabled_reason_code="TP-DISABLED", actor="admin")
    _pub_rule("PR1", threshold=5.0)
    product_registry.set_enabled(TEST_PRODUCT, False, "admin")
    ds = _dataset([{"id": 1, "deviation": 9.0}])
    result = product_engine.evaluate_product(TEST_PRODUCT, ds, "tester", record_id_field="id")
    assert result.records[0].outcome["Reason"] == "TP-DISABLED"


def test_evaluate_record_single_trade_matches_a_rule():
    _pub_rule("PR1", threshold=5.0)
    result = product_engine.evaluate_record(TEST_PRODUCT, {"deviation": 9.0}, "tester")
    assert result.matched is True
    assert result.matched_rule_id == "PR1"


def test_evaluate_record_fail_safe_when_product_disabled():
    product_registry.configure_fail_safe(TEST_PRODUCT, on_no_match="clear",
                                          unmatched_reason_code=None, disabled_reason_code="TP-DISABLED",
                                          actor="admin")
    _pub_rule("PR1", threshold=5.0)
    product_registry.set_enabled(TEST_PRODUCT, False, "admin")
    result = product_engine.evaluate_record(TEST_PRODUCT, {"deviation": 9.0}, "tester")
    assert result.matched is True
    assert result.outcome == {"Alert": True, "Reason": "TP-DISABLED"}


def test_evaluate_record_no_match_respects_on_no_match_clear():
    _pub_rule("PR1", threshold=5.0)
    result = product_engine.evaluate_record(TEST_PRODUCT, {"deviation": 1.0}, "tester")
    assert result.matched is False


def _pub_self_group_rule(rule_id: str = "SG1") -> Rule:
    # Mirrors OAR-FXO-004's shape: sum a group's pnl and clear when it's
    # within a threshold broadcast from the group.
    lookup = LookupConfig(
        lookup_type=LookupType.SELF_GROUP, group_by_field="structure_id",
        fields=[
            LookupFieldMap(source_column="pnl", output_field="total_pnl", aggregate="sum"),
            LookupFieldMap(source_column="threshold", output_field="structure_threshold"),
        ],
    )
    rule = _rule(rule_id=rule_id, name=rule_id, priority=100, workflow=Workflow(
        nodes=[
            WorkflowNode(id="in", type=NodeType.INPUT),
            WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=lookup),
            WorkflowNode(id="cond", type=NodeType.CONDITION, condition=ConditionGroup(operator="AND", children=[
                Condition(field="total_pnl", operator=Operator.LTE, value=ValueRef(type="column", name="structure_threshold")),
            ])),
            WorkflowNode(id="out", type=NodeType.OUTCOME, outcomes=[
                OutcomeAction(field="Reason", value=ValueRef(type="static", value=rule_id)),
            ]),
        ],
        edges=[WorkflowEdge(source="in", target="lk"), WorkflowEdge(source="lk", target="cond"),
               WorkflowEdge(source="cond", target="out")],
    ))
    rule_store.upsert_rule(rule, "tester")
    rule.status = RuleStatus.PUBLISHED
    return rule_store.upsert_rule(rule, "tester")


def test_evaluate_record_context_rows_gives_self_group_lookup_sibling_visibility():
    # A lone record is its own entire group — without sibling rows, a
    # self_group LOOKUP's sum would just be that one record's own value,
    # not the whole structure's. `context_rows` is what a per-trade
    # validator wrapper passes to restore group visibility. Alone: 200 <=
    # 250 clears. With a sibling in the same structure: summed 300 > 250
    # breaches, so the rule no longer matches.
    _pub_self_group_rule()
    record = {"structure_id": "S1", "pnl": 200.0, "threshold": 250.0}
    sibling = {"structure_id": "S1", "pnl": 100.0, "threshold": None}

    lone = product_engine.evaluate_record(TEST_PRODUCT, record, "tester")
    assert lone.matched is True and lone.matched_rule_id == "SG1"

    grouped = product_engine.evaluate_record(TEST_PRODUCT, record, "tester", context_rows=[sibling])
    assert grouped.matched is False


def test_evaluate_record_context_rows_only_reflects_the_target_record():
    # `record`'s own result is returned even when siblings are passed in —
    # they're there purely for grouping visibility, not extra output rows.
    _pub_self_group_rule()
    record = {"structure_id": "S1", "pnl": 50.0, "threshold": 250.0}
    # threshold is duplicated across every leg (as in the real data) so the
    # broadcast value doesn't depend on which row is picked as
    # representative — this test is about which record's own result comes
    # back, not the representative-row-selection semantics covered above.
    sibling = {"structure_id": "S1", "pnl": 50.0, "threshold": 250.0}
    result = product_engine.evaluate_record(TEST_PRODUCT, record, "tester", context_rows=[sibling])
    assert result.matched is True and result.matched_rule_id == "SG1"  # 100 summed <= 250


def test_group_key_fields_for_product_discovers_self_group_group_by_field():
    # A generic per-trade validator wrapper needs to know which field(s)
    # to pre-group sibling records by — discovered from the product's own
    # self-group LOOKUP rules rather than hardcoded per product.
    _pub_self_group_rule()
    assert product_engine.group_key_fields_for_product(TEST_PRODUCT) == ["structure_id"]


def test_group_key_fields_for_product_empty_when_no_self_group_rules():
    # A product with only ordinary (non-grouping) rules needs no
    # pre-grouping at all — the wrapper just calls validate_trade with no
    # group_rows for every record.
    _pub_rule("PR1", threshold=5.0)
    assert product_engine.group_key_fields_for_product(TEST_PRODUCT) == []


def test_group_key_fields_for_product_includes_composite_group_by_fields():
    # A self-group LOOKUP using composite grouping (group_by_field +
    # group_by_fields) needs the wrapper to pre-group on EVERY one of
    # those fields, not just the primary one.
    lookup = LookupConfig(
        lookup_type=LookupType.SELF_GROUP, group_by_field="ccy", group_by_fields=["tenor"],
        fields=[LookupFieldMap(source_column="notional", output_field="peer_notional", aggregate="sum")],
    )
    rule = _rule(rule_id="SGCOMPOSITE", name="SGCOMPOSITE", priority=100, workflow=Workflow(
        nodes=[WorkflowNode(id="in", type=NodeType.INPUT), WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=lookup)],
        edges=[WorkflowEdge(source="in", target="lk")],
    ))
    rule_store.upsert_rule(rule, "tester")
    rule.status = RuleStatus.PUBLISHED
    rule_store.upsert_rule(rule, "tester")
    assert product_engine.group_key_fields_for_product(TEST_PRODUCT) == ["ccy", "tenor"]


# --------------------------------------------------------------------------
# rule_usage_service — per-rule hit counts from exception_analysis's
# committed Global Live CSV (GLOBAL_LIVE_CSV_PATH)
# --------------------------------------------------------------------------

def _write_live_csv(tmp_path, rows, header=("RULE_ID", "STATUS", "REASONCODE")):
    path = tmp_path / "global_live.csv"
    lines = [",".join(header)]
    lines += [",".join(row) for row in rows]
    path.write_text("\n".join(lines) + "\n")
    return path


def test_rule_usage_unavailable_when_path_unset(monkeypatch):
    monkeypatch.setattr(get_settings(), "GLOBAL_LIVE_CSV_PATH", "")
    usage = rule_usage_service.compute_usage()
    assert usage.available is False
    assert usage.rule_hits == {}


def test_rule_usage_unavailable_when_file_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "GLOBAL_LIVE_CSV_PATH", str(tmp_path / "nope.csv"))
    usage = rule_usage_service.compute_usage()
    assert usage.available is False
    assert usage.error


def test_rule_usage_counts_hits_and_includes_blank_rule_id_in_product_total(tmp_path, monkeypatch):
    # Live report: a product's hit% showed 100% for its one active rule
    # while the real validation tool showed a much larger total row count
    # (only the rule-tagged rows counted toward the old denominator) — a
    # blank RULE_ID row (e.g. a fail-safe/unmatched ALERT) is still real
    # product volume, so it must count toward the product's total even
    # though it can't count toward any specific rule's hits. The file is
    # still attributed as a whole to TESTPROD, from the two rows that DO
    # resolve — see _parse_file's per-file attribution.
    yaml_service.save_rules([_rule(rule_id="OAR-TESTPROD-001", name="R1")], actor="tester")
    csv_path = _write_live_csv(tmp_path, [
        ("OAR-TESTPROD-001", "ALERT", "X"),
        ("OAR-TESTPROD-001", "ALERT", "X"),
        ("", "ALERT", "TESTPROD-UNMATCHED"),
    ])
    monkeypatch.setattr(get_settings(), "GLOBAL_LIVE_CSV_PATH", str(csv_path))

    usage = rule_usage_service.compute_usage()
    assert usage.available is True
    assert usage.total_rows == 3
    assert usage.rule_hits == {"OAR-TESTPROD-001": 2}
    assert usage.product_totals == {TEST_PRODUCT: 3}


def test_rule_usage_falls_back_to_rule_id_pattern_for_unknown_id(tmp_path, monkeypatch):
    # OAR-TESTPROD-999 was never created in this test's registry (deleted/
    # renamed since the row was committed) — resolve_product() can't find
    # it, but the OAR-{PRODUCT}-NNN shape still tells us which product's
    # total it belongs to.
    csv_path = _write_live_csv(tmp_path, [("OAR-TESTPROD-999", "ALERT", "X")])
    monkeypatch.setattr(get_settings(), "GLOBAL_LIVE_CSV_PATH", str(csv_path))

    usage = rule_usage_service.compute_usage()
    assert usage.product_totals == {TEST_PRODUCT: 1}
    assert usage.rule_hits == {"OAR-TESTPROD-999": 1}


def test_rule_usage_maps_legacy_gfx_rule_ids_to_gfxcash(tmp_path, monkeypatch):
    # Historical exception_analysis rows committed before GFX was renamed
    # to GFXCASH still carry rule_ids shaped "OAR-GFX-NNN" — the regex
    # fallback's naive group(1) would bucket those under a phantom "GFX"
    # product distinct from the registered "GFXCASH", splitting one
    # product's volume into two totals. They must land in the same bucket.
    product_registry.create_product("GFXCASH", "GFX Cash", "", "tester")
    csv_path = _write_live_csv(tmp_path, [
        ("OAR-GFX-001", "ALERT", "X"),
        ("OAR-GFXCASH-002", "ALERT", "X"),
    ])
    monkeypatch.setattr(get_settings(), "GLOBAL_LIVE_CSV_PATH", str(csv_path))

    usage = rule_usage_service.compute_usage()
    assert usage.product_totals == {"GFXCASH": 2}
    assert usage.rule_hits == {"OAR-GFX-001": 1, "OAR-GFXCASH-002": 1}


def test_rule_usage_mixed_product_file_falls_back_to_row_level_attribution(tmp_path, monkeypatch):
    # The "one combined CSV across every product" shape this module still
    # supports, as opposed to the live one-file-per-product shape: a single
    # file whose resolvable rule_ids span more than one product can't be
    # attributed as a whole to any one product, so a blank-RULE_ID row in
    # it is dropped (no signal at all for which product it belongs to)
    # rather than guessed into either one.
    product_registry.create_product("OTHERPROD", "Other Product", "", "tester")
    yaml_service.save_rules([_rule(rule_id="OAR-TESTPROD-001", name="R1")], actor="tester")
    yaml_service.save_rules([_rule(rule_id="OAR-OTHERPROD-001", name="R2", product="OTHERPROD")], actor="tester")
    csv_path = _write_live_csv(tmp_path, [
        ("OAR-TESTPROD-001", "ALERT", "X"),
        ("OAR-OTHERPROD-001", "ALERT", "X"),
        ("", "ALERT", "UNMATCHED"),
    ])
    monkeypatch.setattr(get_settings(), "GLOBAL_LIVE_CSV_PATH", str(csv_path))

    usage = rule_usage_service.compute_usage()
    assert usage.total_rows == 2  # blank-RULE_ID row dropped — mixed file, no safe attribution
    assert usage.rule_hits == {"OAR-TESTPROD-001": 1, "OAR-OTHERPROD-001": 1}
    assert usage.product_totals == {TEST_PRODUCT: 1, "OTHERPROD": 1}


def test_rule_usage_file_with_no_resolvable_rule_ids_is_dropped(tmp_path, monkeypatch):
    csv_path = _write_live_csv(tmp_path, [("", "ALERT", "X"), ("GARBAGE_ID", "ALERT", "X")])
    monkeypatch.setattr(get_settings(), "GLOBAL_LIVE_CSV_PATH", str(csv_path))

    usage = rule_usage_service.compute_usage()
    assert usage.available is True
    assert usage.total_rows == 0
    assert usage.rule_hits == {}
    assert usage.product_totals == {}


def test_rule_usage_tolerates_header_casing(tmp_path, monkeypatch):
    yaml_service.save_rules([_rule(rule_id="OAR-TESTPROD-001", name="R1")], actor="tester")
    csv_path = _write_live_csv(tmp_path, [("OAR-TESTPROD-001", "ALERT", "X")], header=("Rule_Id", "Status", "ReasonCode"))
    monkeypatch.setattr(get_settings(), "GLOBAL_LIVE_CSV_PATH", str(csv_path))

    usage = rule_usage_service.compute_usage()
    assert usage.rule_hits == {"OAR-TESTPROD-001": 1}


def test_rule_usage_caches_until_mtime_changes(tmp_path, monkeypatch):
    csv_path = _write_live_csv(tmp_path, [("OAR-TESTPROD-001", "ALERT", "X")])
    monkeypatch.setattr(get_settings(), "GLOBAL_LIVE_CSV_PATH", str(csv_path))
    # compute_usage() aggregates fresh per call (needed so a date window
    # recomputes), but the expensive part — reading and parsing the CSV
    # itself — is cached in _load_parsed(); that's what should be reused.
    parsed_first = rule_usage_service._load_parsed()
    parsed_second = rule_usage_service._load_parsed()
    assert parsed_second is parsed_first  # same object — no re-parse

    first = rule_usage_service.compute_usage()
    assert first.rule_hits == {"OAR-TESTPROD-001": 1}

    _write_live_csv(tmp_path, [("OAR-TESTPROD-001", "ALERT", "X"), ("OAR-TESTPROD-001", "ALERT", "X")])
    parsed_third = rule_usage_service._load_parsed()
    assert parsed_third is not parsed_first
    third = rule_usage_service.compute_usage()
    assert third.rule_hits == {"OAR-TESTPROD-001": 2}


def test_rule_usage_aggregates_a_directory_of_per_product_files(tmp_path, monkeypatch):
    # Live shape: GLOBAL_LIVE_CSV_PATH is a DIRECTORY holding one file per
    # product (fxo_validation_results.csv, cashbonds_validation_results.csv,
    # ...), not one combined file — and the filename doesn't reliably name
    # its product (confirmed live: "gfx_validation_results.csv" for product
    # GFXCASH), so attribution must come purely from each row's own
    # RULE_ID, never the filename.
    product_registry.create_product("OTHERPROD", "Other Product", "", "tester")
    yaml_service.save_rules([_rule(rule_id="OAR-TESTPROD-001", name="R1")], actor="tester")
    yaml_service.save_rules([_rule(rule_id="OAR-OTHERPROD-001", name="R2", product="OTHERPROD")], actor="tester")

    (tmp_path / "testprod_validation_results.csv").write_text(
        "RULE_ID,STATUS\nOAR-TESTPROD-001,ALERT\nOAR-TESTPROD-001,ALERT\n"
    )
    (tmp_path / "otherprod_validation_results.csv").write_text(
        "RULE_ID,STATUS\nOAR-OTHERPROD-001,ALERT\n"
    )
    (tmp_path / "not_a_csv.txt").write_text("ignore me")
    monkeypatch.setattr(get_settings(), "GLOBAL_LIVE_CSV_PATH", str(tmp_path))

    usage = rule_usage_service.compute_usage()
    assert usage.available is True
    assert usage.total_rows == 3
    assert usage.rule_hits == {"OAR-TESTPROD-001": 2, "OAR-OTHERPROD-001": 1}
    assert usage.product_totals == {TEST_PRODUCT: 2, "OTHERPROD": 1}

    # adding a new per-product file invalidates the cache
    (tmp_path / "thirdprod_validation_results.csv").write_text("RULE_ID,STATUS\nOAR-TESTPROD-001,ALERT\n")
    usage2 = rule_usage_service.compute_usage()
    assert usage2.total_rows == 4
    assert usage2.rule_hits["OAR-TESTPROD-001"] == 3


def test_rule_usage_falls_back_across_encodings_for_non_utf8_file(tmp_path, monkeypatch):
    # Live report: a validation-results file raised UnicodeDecodeError
    # under cp1252 (the Windows deployment's platform-default encoding,
    # picked up by opening the file with no explicit encoding) — same
    # class of issue the user's own RiverIndex._load_csv already guards
    # against for River extracts. A REASONCODE value with a byte that's
    # valid latin-1 but not valid utf-8 (0xE9 standing in for an accented
    # character some export tool wrote raw) reproduces it here.
    yaml_service.save_rules([_rule(rule_id="OAR-TESTPROD-001", name="R1")], actor="tester")
    csv_path = tmp_path / "testprod_validation_results.csv"
    csv_path.write_bytes(b"RULE_ID,REASONCODE\nOAR-TESTPROD-001,Caf\xe9 breach\n")
    monkeypatch.setattr(get_settings(), "GLOBAL_LIVE_CSV_PATH", str(csv_path))

    usage = rule_usage_service.compute_usage()
    assert usage.available is True
    assert usage.rule_hits == {"OAR-TESTPROD-001": 1}


def test_rule_usage_date_range_recomputes_hits_and_reports_span(tmp_path, monkeypatch):
    yaml_service.save_rules([_rule(rule_id="OAR-TESTPROD-001", name="R1")], actor="tester")
    csv_path = tmp_path / "testprod_validation_results.csv"
    csv_path.write_text(
        "RULE_ID,OMRCTRADECLOSEOFBUSINESSDATE\n"
        "OAR-TESTPROD-001,2026-09-10T09:00:00\n"
        "OAR-TESTPROD-001,2026-09-20T09:00:00\n"
        "OAR-TESTPROD-001,2026-09-30T09:00:00\n"
    )
    monkeypatch.setattr(get_settings(), "GLOBAL_LIVE_CSV_PATH", str(csv_path))

    from datetime import date as _date

    all_time = rule_usage_service.compute_usage()
    assert all_time.rule_hits == {"OAR-TESTPROD-001": 3}
    assert all_time.earliest_date == "2026-09-10"
    assert all_time.latest_date == "2026-09-30"

    narrowed = rule_usage_service.compute_usage(_date(2026, 9, 15), _date(2026, 9, 25))
    assert narrowed.rule_hits == {"OAR-TESTPROD-001": 1}
    assert narrowed.total_rows == 1

    # inclusive at both ends
    exact = rule_usage_service.compute_usage(_date(2026, 9, 10), _date(2026, 9, 10))
    assert exact.rule_hits == {"OAR-TESTPROD-001": 1}


def test_rule_usage_daily_product_counts_bucketed_by_day_and_product(tmp_path, monkeypatch):
    product_registry.create_product("OTHERPROD", "Other Product", "", "tester")
    yaml_service.save_rules([_rule(rule_id="OAR-TESTPROD-001", name="R1")], actor="tester")
    yaml_service.save_rules([_rule(rule_id="OAR-OTHERPROD-001", name="R2", product="OTHERPROD")], actor="tester")
    (tmp_path / "testprod_validation_results.csv").write_text(
        "RULE_ID,OMRCTRADECLOSEOFBUSINESSDATE\n"
        "OAR-TESTPROD-001,2026-09-10T09:00:00\n"
        "OAR-TESTPROD-001,2026-09-10T14:00:00\n"  # same day — one bucket
        "OAR-TESTPROD-001,2026-09-11T09:00:00\n"
        "OAR-TESTPROD-001,\n"  # no timestamp — counted in totals, not in daily buckets
    )
    (tmp_path / "otherprod_validation_results.csv").write_text(
        "RULE_ID,OMRCTRADECLOSEOFBUSINESSDATE\nOAR-OTHERPROD-001,2026-09-10T09:00:00\n"
    )
    monkeypatch.setattr(get_settings(), "GLOBAL_LIVE_CSV_PATH", str(tmp_path))

    usage = rule_usage_service.compute_usage()
    counts = {(d["date"], d["product"]): d["count"] for d in usage.daily_product_counts}
    assert counts == {
        ("2026-09-10", TEST_PRODUCT): 2,
        ("2026-09-11", TEST_PRODUCT): 1,
        ("2026-09-10", "OTHERPROD"): 1,
    }
    # the no-timestamp row still counts toward the product total...
    assert usage.product_totals[TEST_PRODUCT] == 4
    # ...but doesn't appear anywhere in the daily buckets (2 + 1 == 3, not 4)
    assert sum(c for (_, p), c in counts.items() if p == TEST_PRODUCT) == 3


def test_rule_usage_status_categorizes_alerted_vs_cleared_business_vs_cleared_mkt(tmp_path, monkeypatch):
    # STATUS=ALERT is a real exception regardless of rule attribution.
    # STATUS=CLEAR splits on whether a RULE_ID claimed the row: a business
    # rule evaluated it and its own logic cleared it ("cleared_business"),
    # vs. no rule attribution at all — cleared by market-data validation
    # rather than any one rule ("cleared_mkt").
    yaml_service.save_rules([_rule(rule_id="OAR-TESTPROD-001", name="R1")], actor="tester")
    csv_path = _write_live_csv(tmp_path, [
        ("OAR-TESTPROD-001", "ALERT", "X"),
        ("OAR-TESTPROD-001", "CLEAR", ""),
        ("", "CLEAR", ""),
        ("", "ALERT", "FAILSAFE"),
    ])
    monkeypatch.setattr(get_settings(), "GLOBAL_LIVE_CSV_PATH", str(csv_path))

    usage = rule_usage_service.compute_usage()
    assert usage.status_totals == {"alerted": 2, "cleared_business": 1, "cleared_mkt": 1}
    assert usage.product_status_totals == {
        TEST_PRODUCT: {"alerted": 2, "cleared_business": 1, "cleared_mkt": 1},
    }


def test_rule_usage_product_status_totals_split_across_products(tmp_path, monkeypatch):
    # The Dashboard's KPI band needs an accurate alerted/cleared count for
    # one selected product, not just the all-products status_totals — this
    # is the per-product breakdown it reads instead of summing
    # daily_status_counts (which excludes undated rows).
    product_registry.create_product("OTHERPROD", "Other Product", "", "tester")
    yaml_service.save_rules([_rule(rule_id="OAR-TESTPROD-001", name="R1")], actor="tester")
    yaml_service.save_rules([_rule(rule_id="OAR-OTHERPROD-001", name="R2", product="OTHERPROD")], actor="tester")
    (tmp_path / "testprod_validation_results.csv").write_text(
        "RULE_ID,STATUS\nOAR-TESTPROD-001,ALERT\nOAR-TESTPROD-001,CLEAR\n"
    )
    (tmp_path / "otherprod_validation_results.csv").write_text(
        "RULE_ID,STATUS\nOAR-OTHERPROD-001,ALERT\n"
    )
    monkeypatch.setattr(get_settings(), "GLOBAL_LIVE_CSV_PATH", str(tmp_path))

    usage = rule_usage_service.compute_usage()
    assert usage.status_totals == {"alerted": 2, "cleared_business": 1}
    assert usage.product_status_totals == {
        TEST_PRODUCT: {"alerted": 1, "cleared_business": 1},
        "OTHERPROD": {"alerted": 1},
    }


def test_rule_usage_status_totals_excludes_rows_with_missing_or_unrecognized_status(tmp_path, monkeypatch):
    csv_path = tmp_path / "testprod_validation_results.csv"
    csv_path.write_text("RULE_ID,STATUS\nOAR-TESTPROD-001,\nOAR-TESTPROD-001,PENDING\n")
    monkeypatch.setattr(get_settings(), "GLOBAL_LIVE_CSV_PATH", str(csv_path))

    usage = rule_usage_service.compute_usage()
    assert usage.status_totals == {}
    assert usage.total_rows == 2  # still real volume, just no signal for this breakdown


def test_rule_usage_daily_status_counts_bucketed_by_day_product_and_category(tmp_path, monkeypatch):
    yaml_service.save_rules([_rule(rule_id="OAR-TESTPROD-001", name="R1")], actor="tester")
    (tmp_path / "testprod_validation_results.csv").write_text(
        "RULE_ID,STATUS,OMRCTRADECLOSEOFBUSINESSDATE\n"
        "OAR-TESTPROD-001,ALERT,2026-09-10T09:00:00\n"
        "OAR-TESTPROD-001,ALERT,2026-09-10T14:00:00\n"  # same day — one bucket
        "OAR-TESTPROD-001,CLEAR,2026-09-10T09:00:00\n"
        ",CLEAR,2026-09-11T09:00:00\n"
    )
    monkeypatch.setattr(get_settings(), "GLOBAL_LIVE_CSV_PATH", str(tmp_path))

    usage = rule_usage_service.compute_usage()
    counts = {(d["date"], d["product"], d["category"]): d["count"] for d in usage.daily_status_counts}
    assert counts == {
        ("2026-09-10", TEST_PRODUCT, "alerted"): 2,
        ("2026-09-10", TEST_PRODUCT, "cleared_business"): 1,
        ("2026-09-11", TEST_PRODUCT, "cleared_mkt"): 1,
    }


def test_rule_usage_date_range_excludes_rows_with_no_parseable_timestamp(tmp_path, monkeypatch):
    yaml_service.save_rules([_rule(rule_id="OAR-TESTPROD-001", name="R1")], actor="tester")
    csv_path = tmp_path / "testprod_validation_results.csv"
    csv_path.write_text(
        "RULE_ID,OMRCTRADECLOSEOFBUSINESSDATE\n"
        "OAR-TESTPROD-001,2026-09-10T09:00:00\n"
        "OAR-TESTPROD-001,\n"          # blank timestamp
        "OAR-TESTPROD-001,not-a-date\n"  # unparseable
    )
    monkeypatch.setattr(get_settings(), "GLOBAL_LIVE_CSV_PATH", str(csv_path))

    from datetime import date as _date

    # no range given — every attributable row counts regardless of timestamp
    all_time = rule_usage_service.compute_usage()
    assert all_time.rule_hits == {"OAR-TESTPROD-001": 3}

    # a range given — rows with no confirmed date are excluded, not guessed into range
    ranged = rule_usage_service.compute_usage(_date(2026, 9, 1), _date(2026, 9, 30))
    assert ranged.rule_hits == {"OAR-TESTPROD-001": 1}


def test_dashboard_rule_usage_route_flags_published_enabled_zero_hit_rule(tmp_path, monkeypatch):
    yaml_service.save_rules([
        _rule(rule_id="OAR-TESTPROD-001", name="Live, hit", status=RuleStatus.PUBLISHED, enabled=True),
        _rule(rule_id="OAR-TESTPROD-002", name="Live, never hit", status=RuleStatus.PUBLISHED, enabled=True),
        _rule(rule_id="OAR-TESTPROD-003", name="Still a draft", status=RuleStatus.DRAFT, enabled=True),
    ], actor="tester")
    csv_path = _write_live_csv(tmp_path, [("OAR-TESTPROD-001", "ALERT", "X")])
    monkeypatch.setattr(get_settings(), "GLOBAL_LIVE_CSV_PATH", str(csv_path))

    import asyncio
    from app.modules.rule_designer import dashboard_rule_usage
    body = asyncio.run(dashboard_rule_usage())

    product = next(p for p in body["products"] if p["code"] == TEST_PRODUCT)
    assert product["total_live_rows"] == 1
    by_id = {r["rule_id"]: r for r in product["rules"]}
    assert by_id["OAR-TESTPROD-001"]["hits"] == 1
    assert by_id["OAR-TESTPROD-001"]["unused"] is False
    assert by_id["OAR-TESTPROD-002"]["hits"] == 0
    assert by_id["OAR-TESTPROD-002"]["unused"] is True  # published + enabled + never hit
    assert by_id["OAR-TESTPROD-003"]["unused"] is False  # draft — not a signal
    assert body["status_totals"] == {"alerted": 1}
    assert body["daily_status_counts"] == []  # the one row carries no OMRCTRADECLOSEOFBUSINESSDATE


def test_dashboard_rule_usage_route_applies_date_from_date_to_query_params(tmp_path, monkeypatch):
    yaml_service.save_rules([
        _rule(rule_id="OAR-TESTPROD-001", name="R1", status=RuleStatus.PUBLISHED, enabled=True),
    ], actor="tester")
    csv_path = tmp_path / "testprod_validation_results.csv"
    csv_path.write_text(
        "RULE_ID,OMRCTRADECLOSEOFBUSINESSDATE\n"
        "OAR-TESTPROD-001,2026-09-10T09:00:00\n"
        "OAR-TESTPROD-001,2026-09-20T09:00:00\n"
    )
    monkeypatch.setattr(get_settings(), "GLOBAL_LIVE_CSV_PATH", str(csv_path))

    import asyncio
    from app.modules.rule_designer import dashboard_rule_usage
    body = asyncio.run(dashboard_rule_usage(date_from="2026-09-15", date_to="2026-09-25"))

    product = next(p for p in body["products"] if p["code"] == TEST_PRODUCT)
    assert product["total_live_rows"] == 1
    assert body["earliest_date"] == "2026-09-10"
    assert body["latest_date"] == "2026-09-20"
    by_id = {r["rule_id"]: r for r in product["rules"]}
    assert by_id["OAR-TESTPROD-001"]["hits"] == 1


# --------------------------------------------------------------------------
# Genie Auth client + day-partitioned passkey resolution
# --------------------------------------------------------------------------

class _FakeGenieResponse:
    def __init__(self, status_code=200, json_body=None, text_body=None, content_type="application/json"):
        self.status_code = status_code
        self._json_body = json_body
        self.text = text_body if text_body is not None else ("" if json_body is None else "")
        self.headers = {"Content-Type": content_type}

    def json(self):
        return self._json_body

    def raise_for_status(self):
        if self.status_code >= 300:
            import requests
            raise requests.HTTPError(f"status {self.status_code}")


def _genie_client(**overrides):
    from app.core.services.genie_auth_client import GenieAuthClient, GenieAuthConfig
    cfg = GenieAuthConfig(base_url="https://genie.test", user_psid="alice", timeout_sec=5, verify_ssl=False,
                           token_ttl_sec=1200, passvalue_ttl_sec=43200)
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return GenieAuthClient(cfg)


def test_genie_get_token_calls_expected_url_and_params(monkeypatch):
    calls = []

    def fake_get(url, params=None, timeout=None, verify=None, headers=None):
        calls.append({"url": url, "params": params, "headers": headers})
        return _FakeGenieResponse(json_body="tok-123")

    monkeypatch.setattr("requests.get", fake_get)
    client = _genie_client()
    token = client._get_token()  # noqa: SLF001
    assert token == "tok-123"
    assert calls[0]["url"] == "https://genie.test/UserAuthData/GetToken"
    assert calls[0]["params"] == {"UserPSID": "alice"}


def test_genie_get_token_raises_on_empty_token(monkeypatch):
    monkeypatch.setattr("requests.get", lambda *a, **k: _FakeGenieResponse(text_body="", content_type="text/plain"))
    client = _genie_client()
    with pytest.raises(RuntimeError):
        client._get_token()  # noqa: SLF001


def test_genie_ensure_token_is_cached_until_ttl_expires(monkeypatch):
    calls = {"n": 0}

    def fake_get_token(self):
        calls["n"] += 1
        return f"tok-{calls['n']}"

    monkeypatch.setattr("app.core.services.genie_auth_client.GenieAuthClient._get_token", fake_get_token)
    client = _genie_client(token_ttl_sec=1000)
    assert client._ensure_token() == "tok-1"  # noqa: SLF001
    assert client._ensure_token() == "tok-1"  # still cached, no second call  # noqa: SLF001
    assert calls["n"] == 1


def test_genie_get_pass_value_caches_then_hits_token_and_passvalue_endpoints(monkeypatch):
    requests_made = []

    def fake_get(url, params=None, timeout=None, verify=None, headers=None):
        requests_made.append(url)
        if url.endswith("/GetToken"):
            return _FakeGenieResponse(json_body="tok-abc")
        assert headers == {"Authorization": "Bearer tok-abc"}
        assert params == {"PassKey": "TP_MARKET_DATA_XLSX_PASSWORD"}
        return _FakeGenieResponse(json_body="s3cret")

    monkeypatch.setattr("requests.get", fake_get)
    client = _genie_client()
    value = client.get_pass_value("TP_MARKET_DATA_XLSX_PASSWORD")
    assert value == "s3cret"
    assert requests_made == ["https://genie.test/UserAuthData/GetToken", "https://genie.test/UserAuthData/PassValue"]

    # Second call is served entirely from the passvalue cache — no further requests.
    requests_made.clear()
    assert client.get_pass_value("TP_MARKET_DATA_XLSX_PASSWORD") == "s3cret"
    assert requests_made == []


def test_genie_get_pass_value_refreshes_token_once_on_401(monkeypatch):
    token_calls = {"n": 0}
    passvalue_statuses = iter([401, 200])

    def fake_get(url, params=None, timeout=None, verify=None, headers=None):
        if url.endswith("/GetToken"):
            token_calls["n"] += 1
            return _FakeGenieResponse(json_body=f"tok-{token_calls['n']}")
        status = next(passvalue_statuses)
        if status == 401:
            return _FakeGenieResponse(status_code=401, text_body="unauthorized", content_type="text/plain")
        return _FakeGenieResponse(json_body="s3cret")

    monkeypatch.setattr("requests.get", fake_get)
    client = _genie_client()
    assert client.get_pass_value("SOME_PASSKEY") == "s3cret"
    assert token_calls["n"] == 2  # initial token, then one refresh after the 401


def test_genie_get_pass_value_strips_quotes_from_text_response(monkeypatch):
    def fake_get(url, params=None, timeout=None, verify=None, headers=None):
        if url.endswith("/GetToken"):
            return _FakeGenieResponse(json_body="tok-abc")
        return _FakeGenieResponse(text_body='"quoted-secret"  ', content_type="text/plain")

    monkeypatch.setattr("requests.get", fake_get)
    client = _genie_client()
    assert client.get_pass_value("SOME_PASSKEY") == "quoted-secret"


def test_genie_get_pass_value_raises_on_blank_passkey():
    client = _genie_client()
    with pytest.raises(ValueError):
        client.get_pass_value("")


def test_genie_auth_singleton_builds_client_from_settings_and_caches_per_user(monkeypatch):
    from app.core.services import genie_auth_singleton

    settings = get_settings()
    monkeypatch.setattr(settings, "GenieAuthAPIBaseURL", "https://genie.example")
    monkeypatch.setattr(settings, "GENIE_AUTH_TIMEOUT_SEC", 7.0)
    monkeypatch.setattr(settings, "GENIE_AUTH_VERIFY_SSL", True)
    monkeypatch.setattr(settings, "GENIE_AUTH_TOKEN_TTL_SEC", 111)
    monkeypatch.setattr(settings, "GENIE_AUTH_PASSVALUE_TTL_SEC", 222)
    genie_auth_singleton.clear_genie_auth_cache()

    client_a = genie_auth_singleton.get_genie_auth_client("alice")
    client_a_again = genie_auth_singleton.get_genie_auth_client("alice")
    client_b = genie_auth_singleton.get_genie_auth_client("bob")

    assert client_a is client_a_again  # cached per user_psid
    assert client_a is not client_b
    assert client_a.cfg.base_url == "https://genie.example"
    assert client_a.cfg.user_psid == "alice"
    assert client_a.cfg.timeout_sec == 7.0
    assert client_a.cfg.verify_ssl is True
    assert client_a.cfg.token_ttl_sec == 111
    assert client_a.cfg.passvalue_ttl_sec == 222
    genie_auth_singleton.clear_genie_auth_cache()


def test_resolve_day_partition_password_calls_genie_with_user_psid(monkeypatch):
    calls = []

    class _FakeClient:
        def get_pass_value(self, passkey):
            calls.append(passkey)
            return "resolved-secret"

    monkeypatch.setattr(day_partitioned_source, "get_genie_auth_client", lambda user_psid: (
        calls.append(("user_psid", user_psid)) or _FakeClient()
    ))
    value = day_partitioned_source._resolve_day_partition_password("MY_PASSKEY", "alice")  # noqa: SLF001
    assert value == "resolved-secret"
    assert calls == [("user_psid", "alice"), "MY_PASSKEY"]


def test_resolve_day_partition_password_blank_passkey_returns_none():
    assert day_partitioned_source._resolve_day_partition_password(None, "alice") is None  # noqa: SLF001
    assert day_partitioned_source._resolve_day_partition_password("", "alice") is None  # noqa: SLF001


def test_resolve_day_partition_password_genie_failure_is_a_clear_value_error(monkeypatch):
    class _FailingClient:
        def get_pass_value(self, passkey):
            raise RuntimeError("Genie is down")

    monkeypatch.setattr(day_partitioned_source, "get_genie_auth_client", lambda user_psid: _FailingClient())
    with pytest.raises(ValueError, match="MY_PASSKEY"):
        day_partitioned_source._resolve_day_partition_password("MY_PASSKEY", "alice")  # noqa: SLF001


def test_resolve_day_partition_password_cache_is_shared_across_different_user_psids():
    # The passkey resolves to the same value no matter who's asking — so a
    # second call for the SAME passkey, even under a DIFFERENT user_psid,
    # must be served from _pw_cache with zero Genie calls, not just a
    # second call under the SAME user_psid (which GenieAuthClient's own
    # per-instance cache would already handle on its own).
    calls = []

    class _FakeClient:
        def get_pass_value(self, passkey):
            calls.append(passkey)
            return "shared-secret"

    def fake_get_client(user_psid):
        calls.append(("get_genie_auth_client", user_psid))
        return _FakeClient()

    import app.modules.rule_designer.day_partitioned_source as dps
    orig = dps.get_genie_auth_client
    dps.get_genie_auth_client = fake_get_client
    try:
        v1 = dps._resolve_day_partition_password("SHARED_PASSKEY", "alice")  # noqa: SLF001
        v2 = dps._resolve_day_partition_password("SHARED_PASSKEY", "bob")  # noqa: SLF001
    finally:
        dps.get_genie_auth_client = orig

    assert v1 == v2 == "shared-secret"
    # get_genie_auth_client (and therefore a fresh token/passvalue fetch)
    # was reached exactly once — the second call, under a different
    # user_psid, was served entirely from the shared passkey cache.
    assert calls == [("get_genie_auth_client", "alice"), "SHARED_PASSKEY"]


def test_resolve_day_partition_password_cache_respects_ttl_expiry(monkeypatch):
    calls = {"n": 0}

    class _FakeClient:
        def get_pass_value(self, passkey):
            calls["n"] += 1
            return f"secret-{calls['n']}"

    monkeypatch.setattr(day_partitioned_source, "get_genie_auth_client", lambda user_psid: _FakeClient())
    monkeypatch.setattr(get_settings(), "GENIE_AUTH_PASSVALUE_TTL_SEC", 100)

    fake_now = [1_000_000.0]
    monkeypatch.setattr(day_partitioned_source.time, "time", lambda: fake_now[0])

    v1 = day_partitioned_source._resolve_day_partition_password("TTL_PASSKEY", "alice")  # noqa: SLF001
    fake_now[0] += 50  # still within TTL
    v2 = day_partitioned_source._resolve_day_partition_password("TTL_PASSKEY", "alice")  # noqa: SLF001
    fake_now[0] += 100  # past the 100s TTL
    v3 = day_partitioned_source._resolve_day_partition_password("TTL_PASSKEY", "alice")  # noqa: SLF001

    assert v1 == v2 == "secret-1"  # second call served from cache
    assert v3 == "secret-2"  # cache expired — refetched
    assert calls["n"] == 2


def test_day_partition_excel_password_precedence_prefers_encrypted_over_genie(monkeypatch):
    # A stored encrypted_password must win over a configured Genie passkey,
    # unchanged from today's password > encrypted_password > password_env_var
    # ordering — and the Genie client must never even be called in this case.
    def fail(user_psid):
        raise AssertionError("Genie should not have been called — encrypted_password takes precedence")

    monkeypatch.setattr(day_partitioned_source, "get_genie_auth_client", fail)
    password, encrypted = day_partitioned_source._day_partition_excel_password(  # noqa: SLF001
        "SOME_PASSKEY", "cipher-text", None, "alice",
    )
    assert password is None
    assert encrypted == "cipher-text"


def test_day_partition_excel_password_precedence_prefers_typed_over_genie(monkeypatch):
    def fail(user_psid):
        raise AssertionError("Genie should not have been called — a typed password takes precedence")

    monkeypatch.setattr(day_partitioned_source, "get_genie_auth_client", fail)
    password, encrypted = day_partitioned_source._day_partition_excel_password(  # noqa: SLF001
        "SOME_PASSKEY", None, "typed-pw", "alice",
    )
    assert password == "typed-pw"
    assert encrypted is None


def test_day_partition_excel_password_resolves_genie_when_nothing_else_set(monkeypatch):
    monkeypatch.setattr(day_partitioned_source, "get_genie_auth_client",
                         lambda user_psid: type("C", (), {"get_pass_value": lambda self, pk: "genie-pw"})())
    password, encrypted = day_partitioned_source._day_partition_excel_password(  # noqa: SLF001
        "SOME_PASSKEY", None, None, "alice",
    )
    assert password == "genie-pw"
    assert encrypted is None


def test_run_workflow_threads_actor_as_user_psid_into_day_partitioned_lookup(tmp_path, monkeypatch):
    # End-to-end: run_workflow()'s user_psid param reaches
    # get_genie_auth_client() with the actor dry_run_service.run_dry_run()
    # was called with — confirms the whole call chain is wired, not just
    # the leaf function.
    plain = _make_xlsx_bytes("Sheet1", [("Site", "Rate"), ("LDN", 1.0)])
    day_dir = tmp_path / "20261124"
    day_dir.mkdir()
    (day_dir / "rates.xlsx").write_bytes(_encrypt_xlsx_bytes(plain, "tp-secret"))
    template = str(tmp_path / "%Y%m%d" / "rates.xlsx")

    seen_user_psids = []

    class _FakeClient:
        def get_pass_value(self, passkey):
            return "tp-secret"

    def fake_get_client(user_psid):
        seen_user_psids.append(user_psid)
        return _FakeClient()

    monkeypatch.setattr(day_partitioned_source, "get_genie_auth_client", fake_get_client)

    lookup = LookupConfig(
        lookup_type=LookupType.EXACT, reference_source="day_partitioned",
        day_partition_path_template=template, day_partition_field="cob",
        day_partition_password_env_var="RATES_PASSKEY",
        join_keys=[{"source": "site", "reference": "Site"}],
        fields=[LookupFieldMap(source_column="Rate", output_field="Rate")],
    )
    wf = Workflow(nodes=[
        WorkflowNode(id="in", type=NodeType.INPUT),
        WorkflowNode(id="lk", type=NodeType.LOOKUP, lookup=lookup),
    ], edges=[WorkflowEdge(source="in", target="lk")])

    results, _, _ = workflow_engine.run_workflow(
        wf, [{"site": "LDN", "cob": "2026-11-24"}], reference_store.reference_loader, user_psid="alice-the-actor",
    )
    assert results[0].final_record["Rate"] == 1.0
    assert seen_user_psids == ["alice-the-actor"]
