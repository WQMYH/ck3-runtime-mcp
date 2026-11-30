"""Pure views of existing canonical captures; never a source of actor authority.

Inputs are trusted results of observation.fold_observation / poll_logs, not wire
text or profiles. Freshness is reported as captured, never refreshed here.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
from math import isfinite

from observation import SUPPORTED_FIELDS, query_observed_fields


def _authority() -> dict:
    return {"projection_only": True, "mutation_authority": False,
            "admission_authority": False, "actor_authority": False,
            "runtime_verified": False, "effect_verified": False}


def _snapshot(view: dict, fields: list[str]) -> dict:
    binding = view.get("evidence_binding") or {}
    identity = {key: view.get(key) for key in ("run_id", "branch_id", "epoch", "log_generation")}
    identity.update(observation_id=binding.get("observation_id"),
                    request_id=binding.get("request_id"), action=binding.get("action"))
    problems = []
    if any(identity[key] is None for key in identity):
        problems.append("MISSING_IDENTITY")
    if any(binding.get(key) != identity[key] for key in ("run_id", "branch_id", "epoch", "log_generation")):
        problems.append("BINDING_MISMATCH")
    if view.get("state_request_id") != identity["request_id"]:
        problems.append("STATE_REQUEST_MISMATCH")
    if (view.get("identity_verified") is not True or view.get("evidence_blocked")
            or view.get("identity_conflicts") or view.get("gap")
            or not view.get("sampled_interval_utc") or view.get("source_kind") != "telemetry"):
        problems.append("UNQUALIFIED_SNAPSHOT")
    query = query_observed_fields(view, fields, allowed_fields=SUPPORTED_FIELDS, live_required=False)
    return deepcopy({"identity": identity, "identity_problems": problems, "query": query,
                     "stale_at_capture": view.get("stale", True),
                     "live_available_at_capture": view.get("live_available", False),
                     "freshness_basis": "captured_only_not_current_authority",
                     "provenance": {key: view.get(key) for key in (
                         "evidence_binding", "identity_probe", "identity_conflicts", "negative_terminals",
                         "state_line", "state_source", "state_byte_offset", "state_generation",
                         "state_request_id", "state_observed_at_utc", "state_file_mtime_utc",
                         "sampled_interval_utc", "age_seconds", "age_seconds_basis", "scope_semantics",
                         "freshness_basis", "evidence_blocked", "gap")}})


def _field(query: dict, name: str) -> dict:
    value = {"value": query["typed_values"].get(name), "raw": query["raw_values"].get(name)}
    if name in query["unsupported_fields"]:
        return {**value, "status": "unsupported"}
    if name in query["conversion_errors"]:
        return {**value, "status": "error", "reason": query["conversion_errors"][name]}
    if name in query["missing_reasons"]:
        return {**value, "status": "missing", "reason": query["missing_reasons"][name]}
    if name in query["typed_values"]:
        return {**value, "status": "present"}
    return {**value, "status": "untyped" if name in query["raw_values"] else "missing"}


def _numeric(value) -> bool:
    return type(value) is int or type(value) is float and isfinite(value)


def compare_observations(before: dict, after: dict, fields: list[str] | None = None) -> dict:
    """Compare fold_observation snapshots, including a historic before.

    Only same run/branch/observation/epoch/generation qualified typed values are
    compared. A numeric difference describes samples, never proves causation.
    Stale values stay historic; no timestamps, frames or actor proofs are renewed.
    """
    if fields is None:
        fields = sorted({name for view in (before, after) for key in
                         ("fields", "typed_fields", "conversion_errors", "missing_reasons")
                         for name in view.get(key, {})})
    else:
        fields = sorted(set(fields))
    b, a = _snapshot(before, fields), _snapshot(after, fields)
    world_keys = ("run_id", "branch_id", "observation_id", "epoch", "log_generation")
    differences = [key for key in world_keys
                   if b["identity"][key] is not None and a["identity"][key] is not None
                   and b["identity"][key] != a["identity"][key]]
    status = ("incompatible_world" if differences else "identity_unverified"
              if b["identity_problems"] or a["identity_problems"] else "compatible")
    rows = {}
    for name in fields:
        old, new = _field(b["query"], name), _field(a["query"], name)
        comparable = status == "compatible" and old["status"] == new["status"] == "present"
        left, right = old["value"], new["value"]
        numeric = comparable and _numeric(left) and _numeric(right)
        delta = right - left if numeric else None
        if delta is not None and not _numeric(delta):
            delta = None
        changed = (left != right or type(left) is not type(right)) if comparable else None
        rows[name] = {"before": old, "after": new, "comparable": comparable,
                      "changed": changed, "numeric_difference": delta}
    return {**_authority(), "operation": "state.diff", "comparison_status": status,
            "incompatible_dimensions": differences, "before": b, "after": a, "fields": rows}


def summarize_observation_records(poll: dict) -> dict:
    """Summarize one already acquired poll_logs batch, without consuming it.

    Records, source status and captured cursor retain their original data. Bounds
    describe returned records only: filtering, partial lines and earlier history
    cannot be reconstructed from a poll result. Event text is never execution.
    """
    records = deepcopy(poll["records"])
    cursor = poll["next_cursor"]
    kinds, sources, bounds = Counter(), Counter(), {}
    errors = {"error_source_indices": [], "encoding_error_indices": [], "parse_error_indices": []}
    for index, record in enumerate(records):
        source = record["source"]
        sources[source] += 1
        event = record.get("telemetry") or {}
        if event.get("kind"):
            kinds[event["kind"]] += 1
        if source == "error":
            errors["error_source_indices"].append(index)
        if record.get("encoding_error"):
            errors["encoding_error_indices"].append(index)
        if "parse_error" in event:
            errors["parse_error_indices"].append(index)
        bound = bounds.setdefault(source, {"record_indices": [], "byte_offsets": []})
        bound["record_indices"].append(index)
        bound["byte_offsets"].append(record.get("byte_offset"))
    reasons = [key for key in ("gap", "truncated", "generation_changed") if poll.get(key) is True]
    if cursor.get("historical") is not False:
        reasons.append("HISTORICAL_OR_UNSPECIFIED_CURSOR")
    if poll.get("live_eligible") is not True:
        reasons.append("CAPTURE_NOT_LIVE_ELIGIBLE")
    for source, state in cursor["sources"].items():
        status = poll.get("source_status", {}).get(source, {})
        if state.get("blocked") or status.get("status") != "CURRENT" or status.get("pending_bytes", 0):
            reasons.append(f"SOURCE_COVERAGE:{source}")
    if errors["encoding_error_indices"] or errors["parse_error_indices"]:
        reasons.append("RECORD_ERRORS")
    return {**_authority(), "operation": "observation.records.summary",
            "identity": {key: poll.get(key) for key in ("run_id", "branch_id", "epoch")},
            "records": records, "record_count": len(records),
            "record_bounds": {"first_index": 0 if records else None,
                              "last_index": len(records) - 1 if records else None,
                              "sources": bounds, "scope": "returned_records_only"},
            "counts_by_source": dict(sources), "telemetry_counts_by_kind": dict(kinds),
            "errors": errors, "game_execution_verified": False,
            "coverage": deepcopy({"gap": poll.get("gap"), "truncated": poll.get("truncated"),
                                  "generation_changed": poll.get("generation_changed"),
                                  "live_eligible_at_capture": poll.get("live_eligible"),
                                  "source_status": poll.get("source_status", {}),
                                  "captured_cursor": cursor, "limitations": reasons,
                                  "absence_proven": False,
                                  "scope": "one_captured_batch_not_continuous_monitoring"})}
