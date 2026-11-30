"""Pure predicates over qualified typed fields; runtime eligibility belongs to T1."""

import math


def _number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _valid_value(value):
    if type(value) in (str, bool) or _number(value):
        return True
    if type(value) is dict:
        return all(type(key) is str and _valid_value(item) for key, item in value.items())
    if type(value) is list:
        return all(_valid_value(item) for item in value)
    return False


def _equal(left, right):
    """Numeric int/float equality is allowed; bool/numeric equality never is."""
    if _number(left) and _number(right):
        return left == right
    if type(left) is not type(right):
        return False
    if type(left) is dict:
        return left.keys() == right.keys() and all(_equal(left[key], right[key]) for key in left)
    if type(left) is list:
        return len(left) == len(right) and all(_equal(a, b) for a, b in zip(left, right))
    return left == right


def _evaluate(assertion, before, after, arguments, record):
    if not isinstance(assertion, dict):
        raise ValueError("assertion must be a dictionary")
    field, op = assertion.get("field"), assertion.get("op")
    if not isinstance(field, str) or not field:
        raise ValueError("field must be a nonempty string")
    if op not in ("eq", "delta_eq", "changed", "unchanged"):
        raise ValueError("unsupported assertion op")
    allowed = {"field", "op"}
    if op in ("eq", "delta_eq"):
        allowed |= {"value", "parameter", "tolerance"}
    if set(assertion) - allowed:
        raise ValueError("unsupported assertion keys")
    if field not in after:
        raise ValueError("missing after field")
    observed = after[field]
    record["after"] = observed
    if not _valid_value(observed):
        raise ValueError("invalid after value: a finite typed value is required")
    if op != "eq":
        if field not in before:
            raise ValueError("missing before field")
        record["before"] = before[field]
        if not _valid_value(before[field]):
            raise ValueError("invalid before value: a finite typed value is required")
    if op in ("changed", "unchanged"):
        same = _equal(before[field], observed)
        return same if op == "unchanged" else not same

    if ("value" in assertion) == ("parameter" in assertion):
        raise ValueError("exactly one of value or parameter is required")
    if "parameter" in assertion:
        parameter = assertion["parameter"]
        if not isinstance(parameter, str) or not parameter:
            raise ValueError("parameter must be a nonempty string")
        if parameter not in arguments:
            raise ValueError("missing parameter: " + parameter)
        expected = arguments[parameter]
    else:
        expected = assertion["value"]
    record["expected"] = expected
    if not _valid_value(expected):
        raise ValueError("invalid expected value: a finite typed value is required")
    tolerance = assertion.get("tolerance", 0)
    if not _number(tolerance) or tolerance < 0:
        raise ValueError("tolerance must be finite, numeric and nonnegative")
    if op == "delta_eq":
        if not all(_number(value) for value in (before[field], observed, expected)):
            raise ValueError("delta_eq requires finite numeric before, after and expected values")
        observed = observed - before[field]
        record["delta"] = observed
        if not _number(observed):
            raise ValueError("numeric delta is not finite")
    if _number(expected):
        if not _number(observed):
            raise ValueError("numeric expectation requires a finite numeric observation")
        # Absolute tolerance preserves exact integer arithmetic and has no implicit relative tolerance.
        return abs(observed - expected) <= tolerance
    if "tolerance" in assertion:
        raise ValueError("tolerance applies only to numeric predicates")
    return _equal(observed, expected)


def evaluate_assertions(assertions: list[dict], before: dict, after: dict,
                        arguments: dict | None = None) -> dict:
    """Return INCONCLUSIVE for invalid inputs, FAILED for valid unmet predicates.

    INCONCLUSIVE takes precedence if a batch also contains a failed predicate.
    Each input assertion retains its ordered field/op/status record. No sample
    qualification, transport completion or runtime verification is performed.
    """
    result = {"status": "INCONCLUSIVE", "assertions": [], "errors": []}
    if not isinstance(assertions, list) or not assertions:
        result["errors"].append({"reason": "assertions must be a nonempty list"})
        return result
    if not isinstance(before, dict) or not isinstance(after, dict):
        result["errors"].append({"reason": "before and after must be typed field dictionaries"})
        return result
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        result["errors"].append({"reason": "arguments must be a dictionary or None"})
        return result
    for index, assertion in enumerate(assertions):
        record = {"field": assertion.get("field") if isinstance(assertion, dict) else None,
                  "op": assertion.get("op") if isinstance(assertion, dict) else None,
                  "status": "INCONCLUSIVE"}
        try:
            passed = _evaluate(assertion, before, after, arguments, record)
            record.update(status="PASSED" if passed else "FAILED",
                          reason="predicate satisfied" if passed else "predicate not satisfied")
        except (ValueError, OverflowError) as exc:
            record["reason"] = str(exc)
            result["errors"].append({"index": index, "field": record["field"],
                                     "op": record["op"], "reason": str(exc)})
        result["assertions"].append(record)
    if not result["errors"]:
        result["status"] = ("FAILED" if any(row["status"] == "FAILED" for row in result["assertions"])
                            else "PASSED")
    return result
