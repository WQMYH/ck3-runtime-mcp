"""Pure version-1 catalog validation, discovery and argument encoding.

Discovery/preflight results have scope ``static_catalog``: they establish no
loaded material, world eligibility, actor proof, effect execution or result.
Callers supply catalog text and the existing consumer's supported fields;
these helpers never read profiles, reserve attempts or publish requests.
"""

import json
import math
import re
from decimal import Decimal


_LABEL = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,95}")


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _keys(value, required, optional=()):
    _require(type(value) is dict, "expected an object")
    _require(set(required) <= value.keys() <= set(required) | set(optional),
             "missing or unknown keys")


def _number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _identifier(value):
    return type(value) is str and _IDENTIFIER.fullmatch(value) is not None


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def _constant(value):
    raise ValueError("nonfinite JSON number: " + value)


def _validate_test(test, supported_fields=None):
    _keys(test, {"id", "entry_code", "effect", "parameters", "assertions"})
    _require(type(test["id"]) is str and _LABEL.fullmatch(test["id"]), "invalid test id")
    code = test["entry_code"]
    _require(type(code) is int and 1 <= code <= 2147483647, "invalid entry_code")
    _require(_identifier(test["effect"]), "invalid effect identifier")
    parameters = test["parameters"]
    _require(type(parameters) is dict and len(parameters) <= 8, "invalid parameters")
    for name, declaration in parameters.items():
        _require(_identifier(name), "invalid parameter identifier")
        _keys(declaration, {"type"}, {"min", "max", "decimal_places"})
        kind = declaration["type"]
        _require(kind in ("integer", "number", "boolean"), "unsupported parameter type")
        if kind == "boolean":
            _keys(declaration, {"type"})
        else:
            _keys(declaration, {"type", "min", "max"}, {"decimal_places"} if kind == "number" else ())
            low, high = declaration["min"], declaration["max"]
            valid = (type(low) is int and type(high) is int) if kind == "integer" else (
                _number(low) and _number(high))
            _require(valid and low <= high, "invalid parameter bounds")
            if "decimal_places" in declaration:
                places = declaration["decimal_places"]
                _require(type(places) is int and places >= 0, "invalid decimal places")

    assertions = test["assertions"]
    _require(type(assertions) is list and 1 <= len(assertions) <= 16, "invalid assertions")
    for assertion in assertions:
        _keys(assertion, {"field", "op"}, {"value", "parameter", "tolerance"})
        field, op = assertion["field"], assertion["op"]
        _require(type(field) is str and (supported_fields is None or field in supported_fields),
                 "unsupported assertion field")
        _require(op in ("eq", "delta_eq", "changed", "unchanged"), "invalid assertion op")
        if op in ("changed", "unchanged"):
            _keys(assertion, {"field", "op"})
            continue
        _require(("value" in assertion) != ("parameter" in assertion),
                 "expected exactly one value or parameter")
        if "parameter" in assertion:
            name = assertion["parameter"]
            _require(type(name) is str and name in parameters, "unknown assertion parameter")
            numeric = parameters[name]["type"] in ("integer", "number")
        else:
            value = assertion["value"]
            numeric = _number(value)
            ordinary_string = (type(value) is str and len(value) <= 1024
                               and all(char.isprintable() for char in value))
            _require(numeric or type(value) is bool or ordinary_string, "invalid assertion value")
        _require(op != "delta_eq" or numeric, "delta_eq requires a numeric expectation")
        if "tolerance" in assertion:
            tolerance = assertion["tolerance"]
            _require(numeric and _number(tolerance) and tolerance >= 0, "invalid tolerance")


def load_catalog(text: str | bytes, *, supported_fields: set[str]) -> dict[str, dict]:
    """Validate UTF-8 JSON (at most 64 KiB); return definitions keyed by id.

    Assertion strings are comparison data only, printable and at most 1024
    characters. Neither these strings nor catalog identifiers execute code.
    """
    _require(type(text) in (str, bytes), "catalog must be text or bytes")
    _require(type(supported_fields) is set and all(type(v) is str for v in supported_fields),
             "supported_fields must be a set of strings")
    try:
        raw = text.encode("utf-8") if type(text) is str else text
        _require(len(raw) <= 65536, "catalog exceeds 64 KiB")
        root = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs,
                          parse_constant=_constant)
    except (UnicodeError, RecursionError) as error:
        raise ValueError("invalid UTF-8 JSON catalog") from error
    _keys(root, {"version", "tests"})
    _require(type(root["version"]) is int and root["version"] == 1, "unsupported catalog version")
    _require(type(root["tests"]) is list, "tests must be a list")
    result, codes = {}, set()
    for test in root["tests"]:
        _validate_test(test, supported_fields)
        _require(test["id"] not in result, "duplicate test id")
        _require(test["entry_code"] not in codes, "duplicate entry_code")
        result[test["id"]] = test
        codes.add(test["entry_code"])
    return result


def bind_arguments(test: dict, arguments: dict) -> dict:
    """Require exact argument names/types/ranges; preserve values, encode literals."""
    _validate_test(test)
    parameters = test["parameters"]
    _require(type(arguments) is dict and arguments.keys() == parameters.keys(),
             "arguments must exactly match parameters")
    values, literals = {}, {}
    for name, declaration in parameters.items():
        value, kind = arguments[name], declaration["type"]
        valid = (type(value) is bool if kind == "boolean" else
                 type(value) is int if kind == "integer" else _number(value))
        _require(valid, "invalid argument type: " + name)
        if kind != "boolean":
            _require(declaration["min"] <= value <= declaration["max"],
                     "argument out of range: " + name)
        literal = ("yes" if value else "no") if kind == "boolean" else (
            str(value) if type(value) is int else format(Decimal(str(value)), "f"))
        if "decimal_places" in declaration:
            fraction = literal.partition(".")[2].rstrip("0")
            _require(len(fraction) <= declaration["decimal_places"], "too many decimal places: " + name)
        values[name] = value
        literals[name] = literal
    return {"values": values, "literals": literals}


def list_tests(text: str | bytes, *, supported_fields: set[str]) -> dict:
    """List validated registered ids in lexical order (an empty catalog is valid)."""
    catalog = load_catalog(text, supported_fields=supported_fields)
    return {"scope": "static_catalog", "tests": sorted(catalog)}


def _select_test(text, test_id, supported_fields):
    _require(type(test_id) is str and _LABEL.fullmatch(test_id) is not None,
             "test_id must be a nonempty catalog id")
    catalog = load_catalog(text, supported_fields=supported_fields)
    _require(test_id in catalog, "unknown test id: " + test_id)
    return catalog[test_id]


def describe_test(text: str | bytes, test_id: str, *, supported_fields: set[str]) -> dict:
    """Return the v1 definition: typed bounds and all unevaluated assertions.

    Every declared parameter is required; no defaults are supplied. The returned
    definition is freshly parsed, detached from previous results and input data.
    Missing/invalid ids and unknown ids raise ValueError.
    """
    test = _select_test(text, test_id, supported_fields)
    return {"scope": "static_catalog", "test": test,
            "required_arguments": sorted(test["parameters"])}


def preflight_arguments(text: str | bytes, test_id: str, arguments: dict,
                        *, supported_fields: set[str]) -> dict:
    """Validate/encode exact arguments using bind_arguments; perform no execution.

    ValueError preserves the existing catalog/binder rejection messages. Literal
    strings are encoding data only, never an effect/console execution surface.
    """
    test = _select_test(text, test_id, supported_fields)
    return {"scope": "static_catalog", "test_id": test_id,
            **bind_arguments(test, arguments)}
