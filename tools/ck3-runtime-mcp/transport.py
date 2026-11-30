"""T1 CK3 run-file transport. Game effects and GUI sources live in bridge/.

The pending journal is written before the request file, so a crash can leave
an unknown request but cannot silently permit a second state-changing request.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import wraps
from pathlib import Path
from mod_test_dispatch import matches_payload, validate_payload, wire_fields

REQUEST_FILENAME = "ck3rt_request.txt"
TAG = "ck3rt>"
SCOPE_REFERENCE_POLICY = "scope_reference_first_entry_v1"
PULSE = "# ck3rt idle; clear staged wire readiness only\nremove_global_variable = ck3rt_wire_ready\n"
# Only the two recorded idle serializations; neither cancels UNKNOWN history.
MIGRATION_IDLE_BYTES = frozenset((
    PULSE.encode("utf-8"),
    b"# ck3rt idle; cancel any staged request\nremove_global_variable = ck3rt_wire_ready\n",
))
MIGRATION_IDLE_HASHES = frozenset(hashlib.sha256(raw).hexdigest() for raw in MIGRATION_IDLE_BYTES)
GUI_SLOT = "CK3RT_0_4_2_T4_CHECKPOINT"
GUI_HASHES = {
    "hud.gui": "1ae3f1371e0a9c43d0b62fc1c1f3a0cdbb0eab9cf08b85545556cbf3d7386312",
    "console.gui": "67b9468576c392598cb801464830feca1979f7b50be672c30866bd76961c403d",
}
HUD_ANCHOR = 'icon = {\n\tname = "timeline_widget"\n'
CONSOLE_ANCHOR = 'flowcontainer = {\n\tname = "console_window"\n'
MARKER = "# ck3rt T1 poll widget; generated for CK3 1.19.0.6"
IDENTITY = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")


class TransportError(RuntimeError):
    pass


@dataclass(frozen=True)
class Binding:
    run_id: str
    branch_id: str
    observation_id: str
    epoch: int

    def __post_init__(self) -> None:
        if not all(IDENTITY.fullmatch(x) for x in (
            self.run_id, self.branch_id, self.observation_id
        )):
            raise TransportError("run, branch and observation IDs must be 1-128 safe ASCII characters")
        if type(self.epoch) is not int or not 0 < self.epoch < 2**31:
            raise TransportError("epoch must be a positive signed 32-bit integer")


@dataclass(frozen=True)
class LocalActor:
    binding: Binding
    kind: str
    id: int
    probe_request_id: int
    source_kind: str

    def __post_init__(self) -> None:
        if not isinstance(self.binding, Binding) or self.kind != "character":
            raise TransportError("actor must be a bound character")
        if type(self.id) is not int or not 0 < self.id < 2**32:
            raise TransportError("actor ID must be a positive uint32")
        if type(self.probe_request_id) is not int or self.probe_request_id <= 0:
            raise TransportError("actor needs a positive source probe request ID")
        if self.source_kind != "telemetry":
            raise TransportError("actor must come from typed telemetry")


def _actor_data(actor: LocalActor) -> dict:
    return {"kind": actor.kind, "id": actor.id,
            "source_probe_request_id": actor.probe_request_id, "source_kind": actor.source_kind}


def _utc(value):
    result = datetime.fromisoformat(value)
    if not result.tzinfo:
        raise TransportError("actor proof requires timezone-aware original timestamps")
    return result


def _require_staging(request, script):
    if request.get("staging") != {"policy": SCOPE_REFERENCE_POLICY, "script": script}:
        raise TransportError("legacy or altered staging cannot qualify a scope reference")


def _terminal_view(result, *, prior=None):
    from observation import fold_observation
    view = fold_observation(result["terminal_evidence"], prior=prior, request_binding=result)
    if (result.get("phase") != "complete" or view.get("terminal_phase") != "complete"
            or view["evidence_blocked"] or view["identity_conflicts"]
            or not any(record["raw"].rstrip("\r\n") == result["source_line"]
                       and (event := parse_telemetry(record["raw"]))
                       and event["kind"] == "complete" and matches_request_event(result, event)
                       for record in view["transport_records"])):
        raise TransportError("actor eligibility requires the original qualified terminal record")
    return view


def _qualified_actor_source(probe, actor, *, at=None):
    """Re-fold original capture/terminal, never trust a retained positive flag."""
    from observation import fold_observation
    try:
        binding = actor.binding
        if ((probe.get("phase"), probe.get("action"), probe.get("request_id")) !=
                ("complete", 0, actor.probe_request_id)
                or probe.get("channel") != "run_file" or probe.get("operation") != "transport.probe"
                or probe.get("execution_status") != "transport_probe_complete"
                or any(probe.get(key) != getattr(binding, key) for key in
                       ("run_id", "branch_id", "observation_id", "epoch"))):
            raise TransportError("actor must come from its completed same-binding source probe")
        _require_staging(probe, compile_probe(binding.epoch, actor.probe_request_id))
        view = fold_observation(probe["source_capture"], request_binding=probe)
        view = _terminal_view(probe, prior=view)
        at = at or datetime.now(timezone.utc)
        lower = _utc(probe["submitted_at_utc"])
        typed = {"kind": "character", "id": actor.id}
        identity = view["identity_probe"]
        if (not view["sampled_interval_utc"] or view["sampled_interval_utc"]["after"] != probe["submitted_at_utc"]
                or view["typed_fields"].get("player_character") != typed
                or view["typed_fields"].get("root_character") != typed
                or identity.get("player") != typed or identity.get("root") != typed
                or identity.get("same_character") is not True
                or view["capture_eligible"] is not True
                or not lower <= _utc(view["complete_observed_at_utc"]) <= at <= datetime.now(timezone.utc)
                or not 0 <= (at - lower).total_seconds() <= 5):
            raise TransportError("actual source identity or its original five-second interval is invalid")
        return view
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
        raise TransportError("retained source proof is missing or malformed") from exc


def _check_actor_request(request, *, at=None):
    """Validate current source/predecessor proof for publish/restart consumers."""
    try:
        if (type(request.get("action")) is not int or request["action"] not in {1, 3, 4}
                or request.get("channel") != "run_file"
                or request.get("operation") != {1: "decision.invite_knights", 3: "actor.scope_probe", 4: "mod.script_test"}[request["action"]]):
            raise TransportError("actor proof belongs to another request operation")
        binding = Binding(*(request[key] for key in ("run_id", "branch_id", "observation_id", "epoch")))
        data = request["actor"]
        actor = LocalActor(binding, data["kind"], data["id"], data["source_probe_request_id"], data["source_kind"])
        if data != _actor_data(actor) or set(request["actor_proof"]) != {"probe"}:
            raise TransportError("actor proof is malformed")
        probe = request["actor_proof"]["probe"]
        source = _qualified_actor_source(probe, actor, at=at)
        submitted = _utc(request["submitted_at_utc"])
        if submitted < _utc(source["complete_observed_at_utc"]):
            raise TransportError("actor request predates its qualified source")
        if request["action"] == 3:
            script = compile_actor_probe(binding.epoch, request["request_id"], actor.id,
                                         source_request_id=actor.probe_request_id)
        elif request["action"] in {1, 4}:
            scope = request["scope_probe"]
            if (scope.get("action") != 3 or scope.get("execution_status") != "actor_scope_matched"
                    or scope.get("actor") != data or scope.get("actor_proof") != request["actor_proof"]
                    or any(scope.get(key) != request[key] for key in
                           ("run_id", "branch_id", "observation_id", "epoch"))):
                raise TransportError("decision requires its exact qualified actor predecessor")
            _check_actor_request(scope, at=_utc(scope["submitted_at_utc"]))
            terminal = _terminal_view(scope)
            if (terminal["log_generation"] != source["log_generation"]
                    or _utc(terminal["terminal_observed_at_utc"]) > submitted):
                raise TransportError("actor terminal generation or handoff time changed")
            if request['action'] == 4:
                from yu_succession import is_death_entry, checkpoint_death_fields
                if is_death_entry(request['mod_test']):
                    checkpoint_death_fields(request.get('checkpoint_readiness'), epoch=binding.epoch,
                        request_id=request['request_id'], source=source, world=request.get('checkpoint_world'))
            script = (compile_mod_script_test(binding.epoch, request["request_id"], actor.id,
                        request["mod_test"], source_request_id=scope["request_id"],
                        checkpoint_readiness=request.get('checkpoint_readiness'), scenario_world=request.get('checkpoint_world'))
                      if request["action"] == 4 else
                      compile_invite_knights(binding.epoch, request["request_id"], actor.id,
                                            source_request_id=scope["request_id"]))
        else:
            raise TransportError("actor proof belongs to an unsupported request")
        _require_staging(request, script)
        return source
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
        raise TransportError("retained actor proof is missing or malformed") from exc


def _has_actor_proof(request):
    # Any surviving component identifies modern proof, even a null/partial value.
    return request.get("action") == 4 or request.get("action") in {1, 3} and any(
        key in request for key in ("staging", "actor_proof", "scope_probe"))


def _actor_halves(actor_id: int) -> tuple[int, int]:
    return divmod(actor_id, 65536)


def compile_probe(epoch: int, request_id: int) -> str:
    return _compile_request(epoch, request_id, 0)


def _compile_request(epoch: int, request_id: int, action: int, actor_id: int = 0,
                     *, source_request_id: int | None = None, mod_test: dict | None = None,
                     checkpoint_readiness: dict | None = None, scenario_world: dict | None = None) -> str:
    if type(epoch) is not int or type(request_id) is not int:
        raise TransportError("epoch and request_id must be integers")
    if not (0 < epoch < 2**31 and 0 < request_id < 2**31):
        raise TransportError("epoch and request_id must be positive signed 32-bit integers")
    if action not in {0, 1, 2, 3, 4} or (action in {0, 2}) != (actor_id == 0):
        raise TransportError("request action and actor do not match")
    if type(actor_id) is not int or not 0 <= actor_id < 2**32:
        raise TransportError("actor ID must be a uint32")
    if action in {1, 3, 4} and (type(source_request_id) is not int
                            or not 0 < source_request_id < request_id):
        raise TransportError("actor staging requires its exact earlier source request")
    hi, lo = _actor_halves(actor_id)
    fields = {"epoch": epoch, "id": request_id, "action": action,
              "actor_hi": hi, "actor_lo": lo}
    base_fields = dict(fields)
    if action == 4:
        fields.update(wire_fields(mod_test))
        from yu_succession import is_death_entry, checkpoint_death_fields
        if is_death_entry(mod_test):
            fields.update(checkpoint_death_fields(checkpoint_readiness, epoch=epoch, request_id=request_id, world=scenario_world))
        elif checkpoint_readiness is not None:
            raise TransportError('completed Load context belongs only to the fixed death entries')
    elif mod_test is not None:
        raise TransportError("Mod payload belongs only to action4")
    script_values = dict(fields)
    if action == 4 and 'p_value' in fields:
        from runtime_debug import render_native_value

        script_values['p_value'] = render_native_value(mod_test['definition'], fields['p_value'])
    def match(prefix, values):
        return " ".join(f"exists = global_var:{prefix}_{key} global_var:{prefix}_{key} = {value}"
                        for key, value in values.items())

    lines = ["# ck3rt v1 request; GUI-local player consumes this committed slot",
             "remove_global_variable = ck3rt_wire_ready",
              f"if = {{ limit = {{ NOT = {{ AND = {{ {match('ck3rt_diag_run', script_values)} }} }} }}"]
    if action in {1, 4}:
        predecessor = {**base_fields, "id": source_request_id, "action": 3}
        # Carry the first actor object's reference, never a later diagnostic ROOT.
        lines += [f"    if = {{ limit = {{ NOT = {{ AND = {{ {match('ck3rt_diag_run', predecessor)} "
                  "exists = global_var:ck3rt_diag_run_actor } } }",
                  "        remove_global_variable = ck3rt_diag_run_actor", "    }"]
    else:
        lines.append("    remove_global_variable = ck3rt_diag_run_actor")
    if action == 3:
        predecessor = {"epoch": epoch, "id": source_request_id, "action": 0,
                       "actor_hi": 0, "actor_lo": 0}
        # Save the source object BEFORE clearing the previous request's diagnostics.
        # Scope entry and value=this are source-supported; actual run-context copying
        # remains subject to the separate CK3 engine qualification.
        lines += [f"    if = {{ limit = {{ {match('ck3rt_diag_enter', predecessor)} "
                  "exists = global_var:ck3rt_diag_root }",
                  "        global_var:ck3rt_diag_root = {",
                  "            set_global_variable = { name = ck3rt_diag_run_actor value = this }",
                  "        }", "    }"]
    # Commit even a missing capture: SAME-request stages cannot heal from another ROOT.
    for key, value in script_values.items():
        lines += [f"    set_global_variable = {{ name = ck3rt_diag_run_{key} value = {value} }}",
                  f"    remove_global_variable = ck3rt_diag_enter_{key}"]
    lines += ["    remove_global_variable = ck3rt_diag_root",
              '    debug_log = "ck3rt_diag> v=5 stage=staged ' +
              " ".join(f"{key}={value}" for key, value in fields.items()) + '"', "}"]
    if action != 2:
        lines.append(f"if = {{ limit = {{ NOT = {{ AND = {{ {match('ck3rt_diag_enter', base_fields if action == 4 else fields)} }} }} }}")
    lines += [f"    remove_global_variable = ck3rt_wire_{key}" for key in (*fields, "actor")]
    lines += [f"    set_global_variable = {{ name = ck3rt_wire_{key} value = {value} }}"
              for key, value in script_values.items()]
    if actor_id:
        lines += ["    if = { limit = { exists = global_var:ck3rt_diag_run_actor }",
                  "        global_var:ck3rt_diag_run_actor = {",
                  "            set_global_variable = { name = ck3rt_wire_actor value = this }",
                  "        }", "    }"]
    lines.append("    set_global_variable = { name = ck3rt_wire_ready value = 1 }")
    if action != 2:
        lines.append("}")
    return "\n".join(lines) + "\n"


def _compile_actor_request(epoch: int, request_id: int, actor_id: int, action: int,
                           source_request_id: int) -> str:
    return _compile_request(epoch, request_id, action, actor_id,
                            source_request_id=source_request_id)


def compile_invite_knights(epoch: int, request_id: int, actor_id: int, *, source_request_id: int) -> str:
    return _compile_actor_request(epoch, request_id, actor_id, 1, source_request_id)


def compile_actor_probe(epoch: int, request_id: int, actor_id: int, *, source_request_id: int) -> str:
    return _compile_actor_request(epoch, request_id, actor_id, 3, source_request_id)


def compile_mod_script_test(epoch, request_id, actor_id, mod_test, *, source_request_id,
                            checkpoint_readiness=None, scenario_world=None):
    return _compile_request(epoch, request_id, 4, actor_id,
                            source_request_id=source_request_id, mod_test=validate_payload(mod_test),
                            checkpoint_readiness=checkpoint_readiness, scenario_world=scenario_world)


def compile_rebind(epoch: int, request_id: int) -> str:
    return _compile_request(epoch, request_id, 2)


def _atomic_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    if temporary.exists():
        raise TransportError(f"stale temporary file requires inspection: {temporary}")
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _number(raw: str | None) -> int | None:
    if not isinstance(raw, str) or len(raw) > 64:
        return None
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None
    return int(value) if (value.is_finite() and -(2**63) <= value < 2**63
                         and value == value.to_integral_value()) else None


def mod_test_rejection_phase(event: dict) -> str:
    """Only known pre-entry guards can attest that an action4 entry was not called."""
    from yu_succession import ENTRIES
    code = _number(event.get('failure_code'))
    readiness_refusal = (code == 15 and _number(event.get('dispatch')) == 2
        and any((_number(event.get('test')), event.get('effect')) == ENTRIES[name]
                for name in ('yu.succession.cheng', 'yu.succession.crown')))
    return "rejected" if (event.get("reason") == "mod_test_refused"
        and event.get("entry_invoked") == "0"
        and (code in {10, 11, 12, 13} or readiness_refusal)) else "unknown"


def _preentry_reject(request, event):
    return (request.get('preentry_policy') is not None and request.get('action') == 4
            and event.get('kind') == 'reject' and event.get('failure_code') == '12'
            and event.get('entry_invoked') == '0')


def matches_request_event(request: dict, event: dict) -> bool:
    """The same wire identity predicate for T1 and T2 terminal witnesses."""
    kind, action = event.get("kind"), request.get("action")
    if kind not in {"ack", "complete", "reject"} or action not in {0, 1, 2, 3, 4}:
        return False
    if (_number(event.get("epoch")), _number(event.get("req"))) != (
        request.get("epoch"), request.get("request_id")
    ):
        return False
    wire_action = _number(event.get("action"))
    if wire_action != action and not (kind == "ack" and action == 0 and "action" not in event):
        return False
    if action in {1, 3, 4}:
        actor = request.get("actor") or {}
        if (actor.get("kind") != "character" or type(actor.get("id")) is not int
                or not 0 < actor["id"] < 2**32
                or (_number(event.get("actor_hi")), _number(event.get("actor_lo"))) != _actor_halves(actor["id"])):
            return False
    if _preentry_reject(request, event):
        from runtime_debug import preentry_matches
        return preentry_matches(request, event)
    if action == 4 and kind in {"complete", "reject"} and not matches_payload(request.get("mod_test"), event):
        return False
    if kind == "reject":
        return bool(event.get("reason"))
    if kind == "complete":
        return (event.get("status") == {0: "probe", 1: "entry_invoked", 2: "rebound", 3: "actor_scope", 4: "mod_test_invoked"}[action]
                and (action not in {1, 4} or event.get("entry_invoked") == "1"))
    return True


def parse_telemetry(line: str) -> dict[str, str] | None:
    marker = line.find(TAG)
    if marker < 0:
        return None
    fields = {}
    for item in line[marker + len(TAG):].strip().split():
        if item.count("=") != 1:
            return None
        key, value = item.split("=", 1)
        if key in fields:
            return None
        fields[key] = value
    if fields.get("v") != "1" or fields.get("kind") not in {"hb", "ack", "complete", "reject"}:
        return None
    return fields


@contextmanager
def _slot_lock(slot_path):
    lock = slot_path.with_name(slot_path.name + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as error:
        raise TransportError(f"request slot in use or stale lock requires inspection: {lock}") from error
    try:
        os.close(fd)
        yield
    finally:
        lock.unlink()


def _exclusive(method):
    @wraps(method)
    def run(self, *args, **kwargs):
        with _slot_lock(self.slot_path):
            self.state = self._load(locked=True)
            owner = self.slot["owner"]
            if owner and owner["journal"] != self.owner_key:
                raise TransportError("shared request slot has another unresolved owner; reconcile that owner")
            if not self.slot_path.exists():
                expected_state = deepcopy(self.state)
                self._save()
                expected_slot = deepcopy(self.slot)
                self.state = self._load(locked=True)
                if self.state != expected_state or self.slot != expected_slot:
                    raise TransportError("fresh slot seed readback changed; preserve its durable state")
            return method(self, *args, **kwargs)
    return run


def _migration_path(value, *, absent=False):
    path = Path(value)
    if (not path.is_absolute() or str(path).startswith("\\\\")
            or any(":" in part for part in path.parts[1:])
            or os.path.normcase(str(path)) != os.path.normcase(str(path.resolve()))):
        raise TransportError("migration paths must be explicit canonical local paths")
    for part in reversed((path.parent, *path.parent.parents)):
        info = part.lstat()
        if (not stat.S_ISDIR(info.st_mode) or part.is_symlink()
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise TransportError("migration path has a non-directory or reparse ancestor")
    if absent:
        if path.exists() or path.is_symlink():
            raise TransportError("migration destination already exists")
    else:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise TransportError("migration input must be a plain single-link file")
    return path


def _migration_bytes(path):
    path = _migration_path(path)
    before = path.stat()
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        raw = stream.read(2_000_001)
        after = os.fstat(stream.fileno())
    key = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    if len(raw) > 2_000_000 or not key(before) == key(opened) == key(after) == key(path.stat()):
        raise TransportError("migration input is oversized or changed during read")
    return raw


def _migration_json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise TransportError("duplicate migration JSON key")
            result[key] = value
        return result
    def constant(value):
        raise TransportError("non-finite migration JSON value")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)


def _migration_input(ref):
    if (not isinstance(ref, dict) or set(ref) != {"path", "sha256"}
            or not isinstance(ref["path"], str) or not isinstance(ref["sha256"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", ref["sha256"])):
        raise TransportError("migration input requires canonical path and exact SHA-256")
    raw = _migration_bytes(ref["path"])
    if hashlib.sha256(raw).hexdigest() != ref["sha256"]:
        raise TransportError("migration input SHA-256 changed")
    return raw


def _retired_state(state, slot_key):
    required = {"v", "last_request_id", "pending", "last_result", "active_binding",
                "requires_rebind", "sealed_unknown"}
    optional = {"closed_branch", "slot_key", "rejected_results", "transport_observation", "heartbeat_seq"}
    if (not isinstance(state, dict) or not required <= state.keys() or type(state["v"]) is not int
            or state.keys() - required - optional or state["v"] != 1 or state["pending"] is not None
            or type(state["requires_rebind"]) is not bool or state.get("slot_key", slot_key) != slot_key
            or type(state["last_request_id"]) is not int or not 0 < state["last_request_id"] < 2**31
            or not isinstance(state["sealed_unknown"], list)
            or not isinstance(state.get("rejected_results", []), list)
            or (state.get("transport_observation") is not None and not isinstance(state["transport_observation"], dict))):
        raise TransportError("legacy history is malformed or has unresolved pending")
    records = state["sealed_unknown"] + ([state["last_result"]] if state["last_result"] is not None else [])
    for record in records:
        if not isinstance(record, dict):
            raise TransportError("legacy history contains an invalid request")
        Binding(*(record[key] for key in ("run_id", "branch_id", "observation_id", "epoch")))
        if (type(record.get("request_id")) is not int or not 0 < record["request_id"] <= state["last_request_id"]
                or record.get("phase") not in {"unknown", "complete", "rejected"}
                or record.get("channel") not in {"run_file", "gui"}
                or (record.get("channel") == "run_file" and (type(record.get("action")) is not int
                    or record["action"] not in {0, 1, 2, 3}))):
            raise TransportError("legacy request identity or high-water is inconsistent")
    if any(record.get("phase") != "unknown" or record.get("reason") != "old_branch_closed"
           for record in state["sealed_unknown"]):
        raise TransportError("legacy UNKNOWN must retain its original explicit seal")
    if state["last_result"] is not None and state["last_result"]["phase"] not in {"complete", "rejected"}:
        raise TransportError("legacy last result is unresolved")
    if state["requires_rebind"]:
        closed = state.get("closed_branch")
        if not isinstance(closed, dict) or state["active_binding"] is not None or not state["sealed_unknown"]:
            raise TransportError("legacy UNKNOWN lacks its original closed branch and seal")
        Binding(closed["run_id"], closed["branch_id"], "retired", closed["epoch"])
        if any(state["sealed_unknown"][-1][key] != closed[key] for key in ("run_id", "branch_id", "epoch")):
            raise TransportError("legacy seal and closed branch differ")
    else:
        active, terminal = state["active_binding"], state["last_result"]
        if (not isinstance(active, dict) or terminal is None or state["sealed_unknown"]
                or any(active.get(key) != terminal[key] for key in ("run_id", "branch_id", "epoch"))):
            raise TransportError("unsealed legacy binding has no matching recorded terminal")
    return state


def _migration_history(item, slot_key):
    if not isinstance(item, dict) or set(item) != {"journal", "journal_copy", "profile_copy", "retire_binding"}:
        raise TransportError("legacy history needs journal/profile provenance and exact binding retirement")
    journal = _migration_path(item["journal"]["path"])
    if journal == _migration_path(item["journal_copy"]["path"]):
        raise TransportError("legacy history needs a separate immutable journal copy")
    for lock in (journal.with_name(journal.name + ".lock"), journal.with_suffix(".lock"),
                 journal.with_name(journal.name.removesuffix(".transport.json") + ".lock")):
        if lock.exists() or lock.is_symlink():
            raise TransportError("legacy history has an unresolved journal/profile lock")
    if journal.with_name(journal.name + ".tmp").exists() or journal.with_name(journal.name + ".tmp").is_symlink():
        raise TransportError("legacy journal has partial state")
    state = _retired_state(_migration_json(_migration_input(item["journal"])), slot_key)
    snapshot = _migration_json(_migration_input(item["journal_copy"]))
    if isinstance(snapshot, dict) and "journal" in snapshot:
        if os.path.normcase(snapshot.get("journal_path", "")) != os.path.normcase(str(journal)):
            raise TransportError("saved legacy envelope belongs to another journal")
        snapshot = snapshot["journal"]  # Existing T8 preflight capture format; no generic selectors.
    if snapshot != state:
        raise TransportError("legacy journal and immutable provenance differ")
    profile = _migration_json(_migration_input(item["profile_copy"]))
    witness = state["sealed_unknown"][-1] if state["requires_rebind"] else state["last_result"]
    binding = {key: witness[key] for key in ("run_id", "branch_id", "epoch")}
    expected = item["retire_binding"]
    if not isinstance(expected, dict) or set(expected) != {"run_id", "branch_id", "epoch"}:
        raise TransportError("retirement requires the exact legacy binding")
    Binding(expected["run_id"], expected["branch_id"], "retired", expected["epoch"])
    if not isinstance(profile, dict):
        raise TransportError("immutable legacy profile must be an object")
    Binding(*(profile[key] for key in ("run_id", "branch_id", "observation_id", "epoch")))
    if (item["retire_binding"] != binding or not isinstance(profile, dict) or type(profile.get("version")) is not int
            or profile["version"] != 1
            or any(profile.get(key) != witness[key] for key in ("run_id", "branch_id", "observation_id", "epoch"))
            or not Path(profile["ck3_user_dir"]).is_absolute()
            or os.path.normcase(str((Path(profile["ck3_user_dir"]) / "run" / REQUEST_FILENAME).resolve())) != slot_key):
        raise TransportError("immutable legacy profile does not bind this target and retired request")
    return state


def _migration_contract(migration):
    keys = {"v", "target", "journal", "profile_sha256", "last_request_id", "legacy_journals",
            "disposition", "inventory_complete", "no_competing_writer", "count0"}
    if (not isinstance(migration, dict) or set(migration) != keys or type(migration["v"]) is not int
            or migration["v"] != 1 or migration["disposition"] != "retire_closed_history_no_replay"
            or migration["inventory_complete"] is not True or migration["no_competing_writer"] is not True
            or type(migration["last_request_id"]) is not int or not 0 < migration["last_request_id"] < 2**31
            or not isinstance(migration["legacy_journals"], list) or not migration["legacy_journals"]
            or not isinstance(migration["profile_sha256"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", migration["profile_sha256"])):
        raise TransportError("migration requires exact inputs, complete inventory and explicit history retirement")


class Transport:
    """One pending request. Ingest only fresh same-run debug lines supplied by T2."""

    def __init__(self, ck3_user_dir: Path, journal_path: Path) -> None:
        self._paths(ck3_user_dir, journal_path)
        self.state = self._load()

    def _paths(self, ck3_user_dir, journal_path):
        self.logical_request = ck3_user_dir / "run" / REQUEST_FILENAME
        self.request_path = self.logical_request.resolve()
        self.run_dir = self.request_path.parent
        self.slot_key = os.path.normcase(str(self.request_path))
        self.slot_path = self.request_path.with_name(self.request_path.name + ".slot.json")
        self.logical_journal_path = journal_path.absolute()
        self.journal_path = journal_path.resolve()
        self.owner_key = os.path.normcase(str(self.journal_path))

    @classmethod
    def migrate_legacy_slot(cls, ck3_user_dir, journal_path, migration):
        """Explicit Count0 maintenance; never seal, resolve, rebind or publish a request."""
        self = cls.__new__(cls)
        self._paths(ck3_user_dir, journal_path)
        _migration_contract(migration)
        if (os.path.normcase(str(self.logical_request)) != self.slot_key
                or os.path.normcase(migration["target"]["path"]) != self.slot_key
                or os.path.normcase(migration["journal"]) != self.owner_key):
            raise TransportError("migration target or journal alias/drift")
        _migration_path(self.journal_path, absent=True)
        if _migration_input(migration["target"]) not in MIGRATION_IDLE_BYTES:
            raise TransportError("migration target is not the exact idle bytes")
        with _slot_lock(self.slot_path):
            if any(path.exists() or path.is_symlink() for path in (
                    self.slot_path, self.slot_path.with_name(self.slot_path.name + ".tmp"),
                    self.journal_path, self.journal_path.with_name(self.journal_path.name + ".lock"),
                    self.journal_path.with_name(self.journal_path.name + ".tmp"),
                    self.request_path.with_name(self.request_path.name + ".tmp"))):
                raise TransportError("migration refuses an existing ledger/journal or partial state; never retries it")
            count0 = _migration_json(_migration_input(migration["count0"]))
            if not isinstance(count0, dict):
                raise TransportError("Count0 receipt must be an object")
            captured = datetime.fromisoformat(count0["observedUtc"].replace("Z", "+00:00"))
            if (count0.get("querySucceeded") is not True or type(count0.get("ck3Count")) is not int
                    or count0["ck3Count"] != 0 or not captured.tzinfo
                    or not 0 <= (datetime.now(timezone.utc) - captured).total_seconds() <= 5
                    or not isinstance(count0.get("processes"), list)
                    or any(not isinstance(p, dict) or str(p.get("Name", "")).casefold() == "ck3.exe"
                           for p in count0["processes"])):
                raise TransportError("migration needs a successful supplied global Count0 receipt within five seconds")
            retired = {}
            for item in migration["legacy_journals"]:
                state = _migration_history(item, self.slot_key)
                path = _migration_path(item["journal"]["path"])
                key = os.path.normcase(str(path))
                if path.parent != self.journal_path.parent or key == self.owner_key or key in retired:
                    raise TransportError("legacy journal inventory aliases another journal or destination")
                if state["last_request_id"] > migration["last_request_id"]:
                    raise TransportError("migration cannot reduce the legacy request-ID high-water")
                retired[key] = state
            # Recheck the canonical target and idle bytes under the same existing slot lock.
            if (os.path.normcase(str(self.logical_request.resolve())) != self.slot_key
                    or _migration_input(migration["target"]) not in MIGRATION_IDLE_BYTES):
                raise TransportError("migration target changed before commit")
            if not 0 <= (datetime.now(timezone.utc) - captured).total_seconds() <= 5:
                raise TransportError("Count0 receipt aged out before migration commit")
            self.state = self._fresh_state()
            self.state["last_request_id"] = migration["last_request_id"]
            self.slot = {"v": 2, "slot_key": self.slot_key, "owner": None, "journals": {},
                         "last_request_id": migration["last_request_id"],
                         "retired_journals": retired, "migration": deepcopy(migration)}
            self._save()
        return {"status": "MIGRATED", "slot_key": self.slot_key, "last_request_id": self.slot["last_request_id"],
                "retired_journals": sorted(retired), "request_published": False, "runtime_verified": False}

    def _check_retired(self, slot):
        retired = slot.get("retired_journals", {})
        if not isinstance(retired, dict) or set(retired) & slot["journals"].keys():
            raise TransportError("retired history cannot own an active journal")
        if not retired and "migration" not in slot:
            return
        migration = slot["migration"]
        _migration_contract(migration)
        target = migration["target"]
        if (not isinstance(target, dict) or set(target) != {"path", "sha256"}
                or os.path.normcase(target["path"]) != self.slot_key
                or target["sha256"] not in MIGRATION_IDLE_HASHES
                or not 0 < migration["last_request_id"] <= slot["last_request_id"]):
            raise TransportError("retired provenance is malformed")
        _migration_input(migration["count0"])  # Historical receipt integrity, not a current Count0 assertion.
        checked = {}
        for item in migration["legacy_journals"]:
            key = os.path.normcase(str(_migration_path(item["journal"]["path"])))
            state = _migration_history(item, self.slot_key)
            if key in checked or state["last_request_id"] > migration["last_request_id"]:
                raise TransportError("retired high-water or inventory is inconsistent")
            checked[key] = state
        if checked != retired:
            raise TransportError("retired UNKNOWN history and immutable provenance differ")
        if self.owner_key in retired:
            raise TransportError("retired legacy journal is immutable and cannot rebind or replay")
        key = os.path.normcase(migration["journal"])
        if os.path.normcase(str(_migration_path(migration["journal"]))) != key or key in retired:
            raise TransportError("migration mirror path changed or became retired")
        mirror = slot["journals"].get(key)
        if mirror is None or _migration_json(_migration_bytes(migration["journal"])) != mirror:
            raise TransportError("migration ledger/mirror is partial; explicit inspection required")

    def _fresh_state(self) -> dict:
        return {"v": 1, "slot_key": self.slot_key, "last_request_id": 0,
                "pending": None, "last_result": None, "active_binding": None,
                "requires_rebind": False, "sealed_unknown": [], "rejected_results": [],
                "transport_observation": None}

    def _load(self, *, locked: bool = False) -> dict:
        if os.path.normcase(str(self.logical_request.resolve())) != self.slot_key:
            raise TransportError("request target changed; inspect the binding before recovery")
        if self.journal_path.with_name(self.journal_path.name + ".lock").exists():
            raise TransportError("legacy journal lock requires inspection")
        if self.slot_path.exists():
            slot = json.loads(self.slot_path.read_text(encoding="utf-8"))
            if (not isinstance(slot, dict) or slot.get("v") != 2 or slot.get("slot_key") != self.slot_key
                    or "owner" not in slot
                    or type(slot.get("last_request_id")) is not int
                    or not 0 <= slot["last_request_id"] < 2**31
                    or not isinstance(slot.get("journals"), dict)):
                raise TransportError("shared slot ledger is invalid or belongs to another target")
            owner = slot.get("owner")
            if owner is not None and (not isinstance(owner, dict)
                    or not isinstance(owner.get("journal"), str)
                    or owner.get("journal") not in slot["journals"]
                    or not (isinstance(owner.get("request"), dict)
                            or owner.get("barrier") == "sealed_unknown")):
                raise TransportError("shared slot ownership requires inspection")
            for key, record in slot["journals"].items():
                if (not isinstance(record, dict) or not self._fresh_state().keys() <= record.keys()
                        or record.get("v") != 1 or record.get("slot_key") != self.slot_key
                        or type(record.get("last_request_id")) is not int
                        or not 0 <= record["last_request_id"] <= slot["last_request_id"]
                        or type(record.get("requires_rebind")) is not bool
                        or not isinstance(record.get("sealed_unknown"), list)
                        or not isinstance(record.get("rejected_results"), list)
                        or ((record["requires_rebind"] or record["sealed_unknown"])
                            and (not owner or owner["journal"] != key))
                        or (record.get("pending") is not None and (
                            not owner or owner["journal"] != key or owner["request"] != record["pending"]))):
                    raise TransportError("shared slot journal or pending ownership is inconsistent")
            self._check_retired(slot)
            state = slot["journals"].get(self.owner_key)
            if state is not None:
                if (not self.journal_path.exists()
                        or json.loads(self.journal_path.read_text(encoding="utf-8")) != state):
                    raise TransportError("journal mirror and shared ownership differ; explicit inspection required")
            elif self.journal_path.exists():
                raise TransportError("unowned legacy journal requires explicit migration")
            self.slot = slot
            return deepcopy(state) if state is not None else self._fresh_state()
        # The run directory is shared with unrelated scripts. Recheck the
        # reserved transport leaves under the slot lock before seeding.
        lock = self.slot_path.with_name(self.slot_path.name + ".lock")
        reserved = (
            self.logical_request, self.request_path, self.slot_path,
            self.logical_journal_path, self.journal_path,
            self.request_path.with_name(self.request_path.name + ".tmp"),
            self.slot_path.with_name(self.slot_path.name + ".tmp"),
            self.journal_path.with_name(self.journal_path.name + ".tmp"),
            self.journal_path.with_name(self.journal_path.name + ".lock"),
        )
        if (any(os.path.lexists(path) for path in reserved)
                or (not locked and os.path.lexists(lock))):
            raise TransportError("unowned legacy request target requires explicit migration")
        self.slot = {"v": 2, "slot_key": self.slot_key, "last_request_id": 0,
                     "owner": None, "journals": {}}
        return self._fresh_state()

    def _save(self) -> None:
        # ponytail: retain per-journal history in this small ledger; explicit migration if it grows large.
        owner = self.slot["owner"]
        if owner and owner["journal"] == self.owner_key and self.state["pending"] is not None:
            owner["request"] = deepcopy(self.state["pending"])
        self.slot["journals"][self.owner_key] = deepcopy(self.state)
        # The authoritative owner is durable first; partial mirror writes fail closed on restart.
        _atomic_text(self.slot_path, json.dumps(self.slot, sort_keys=True) + "\n")
        _atomic_text(self.journal_path, json.dumps(self.state, sort_keys=True) + "\n")

    def _next_id(self, game_last_request_id: int = 0) -> int:
        self._check_cold_context()
        if self.state["pending"] is not None or (self.slot["owner"] and self.slot["owner"].get("request")):
            raise TransportError("previous slot request unresolved; reconcile it before sending another")
        request_id = max(self.slot["last_request_id"], game_last_request_id) + 1
        if request_id >= 2**31:
            raise TransportError("request ID space exhausted; explicit migration required")
        return request_id

    def _own(self, pending: dict) -> None:
        self.state["last_request_id"] = self.slot["last_request_id"] = pending["request_id"]
        self.state["pending"] = pending
        self.slot["owner"] = {"journal": self.owner_key, "request": deepcopy(pending)}

    def _finish_idle(self) -> None:
        owner = self.slot["owner"]
        if not owner or owner["journal"] != self.owner_key:
            raise TransportError("idle restoration requires this journal's durable ownership")
        request = owner.get("request")
        if request:
            result = self.state["last_result"]
            sealed = self.state["sealed_unknown"][-1] if self.state["sealed_unknown"] else None
            witness = sealed if self.state["requires_rebind"] and owner.get("barrier") else result
            if (not witness or any(request.get(key) != witness.get(key) for key in (
                    "run_id", "branch_id", "observation_id", "epoch", "request_id", "action",
                    "actor", "operation", "channel", "submitted_at_utc",
                    "staging", "actor_proof", "scope_probe", "preentry_policy", "gui_modal_block"))
                    or witness.get("phase") not in {"complete", "rejected", "unknown"}
                    or (witness.get("phase") == "unknown" and not owner.get("barrier"))):
                raise TransportError("idle restoration has no matching durable terminal or explicit seal")
            if witness["phase"] != "unknown":
                if witness.get('channel') == 'gui' and witness.get('operation') in {'owned_save', 'owned_mark_b', 'owned_load'}:
                    from clock_and_saves import checkpoint_result
                    terminal = checkpoint_result(request, witness['checkpoint_frames'], acquire=False)
                    if terminal is None or terminal['phase'] != 'complete' or terminal['source_line'] != witness.get('source_line'):
                        raise TransportError('owned checkpoint terminal lacks original complete native evidence')
                    _atomic_text(self.request_path, PULSE)
                    self.slot['owner'] = None if not self.state['sealed_unknown'] and not self.state['requires_rebind'] else {'journal': self.owner_key, 'request': None, 'barrier': 'sealed_unknown'}
                    self._save()
                    return
                if witness.get('channel') == 'gui' and witness.get('operation') in {'pause_to', 'advance_days', 'native_save_guard'}:
                    from clock_and_saves import gui_result, native_guard_result
                    decoder = native_guard_result if witness['operation'] == 'native_save_guard' else gui_result
                    terminal = decoder(witness['terminal_evidence'], request)
                    if (terminal is None or any(terminal[key] != witness.get(key)
                            for key in ('phase', 'execution_status', 'source_line'))
                            or (terminal['phase'] == 'rejected' and terminal['reason'] != witness.get('reason'))):
                        raise TransportError('GUI terminal lacks matching original native evidence')
                    _atomic_text(self.request_path, PULSE)
                    self.slot['owner'] = ({'journal': self.owner_key, 'request': None, 'barrier': 'sealed_unknown'}
                        if self.state['sealed_unknown'] or self.state['requires_rebind'] else None)
                    self._save()
                    return
                if _has_actor_proof(request) or _has_actor_proof(witness):
                    _check_actor_request(witness, at=_utc(witness["submitted_at_utc"]))
                if request.get('event_context') and witness['phase'] == 'complete':
                    import runtime_event

                    receipt = self.state.get('event_receipts', {}).get(str(request['request_id']))
                    if (not receipt
                            or any(receipt['request'].get(key) != request.get(key) for key in (
                                *runtime_event.IDENTITY, 'request_id', 'actor', 'submitted_at_utc',
                                'deadline_at_utc', 'event_context', 'event_generation', 'event_selection'))
                            or runtime_event.project(receipt['captures'], receipt['request']) != receipt['event_result']
                            or receipt['event_result']['status'] not in runtime_event.TERMINAL_STATUSES
                            or receipt['event_result'] != witness.get('event_result')):
                        raise TransportError('event idle restoration requires the original native terminal evidence')
                if request.get('preentry_policy') or witness.get('preentry_terminal') is True:
                    event = parse_telemetry(witness.get('source_line') or '') or {}
                    if witness.get('preentry_terminal') is True or _preentry_reject(request, event):
                        from runtime_debug import preentry_result
                        proof = preentry_result((), request=request, terminal=witness)
                        if proof.get('preentry_terminal_verified') is not True:
                            raise TransportError('pre-entry rejection lacks its original terminal proof')
                from observation import fold_observation
                evidence = witness.get("terminal_evidence")
                terminal = fold_observation(evidence, request_binding=request) if isinstance(evidence, dict) else {}
                if (terminal.get("terminal_verified") is not True
                        or terminal.get("terminal_phase") != witness["phase"]
                        or not any(record["raw"].rstrip("\r\n") == witness["source_line"]
                            and (event := parse_telemetry(record["raw"]))
                            and event["kind"] == {"complete": "complete", "rejected": "reject"}[witness["phase"]]
                            and matches_request_event(request, event)
                            for record in terminal.get("transport_records", []))):
                    raise TransportError("durable terminal is unresolved/UNKNOWN or lacks verified T2 provenance; explicit inspection required")
        _atomic_text(self.request_path, PULSE)
        self.slot["owner"] = ({"journal": self.owner_key, "request": None, "barrier": "sealed_unknown"}
                              if self.state["sealed_unknown"] or self.state["requires_rebind"] else None)
        self._save()

    def _identity(self) -> dict | None:
        source = self.state["active_binding"] or self.state["pending"] or self.state["last_result"]
        return ({key: source[key] for key in ("run_id", "branch_id", "epoch")} if source else None)

    def _retain_event_terminal(self, terminal, projection):
        fields = ('run_id', 'branch_id', 'observation_id', 'epoch', 'request_id', 'actor',
                  'submitted_at_utc', 'deadline_at_utc', 'event_context', 'event_generation', 'event_selection')
        receipt = {'request': {key: terminal[key] for key in fields},
                   'phase': terminal['phase'], 'event_result': projection,
                   'captures': terminal['event_captures'],
                   'application_evidence': terminal['terminal_evidence']}
        self.state.setdefault('event_receipts', {})[str(terminal['request_id'])] = deepcopy(receipt)
        terminal['event_result'] = projection
        terminal.pop('event_application_terminal', None)
        terminal.pop('event_captures', None)

    def _check_binding(self, binding: Binding) -> None:
        self._check_cold_context(binding)
        if self.state["requires_rebind"]:
            raise TransportError("old branch sealed; explicit game rebind required")
        current = self._identity()
        wanted = {"run_id": binding.run_id, "branch_id": binding.branch_id, "epoch": binding.epoch}
        if current is not None and current != wanted:
            raise TransportError("run, branch or epoch changed without sealing and rebind")

    def cold_history(self, binding: Binding, state=None):
        """Validate settled current context before storing it as inactive launch provenance."""
        state = self.state if state is None else state
        try:
            wanted = {key: getattr(binding, key) for key in ("run_id", "branch_id", "observation_id", "epoch")}
            if (not isinstance(state, dict) or not self._fresh_state().keys() <= state.keys()
                    or state["v"] != 1 or state["slot_key"] != self.slot_key
                    or state["pending"] is not None or state["requires_rebind"] is not False or state["sealed_unknown"]
                    or type(state["last_request_id"]) is not int):
                raise TransportError("cold handoff cannot detach unresolved or malformed transport history")
            if all(state[key] is None for key in ("active_binding", "last_result", "transport_observation")):
                return None
            result, view = state["last_result"], state["transport_observation"]
            if (not isinstance(result, dict) or result.get("phase") not in {"complete", "rejected"}
                    or result.get("channel") != "run_file" or type(result.get("action")) is not int
                    or result["action"] not in {0, 1, 2, 3, 4}
                    or type(result.get("request_id")) is not int or result["request_id"] != state["last_request_id"]
                    or any(result.get(key) != value for key, value in wanted.items())
                    or state["active_binding"] != {key: wanted[key] for key in ("run_id", "branch_id", "epoch")}
                    or not isinstance(view, dict) or any(view.get(key) != wanted[key] for key in ("run_id", "branch_id", "epoch"))):
                raise TransportError("cold handoff requires the same-binding settled request and original observation")
            # Older settled records have neither field. Preserve them as inactive
            # history, without inventing current publication/actor eligibility.
            # Any retained current-format proof still has to pass its full check.
            if "staging" in result or "actor_proof" in result:
                if result["action"] in {1, 3, 4}:
                    _check_actor_request(result, at=_utc(result["submitted_at_utc"]))
                elif result["action"] == 0:
                    _require_staging(result, compile_probe(binding.epoch, result["request_id"]))
            from observation import fold_observation
            terminal = fold_observation(result["terminal_evidence"], request_binding=result)
            if (terminal["capture_eligible"] is not True or terminal.get("terminal_phase") != result["phase"]
                    or view.get("log_generation") != terminal["log_generation"]
                    or not any(record["raw"].rstrip("\r\n") == result["source_line"]
                               and (event := parse_telemetry(record["raw"]))
                               and event["kind"] == {"complete": "complete", "rejected": "reject"}[result["phase"]]
                               and (result["phase"] != "rejected" or event.get("reason") == result.get("reason"))
                               and matches_request_event(result, event) for record in terminal["transport_records"])):
                raise TransportError("cold handoff terminal lacks original eligible matching provenance")
            return deepcopy(state)
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
            raise TransportError("cold handoff history or terminal proof is incomplete") from exc

    def _cold_plan(self, receipt_path, receipt):
        previous = receipt["previous_transport"]
        binding = Binding(*(receipt["transport_binding"][key] for key in ("run_id", "branch_id", "observation_id", "epoch")))
        if receipt["transport_journal"] != self.owner_key or self.cold_history(binding, previous) is None:
            raise TransportError("cold transport receipt belongs to another or unused journal")
        return {**deepcopy(previous), "last_result": None, "transport_observation": None,
                "cold_handoff": {"attempt": receipt["session"]["launch"]["desktop"], "receipt": str(receipt_path)}}

    def commit_cold_handoff(self, receipt_path, receipt):
        """Existing caller holds the slot lock; the full old journal is already durable in PREPARING."""
        durable = _migration_json(_migration_bytes(receipt_path))
        if durable != receipt or receipt.get("phase") != "PREPARING" or self.slot["owner"] is not None:
            raise TransportError("cold handoff intent or shared ownership changed")
        planned = self._cold_plan(receipt_path, receipt)
        if self.state not in (receipt["previous_transport"], planned):
            raise TransportError("cold transport changed during handoff; preserve the original intent")
        self.state = planned
        self._save()

    def _check_cold_context(self, binding=None):
        marker = self.state.get("cold_handoff")
        if marker is None:
            branch = self.state.get('active_branch')
            transition = self.state.get('branch_transition')
            if branch is not None or transition is not None:
                try:
                    intent = branch['intent'] if branch is not None else transition['intent']
                    receipt, original = self._branch_anchor(intent)
                    expected = self._branch_binding(original, receipt)
                    if binding is not None and expected != self._binding_dict(binding):
                        raise TransportError('world binding differs from its committed owned branch')
                    return receipt
                except (KeyError,TypeError,ValueError,AttributeError) as exc:
                    raise TransportError('owned branch context is malformed; preserve its original claim') from exc
            return
        try:
            if (not isinstance(marker, dict) or set(marker) != {"attempt", "receipt"}
                    or not re.fullmatch(r"ck3rt_[0-9a-f]{32}", marker["attempt"])):
                raise TransportError("cold transport marker is malformed")
            path = Path(marker["receipt"])
            if path.parent != self.journal_path.parent or path.name != marker["attempt"] + ".observation.json":
                raise TransportError("cold transport marker references a foreign receipt")
            receipt = _migration_json(_migration_bytes(path))
            if (receipt.get("phase") != "BOUND" or self._cold_plan(path, receipt)["cold_handoff"] != marker
                    or self.state["last_request_id"] < receipt["previous_transport"]["last_request_id"]):
                raise TransportError("cold CLI/transport handoff is incomplete, foreign or changed")
            expected = self._branch_binding(receipt['transport_binding'], receipt)
            if binding is not None and expected != self._binding_dict(binding):
                raise TransportError('cold world binding differs from its committed branch')
            return receipt
        except (KeyError, TypeError, ValueError, AttributeError, OSError) as exc:
            raise TransportError("cold transport provenance is unavailable or malformed") from exc

    @staticmethod
    def _binding_dict(binding):
        return {key:getattr(binding, key) for key in ('run_id','branch_id','observation_id','epoch')}

    def _branch_anchor(self, intent):
        """Authenticate the immutable physical launch; branch changes never rewrite it."""
        from runtime_checkpoint import BranchIntent
        try:
            value = BranchIntent.from_dict(intent).to_dict()
            origin = value['load_context']['owned_origin']
            path = self.journal_path.parent / (origin['launch']['desktop'] + '.observation.json')
            receipt = _migration_json(_migration_bytes(path))
            session = receipt['session']
            profile = json.loads(session['profile'])
            original = {key:profile[key] for key in ('run_id','branch_id','observation_id','epoch')}
            valid = (receipt.get('phase') == 'BOUND' and session['profile_id'] == origin['profile_id']
                and hashlib.sha256(session['profile'].encode('utf-8')).hexdigest() == origin['profile_sha256']
                and all(session['launch'].get(key) == item for key,item in origin['launch'].items())
                and os.path.normcase(str(Path(origin['root']))) == os.path.normcase(str(self.run_dir.parent))
                and os.path.normcase(str(Path(profile['ck3_user_dir']))) == os.path.normcase(str(self.run_dir.parent)))
            if not valid:
                raise TransportError('branch transition belongs to another owned launch or request target')
            return receipt, original
        except (KeyError,TypeError,ValueError,AttributeError,OSError) as exc:
            raise TransportError('owned branch launch provenance is missing or changed') from exc

    def _branch_binding(self, original, receipt):
        branch = self.state.get('active_branch')
        if branch is None:
            return original
        from runtime_checkpoint import CommittedBranch
        try:
            branch = CommittedBranch.from_dict(branch).to_dict()
            anchor, initial = self._branch_anchor(branch['intent'])
            if anchor != receipt or initial != original:
                raise TransportError('active branch changed its original launch receipt')
            return branch['binding']
        except (KeyError,TypeError,ValueError,AttributeError) as exc:
            raise TransportError('committed owned branch is incomplete or changed') from exc

    def active_world_binding(self, original: Binding) -> Binding:
        """Project current world identity while leaving the prepared profile immutable."""
        self._check_cold_context()
        branch = self.state.get('active_branch')
        value = branch['binding'] if branch is not None else self._binding_dict(original)
        return Binding(*(value[key] for key in ('run_id','branch_id','observation_id','epoch')))

    def _prepare_branch(self, intent):
        from runtime_checkpoint import BranchIntent, CommittedBranch, loaded_branch_intent
        value = BranchIntent.from_dict(intent).to_dict()
        context = value['load_context']
        current = self.state.get('branch_transition')
        if current is not None and current['intent']['transition_id'] == value['transition_id']:
            if current['intent'] != value:
                original = current['intent']
                if loaded_branch_intent(original['load_context'], original['load_request'],
                                        original['loaded_result']) != loaded_branch_intent(
                                            context, value['load_request'], value['loaded_result']):
                    raise TransportError('same Load transition changed its immutable evidence')
            return deepcopy(current)
        if current is not None and current.get('phase') != 'COMMITTED':
            raise TransportError('another Load transition is unresolved; resume the original')
        self._check_cold_context(Binding(*(context['binding'][key] for key in
                                          ('run_id','branch_id','observation_id','epoch'))))
        anchor, initial = self._branch_anchor(value)
        if self._branch_binding(initial, anchor) != context['binding']:
            raise TransportError('Load issuing namespace differs from its authoritative current branch')
        used = [initial]
        for branch in [*self.state.get('branch_history', []), self.state.get('active_branch')]:
            if branch is not None:
                checked = CommittedBranch.from_dict(branch).to_dict()
                used.extend((checked['binding'], checked['previous_binding']))
        target = context['target_binding']
        if any(target['epoch'] == old['epoch'] or (target['run_id'],target['branch_id']) ==
               (old['run_id'],old['branch_id']) for old in used):
            raise TransportError('a loaded branch must not reactivate any old world namespace')
        expected = {key:context['binding'][key] for key in ('run_id','branch_id','epoch')}
        if (self.state['pending'] is not None or self.state['requires_rebind'] or self.state['sealed_unknown']
                or self._identity() != expected or self.state['last_result'] != value['loaded_result']):
            raise TransportError('Load transition lacks the original settled current-world result')
        self.state['branch_transition'] = {'v':1,'phase':'AWAITING_REBIND','intent':value}
        self.state['closed_branch'] = {**expected,
            'transport_observation':deepcopy(self.state['transport_observation'])}
        self.state['active_binding'] = None
        self.state['requires_rebind'] = True
        if self.slot['owner'] is None:
            self.slot['owner'] = {'journal':self.owner_key,'request':None,'barrier':'sealed_unknown'}
        self._save()
        return deepcopy(self.state['branch_transition'])

    @_exclusive
    def prepare_branch(self, intent):
        result = self._prepare_branch(intent)
        if (result['phase'] == 'AWAITING_REBIND' and self.state['pending'] is None
                and self.slot['owner'] and self.slot['owner'].get('request')):
            self._finish_idle()
        return result

    @_exclusive
    def submit_branch_rebind(self):
        marker = self.state.get('branch_transition')
        if marker is None:
            raise TransportError('actual loaded-world intent is required before branch rebind')
        if marker['phase'] == 'COMMITTED':
            return deepcopy(self.state['active_branch'])
        transition_id = marker['intent']['transition_id']
        if marker['phase'] != 'AWAITING_REBIND':
            original = self.state['pending'] or self.state['last_result']
            if original and original.get('branch_transition_id') == transition_id:
                return deepcopy(original)
            raise TransportError('original rebind publication is unknown; never publish it again')
        self._check_cold_context()
        context = marker['intent']['load_context']
        now = datetime.now(timezone.utc)
        deadline = min(_utc(context['deadline_at_utc']), now + timedelta(seconds=30))
        if now >= deadline:
            raise TransportError('original Load deadline expired before rebind; no renewal')
        if self.state['pending'] is not None or not self.state['requires_rebind']:
            raise TransportError('branch rebind no longer owns its original sealed request slot')
        target = Binding(*(context['target_binding'][key] for key in
                           ('run_id','branch_id','observation_id','epoch')))
        marker.update(phase='REBIND_CLAIMED', claimed_at_utc=now.isoformat())
        self._save()  # A lost publish return retains this original claim.
        pending = self._publish(target, 'transport.rebind', 2, compile_rebind,
            details={'branch_transition_id':transition_id,
                     'log_generation':marker['intent']['load_request']['gui_generation'],
                     'deadline_at_utc':deadline.isoformat()},
            game_last_request_id=context['save_request']['request_id'], submitted_at_utc=now.isoformat())
        marker.update(phase='REBIND_SUBMITTED', rebind_request=deepcopy(pending))
        self._save()
        return pending

    def _commit_branch(self):
        from runtime_checkpoint import commit_branch
        marker = self.state.get('branch_transition')
        if marker is None:
            raise TransportError('no original loaded-world transition exists')
        if marker['phase'] == 'COMMITTED':
            self._check_cold_context()
            return deepcopy(self.state['active_branch'])
        result = self.state['last_result']
        if (self.state['pending'] is not None or self.state['sealed_unknown'] or not result
                or result.get('branch_transition_id') != marker['intent']['transition_id']):
            raise TransportError('original branch rebind is pending, unknown or foreign')
        branch = commit_branch(marker['intent'], result).to_dict()
        if self.slot['owner'] and self.slot['owner'].get('request'):
            self._finish_idle()
        previous = self.state.get('active_branch')
        if previous is not None:
            self.state.setdefault('branch_history', []).append(deepcopy(previous))
        self.state['active_branch'] = branch
        self.state['active_binding'] = {key:branch['binding'][key] for key in ('run_id','branch_id','epoch')}
        self.state['requires_rebind'] = False
        marker.update(phase='COMMITTED')
        owner = self.slot['owner']
        if owner is not None:
            if owner.get('journal') != self.owner_key or owner.get('request') is not None:
                raise TransportError('foreign request appeared before branch commit')
            self.slot['owner'] = None
        self._save()
        return deepcopy(branch)

    @_exclusive
    def commit_branch(self):
        return self._commit_branch()

    def _publish(self, binding: Binding, operation: str, action: int, compiler,
                 *, details: dict | None = None, game_last_request_id: int = 0,
                 before_publish=None, submitted_at_utc: str | None = None) -> dict:
        event_context = (details or {}).get('event_context')
        if action == 4:
            from yu_succession import refuse_unready_death, is_death_entry
            try:
                payload = validate_payload((details or {}).get('mod_test'))
                name = payload['definition']['id']
                if name.startswith('runtime.event.') or event_context is not None:
                    import runtime_event
                    if (not event_context or runtime_event.operation_id(event_context) != name
                            or ('event_id' not in event_context
                                and not runtime_event.supports_adapter(event_context['adapter_sha256']))
                            or payload['definition'] != runtime_event.definition(name)):
                        raise ValueError('use the dedicated event entry with its prepared native adapter')
                    if event_context['operation'] == 'event_select':
                        selection = details['event_selection']
                        registered = event_context.get('registered_adapter_sha256')
                        generic = event_context.get('generic_adapter_sha256')
                        expected, generation = runtime_event.select_retained(
                            self.state.get('event_receipts', {}), selection['observation_request_id'],
                            selection['option_key'], binding=vars(binding), adapter=event_context['adapter_sha256'],
                            registered_adapter=registered, generic_adapter=generic)
                        if (selection != expected or generation != details['event_generation']
                                or selection['adapter_sha256'] != (generic or registered or event_context['adapter_sha256'])
                                or selection['root_id'] != details['actor']['id']
                                or payload['arguments'] != runtime_event.selection_arguments(selection)):
                            raise ValueError('native selection differs from the original observed option or source')
                    elif 'trigger_definition_id' in event_context:
                        if payload['arguments'] != {'definition': event_context['trigger_definition_id']}:
                            raise ValueError('named trigger differs from the prepared source definition')
                    elif payload['arguments']:
                        raise ValueError('native event open and observe take no raw arguments')
                refuse_unready_death(payload, self.state.get('checkpoint_readiness'))
                if (is_death_entry(payload)
                        and (details or {}).get('checkpoint_readiness') != self.state.get('checkpoint_readiness')):
                    raise ValueError('death publication differs from the actual protected Load readiness')
            except ValueError as exc:
                raise TransportError(str(exc)) from exc
        if action != 2:
            self._check_binding(binding)
        request_id = self._next_id(game_last_request_id)
        script = compiler(binding.epoch, request_id)
        submitted_at_utc = submitted_at_utc or datetime.now(timezone.utc).isoformat()
        try:
            submitted = datetime.fromisoformat(submitted_at_utc)
            valid_time = submitted.tzinfo and submitted <= datetime.now(timezone.utc)
        except (TypeError, ValueError):
            valid_time = False
        if not valid_time or (before_publish is not None and not callable(before_publish)):
            raise TransportError("publication requires a valid UTC submission time and binding callback")
        pending = {
            "run_id": binding.run_id, "branch_id": binding.branch_id,
            "observation_id": binding.observation_id, "epoch": binding.epoch,
            "request_id": request_id, "action": action, "operation": operation,
            "channel": "run_file", "phase": "submitted",
            "submitted_at_utc": submitted_at_utc,
            "ack_seen": False, "heartbeat_seq_at_submit": self.state.get("heartbeat_seq"),
            **(details or {}),
        }
        if action == 0 or event_context or pending.get('preentry_policy'):
            pending['deadline_at_utc'] = (submitted + timedelta(seconds=30)).isoformat()
        if action in {0, 1, 3, 4}:
            pending["staging"] = {"policy": SCOPE_REFERENCE_POLICY, "script": script}
        if action in {1, 3, 4}:
            proof = _check_actor_request(pending)
            if event_context and pending['event_generation'] != proof['log_generation']:
                raise TransportError('native event source differs from the original actor proof')
        self._own(pending)
        if action != 2:
            self.state["active_binding"] = {"run_id": binding.run_id,
                                            "branch_id": binding.branch_id, "epoch": binding.epoch}
        self._save()
        if before_publish is not None:
            before_publish(deepcopy(pending))
        if action in {1, 3, 4}:
            _check_actor_request(pending)  # Checkpoint latency cannot extend the original deadline.
        if ((action == 0 or event_context or pending.get('preentry_policy'))
                and datetime.now(timezone.utc) >= _utc(pending['deadline_at_utc'])):
            pending.update(phase='unknown',reason='original_request_deadline_exhausted_before_publication')
            self._save()
            raise TransportError('original request deadline exhausted; pending retained without publication or replay')
        _atomic_text(self.request_path, script)
        return deepcopy(pending)

    @_exclusive
    def submit_probe(self, binding: Binding, *, before_publish=None, submitted_at_utc=None) -> dict:
        return self._publish(binding, "transport.probe", 0, compile_probe,
                             before_publish=before_publish, submitted_at_utc=submitted_at_utc)

    @_exclusive
    def submit_actor_probe(self, binding: Binding, actor: LocalActor, *, before_publish=None, submitted_at_utc=None) -> dict:
        if not isinstance(actor, LocalActor) or actor.binding != binding:
            raise TransportError("a bound typed actor is required")
        probe = self.state["last_result"]
        if not probe or (probe.get("phase"), probe.get("action"), probe.get("request_id")) != (
            "complete", 0, actor.probe_request_id
        ) or (probe["run_id"], probe["branch_id"], probe["observation_id"], probe["epoch"]) != (
            binding.run_id, binding.branch_id, binding.observation_id, binding.epoch
        ):
            raise TransportError("actor must come from the last completed same-branch probe")
        source = _qualified_actor_source(probe, actor)
        current = self.state["transport_observation"] or {}
        if (current.get("capture_eligible") is not True or current.get("evidence_blocked")
                or current.get("identity_conflicts")
                or any(current.get(key) != source.get(key) for key in
                       ("run_id", "branch_id", "epoch", "log_generation", "evidence_binding",
                        "state_line", "state_byte_offset", "typed_fields"))):
            raise TransportError("T1's current qualified source identity changed")
        return self._publish(
            binding, "actor.scope_probe", 3,
            lambda epoch, request_id: compile_actor_probe(epoch, request_id, actor.id,
                                                          source_request_id=actor.probe_request_id),
            details={"actor": _actor_data(actor), "actor_proof": {"probe": deepcopy(probe)}},
            before_publish=before_publish, submitted_at_utc=submitted_at_utc,
        )

    @_exclusive
    def submit_invite_knights(self, binding: Binding, actor: LocalActor, *, before_publish=None, submitted_at_utc=None) -> dict:
        return self._submit_actor_effect(binding, actor, before_publish=before_publish,
                                         submitted_at_utc=submitted_at_utc)

    @_exclusive
    def submit_mod_script_test(self, binding: Binding, actor: LocalActor, mod_test: dict,
                               *, before_publish=None, submitted_at_utc=None, scenario_world=None) -> dict:
        payload = validate_payload(mod_test)
        policy = None
        if payload['definition']['id'].startswith('runtime.debug.'):
            from runtime_debug import preentry_policy, validate_operation

            payload = validate_operation(payload)
            policy = preentry_policy(payload)
        return self._submit_actor_effect(binding, actor, mod_test=payload,
                                         before_publish=before_publish, submitted_at_utc=submitted_at_utc,
                                         scenario_world=scenario_world, preentry_policy=policy)

    @_exclusive
    def submit_event(self, binding, actor, operation, payload, adapter, *, observation_request_id=None,
                     option_key=None, native_adapter=None, registered_adapter=None,
                     event_id=None, generic_adapter=None, trigger_definition_id=None,
                     before_publish=None, submitted_at_utc=None):
        import runtime_event

        context = {'operation': operation, 'adapter_sha256': adapter}
        if native_adapter is not None:
            context['native_adapter_sha256'] = native_adapter
        if registered_adapter is not None:
            context['registered_adapter_sha256'] = registered_adapter
        if generic_adapter is not None:
            context['generic_adapter_sha256'] = generic_adapter
        if event_id is not None:
            context['event_id'] = event_id
        if trigger_definition_id is not None:
            context['trigger_definition_id'] = trigger_definition_id
        selection = None
        if operation == 'event_select':
            selection, _ = runtime_event.select_retained(
                self.state.get('event_receipts', {}), observation_request_id, option_key,
                binding=vars(binding), adapter=adapter, registered_adapter=registered_adapter,
                generic_adapter=generic_adapter)
        return self._submit_actor_effect(
            binding, actor, mod_test=validate_payload(payload), before_publish=before_publish,
            submitted_at_utc=submitted_at_utc, event_context=context, event_selection=selection)

    def _submit_actor_effect(self, binding, actor, *, mod_test=None, before_publish=None, submitted_at_utc=None,
                             scenario_world=None, event_context=None, event_selection=None, preentry_policy=None):
        if not isinstance(actor, LocalActor) or actor.binding != binding:
            raise TransportError("a bound typed actor is required")
        scope_probe = self.state["last_result"]
        if not scope_probe or (scope_probe.get("phase"), scope_probe.get("action"),
                              scope_probe.get("execution_status")) != (
            "complete", 3, "actor_scope_matched"
        ) or scope_probe.get("actor") != {
            "kind": actor.kind, "id": actor.id,
            "source_probe_request_id": actor.probe_request_id,
            "source_kind": actor.source_kind
        } or (scope_probe["run_id"], scope_probe["branch_id"],
              scope_probe["observation_id"], scope_probe["epoch"]) != (
            binding.run_id, binding.branch_id, binding.observation_id, binding.epoch
        ):
            raise TransportError("the same actor needs a completed fresh game-side scope probe")
        source = _check_actor_request(scope_probe)
        current = self.state["transport_observation"] or {}
        if (current.get("log_generation") != source["log_generation"]
                or current.get("capture_eligible") is not True or current.get("evidence_blocked")
                or current.get("identity_conflicts")
                or current.get("terminal_request_id") != scope_probe["request_id"]
                or current.get("terminal_phase") != "complete"):
            raise TransportError("T1's qualified actor terminal context changed")
        readiness = None
        event_details = {'event_context': event_context, 'event_selection': event_selection,
                         'event_generation': source['log_generation'], 'event_captures': []} if event_context else {}
        if mod_test:
            from yu_succession import is_death_entry, checkpoint_death_fields
            if is_death_entry(mod_test):
                readiness = deepcopy(self.state.get('checkpoint_readiness'))
                try:
                    checkpoint_death_fields(readiness, epoch=binding.epoch,
                        request_id=self.slot['last_request_id']+1, source=source, world=scenario_world)
                except (KeyError, TypeError, ValueError) as exc:
                    raise TransportError(str(exc)) from exc
                from bootstrap import OwnedDomain
                domain = OwnedDomain(Path(readiness['request']['checkpoint_context']['domain_path']))
                if domain.root / 'run' != self.run_dir:
                    raise TransportError('completed Load belongs to another actual request directory')
        return self._publish(
            binding, "mod.script_test" if mod_test else "decision.invite_knights", 4 if mod_test else 1,
            lambda epoch, request_id: (
                compile_mod_script_test(epoch, request_id, actor.id, mod_test, source_request_id=scope_probe["request_id"],
                                        checkpoint_readiness=readiness, scenario_world=scenario_world)
                if mod_test else compile_invite_knights(epoch, request_id, actor.id,
                                                       source_request_id=scope_probe["request_id"])),
            details={"actor": _actor_data(actor), "actor_proof": deepcopy(scope_probe["actor_proof"]),
                     "scope_probe": deepcopy(scope_probe), **({"mod_test": deepcopy(mod_test)} if mod_test else {}),
                     **event_details, **({'preentry_policy': preentry_policy} if preentry_policy is not None else {}),
                     **({'checkpoint_readiness': readiness, 'checkpoint_world': deepcopy(scenario_world)} if readiness is not None else {})},
            before_publish=before_publish,
            submitted_at_utc=submitted_at_utc,
        )

    @_exclusive
    def close_old_branch_unknown(self, binding: Binding) -> dict:
        if self.state["requires_rebind"] or self._identity() != {
            "run_id": binding.run_id, "branch_id": binding.branch_id, "epoch": binding.epoch
        }:
            raise TransportError("old branch does not match the active journal binding")
        self.slot["owner"] = {"journal": self.owner_key, "request": deepcopy(self.state["pending"]),
                              "barrier": "sealed_unknown"}
        sealed = None
        if self.state["pending"] is not None:
            sealed = {**self.state["pending"], "phase": "unknown",
                      "reason": "old_branch_closed"}
            # ponytail: keep all sealed unknowns in this small journal; rotate only if sessions make it large.
            self.state["sealed_unknown"].append(sealed)
        self.state["pending"] = None
        self.state["active_binding"] = None
        self.state["closed_branch"] = {"run_id": binding.run_id,
                                       "branch_id": binding.branch_id, "epoch": binding.epoch,
                                       "transport_observation": deepcopy(self.state["transport_observation"])}
        self.state["requires_rebind"] = True
        self._save()
        self._finish_idle()
        return {"phase": "rebind_required", "sealed_unknown": sealed}

    @_exclusive
    def submit_rebind(self, binding: Binding, *, game_last_request_id: int) -> dict:
        old = self.state.get("closed_branch")
        if not self.state["requires_rebind"] or old is None:
            raise TransportError("seal the old branch before rebinding")
        if (binding.run_id, binding.branch_id) == (old["run_id"], old["branch_id"]) or binding.epoch == old["epoch"]:
            raise TransportError("rebind requires a new branch and a new epoch")
        if type(game_last_request_id) is not int or not 0 <= game_last_request_id < 2**31:
            raise TransportError("fresh game-side last request ID must be a nonnegative signed 32-bit integer")
        return self._publish(binding, "transport.rebind", 2, compile_rebind,
                             game_last_request_id=game_last_request_id)

    @_exclusive
    def reserve_gui_action(self, binding: Binding, operation: str, value: bool | int | str) -> dict:
        if not isinstance(operation, str):
            raise TransportError("GUI operation must be a fixed name")
        expected = {"pause_to": True, "advance_days": 1,
                    "checkpoint_slot": GUI_SLOT, "load_slot": GUI_SLOT}.get(operation)
        if expected is None or type(value) is not type(expected) or value != expected:
            raise TransportError("GUI action must use the fixed T4 operation and value")
        self._check_binding(binding)
        request_id = self._next_id()
        pending = {"run_id": binding.run_id, "branch_id": binding.branch_id,
                   "observation_id": binding.observation_id, "epoch": binding.epoch,
                   "request_id": request_id, "action": None, "channel": "gui",
                   "operation": operation, "value": value, "phase": "reserved",
                   "published": False, "gui_claimed": False}
        self._own(pending)
        self.state["active_binding"] = {"run_id": binding.run_id,
                                        "branch_id": binding.branch_id, "epoch": binding.epoch}
        self._save()
        _atomic_text(self.request_path, PULSE)
        return dict(pending)

    @_exclusive
    def claim_gui_action_once(self, request_id: int) -> dict:
        pending = self.state["pending"]
        if (pending is None or pending.get("channel") != "gui" or
                pending["request_id"] != request_id or pending["phase"] != "reserved"):
            raise TransportError("GUI action is not an unclaimed reservation")
        pending["phase"] = "unknown"
        pending["gui_claimed"] = True
        self._save()
        return dict(pending)

    @_exclusive
    def submit_gui_clock(self, binding, actor, operation, *, before_publish=None, submitted_at_utc=None, checkpoint_context=None):
        from clock_and_saves import compile_clock, compile_native_guard, compile_checkpoint, CHECKPOINT_OPS, native_checkpoint
        from yu_succession import next_day
        if operation not in {'pause_to', 'advance_days', 'native_save_guard'} | set(CHECKPOINT_OPS):
            raise TransportError('only fixed native clock/guard consumers are available')
        self._check_binding(binding)
        if self.state['sealed_unknown']:
            raise TransportError('sealed UNKNOWN history prevents a new native clock claim')
        proof = self.state['last_result'] or {}
        if (not isinstance(actor, LocalActor) or actor.binding != binding
                or proof.get('phase') != 'complete' or proof.get('action') != 3
                or proof.get('execution_status') != 'actor_scope_matched' or proof.get('actor') != _actor_data(actor)):
            raise TransportError('native clock needs a newly completed current-player actor probe')
        source = _check_actor_request(proof)
        current = self.state['transport_observation'] or {}
        if (current.get('log_generation') != source['log_generation'] or current.get('identity_conflicts')
                or current.get('evidence_blocked') or current.get('terminal_phase') != 'complete'
                or current.get('terminal_request_id') != proof['request_id']):
            raise TransportError('native clock actor source/terminal changed')
        if operation in {'advance_days', 'native_save_guard'} | set(CHECKPOINT_OPS) and source['typed_fields'].get('paused') is not True:
            raise TransportError('measure engine pause before native day/guard acquisition')
        date = source['typed_fields']['game_date']
        submitted = submitted_at_utc or datetime.now(timezone.utc).isoformat()
        if not _utc(proof['submitted_at_utc']) <= _utc(submitted) <= datetime.now(timezone.utc):
            raise TransportError('clock submission time is invalid')
        request = {**{k: getattr(binding, k) for k in ('run_id', 'branch_id', 'observation_id', 'epoch')},
            'request_id': self._next_id(), 'action': None, 'channel': 'gui', 'operation': operation,
            'phase': 'reserved', 'published': False, 'gui_claimed': False, 'submitted_at_utc': submitted,
            'actor': _actor_data(actor), 'gui_actor_proof': deepcopy(proof),
            'gui_generation': source['log_generation'], 'source_game_date': date,
            'target_game_date': next_day(date) if operation == 'advance_days' else date}
        if operation in {'pause_to', 'advance_days'}:
            request['gui_result_identity'] = 'original_actor'
        if operation == 'advance_days':
            request['gui_modal_block'] = True
        if operation in CHECKPOINT_OPS:
            from bootstrap import OwnedDomain, open_file, _identity
            domain = OwnedDomain(Path(checkpoint_context['domain_path']))
            native = native_checkpoint({'checkpoint_context': checkpoint_context})
            if (domain.root / 'run' != self.run_dir or checkpoint_context['qualification']['domain'] != domain.record['id']):
                raise TransportError('fixed checkpoint does not belong to this actual shared request domain')
            request['checkpoint_context'] = deepcopy(checkpoint_context)
            if native:
                target = domain.native_namespace(checkpoint_context['reservation'],
                                                 acquire=operation != 'owned_save',
                                                 recipe=checkpoint_context.get('recipe'))
                if operation != 'owned_save' and str(target) != checkpoint_context['artifact']['path']:
                    raise TransportError('native artifact differs from its original owned namespace')
            else:
                target = Path(checkpoint_context['reservation']['path'])
                if target != domain.root / 'save games/ck3rt_checkpoint.ck3':
                    raise TransportError('legacy Text target changed')
            if not native or operation != 'owned_save':
                with open_file(target) as stream:
                    if operation == 'owned_save':
                        import base64
                        if (_identity(stream) != checkpoint_context['reservation']['identity']
                                or stream.read(65537) != base64.b64decode(checkpoint_context['reservation']['bytes'], validate=True)):
                            raise TransportError('original owned target reservation changed before possible issuance')
                    else:
                        from snapshots import MAX_GAMESTATE_BYTES
                        if (_identity(stream) != checkpoint_context['artifact']['identity']
                                or hashlib.sha256(stream.read(MAX_GAMESTATE_BYTES+1)).hexdigest() != checkpoint_context['artifact']['sha256']):
                            raise TransportError('original checkpoint changed before B/Load publication')
            expected_continue = checkpoint_context['continue_effect']['actual'] if operation != 'owned_save' else checkpoint_context['continue_original']
            if domain.continue_state() != expected_continue:
                raise TransportError('Continue changed before checkpoint publication')
        elif checkpoint_context is not None:
            raise TransportError('checkpoint context is exclusive to the fixed native transaction')
        compiler = compile_checkpoint if operation in CHECKPOINT_OPS else compile_native_guard if operation == 'native_save_guard' else compile_clock
        request['gui_script'] = compiler(request)
        self._own(request)
        self.state['active_binding'] = {k: getattr(binding, k) for k in ('run_id', 'branch_id', 'epoch')}
        self._save()
        _atomic_text(self.request_path, PULSE)
        request.update(phase='unknown', gui_claimed=True, published=True)
        self.state['pending'] = request
        self._save()  # Claim before publication. Recovery never republishes this script.
        if before_publish is not None:
            before_publish(deepcopy(request))
        _check_actor_request(proof)
        _atomic_text(self.request_path, request['gui_script'])
        return deepcopy(request)

    @_exclusive
    def ingest(self, records: list[dict] | list[str], *, run_id: str, branch_id: str, poll: dict | None = None) -> dict:
        """Fold provenance under the owner lock; raw strings cannot resolve a request."""
        self._check_cold_context()
        evidence = {**poll, "records": records} if poll is not None else records
        pending = self.state["pending"]
        if pending and pending.get('operation') in {'owned_save', 'owned_mark_b', 'owned_load'}:
            from clock_and_saves import (
                _checkpoint_deadline, checkpoint_records, checkpoint_result, native_checkpoint,
                native_checkpoint_advance, native_load_cursor_script, parked_load_script, retain_checkpoint_frames,
            )
            if pending.get('reason'):
                return deepcopy(pending)
            try:
                if not isinstance(evidence, dict):
                    raise ValueError('owned checkpoint requires original captured provenance')
                frames = pending.setdefault('checkpoint_frames', [])
                scan_step = retain_checkpoint_frames(pending, frames, checkpoint_records(evidence, pending))
                if sum(frame['kind'] != 'load_item' for frame in frames) > (260 if native_checkpoint(pending) else 256):
                    raise ValueError('native checkpoint frame budget exceeded')
                self._save()  # Captures before any resolution or Load arm publication.
                result = checkpoint_result(pending, frames)
                if scan_step is not None:
                    if result is not None:
                        raise ValueError('native scan advanced before its original row set was settled')
                    scan, index = scan_step
                    publication = f'load_scan_{scan}_{index}'
                    published = pending.setdefault('native_publications', {})
                    if publication in published:
                        raise ValueError('original row cursor publication already claimed')
                    script = native_load_cursor_script(pending, scan, index)
                    published[publication] = script
                    self._save()
                    if datetime.now(timezone.utc) > _checkpoint_deadline(pending):
                        raise ValueError('original checkpoint acquisition window expired before row advance')
                    _atomic_text(self.request_path, script)
                    return deepcopy(pending)
                if result and result['phase'] in {'native_toggle_intent', 'native_save_intent', 'native_load_ready'}:
                    from bootstrap import OwnedDomain
                    context = pending['checkpoint_context']
                    domain = OwnedDomain(Path(context['domain_path']))
                    if result['phase'] == 'native_save_intent':
                        domain.native_namespace(context['reservation'], recipe=context.get('recipe'))
                        if domain.continue_state() != context['continue_original']:
                            raise ValueError('Continue changed before original native Save issuance')
                    claim = {'native_toggle_intent': 'native_toggle_claimed', 'native_save_intent': 'native_save_claimed',
                             'native_load_ready': 'native_load_claimed'}[result['phase']]
                    pending[claim] = True
                    script = native_checkpoint_advance(pending, result['phase'])
                    pending.setdefault('native_publications', {})[claim] = script
                    self._save()  # Possible effect before publication; a lost return never republishes.
                    try:
                        _atomic_text(self.request_path, script)
                    except OSError as exc:
                        pending['reason'] = str(exc)
                        self._save()
                        raise
                    return deepcopy(pending)
                if result and result['phase'] == 'selected':
                    if not pending.get('parked'):
                        if native_checkpoint(pending):
                            from bootstrap import OwnedDomain, open_file, _identity
                            from snapshots import MAX_GAMESTATE_BYTES
                            context = pending['checkpoint_context']
                            domain = OwnedDomain(Path(context['domain_path']))
                            target = domain.native_namespace(context['reservation'], acquire=True, recipe=context.get('recipe'))
                            if str(target) != context['artifact']['path'] or domain.continue_state() != context['continue_effect']['actual']:
                                raise ValueError('original native artifact/Continue changed before possible Load')
                            with open_file(target) as stream:
                                if (_identity(stream) != context['artifact']['identity']
                                        or hashlib.sha256(stream.read(MAX_GAMESTATE_BYTES+1)).hexdigest() != context['artifact']['sha256']):
                                    raise ValueError('original native bytes changed before possible Load')
                        pending['parked'] = True
                        pending['parked_script'] = parked_load_script(pending)
                        self._save()  # Possible Load arm before publication; never rewrite on restart.
                        _atomic_text(self.request_path, pending['parked_script'])
                    return deepcopy(pending)
                if result:
                    self.state['last_result'] = {**deepcopy(pending), **result}
                    self.state['pending'] = None
                    if (pending['operation'] == 'owned_load' and result.get('phase') == 'complete'
                            and pending['checkpoint_context'].get('recipe') == 'runtime-owned-native-v2'):
                        from runtime_checkpoint import loaded_branch_intent
                        self._prepare_branch(loaded_branch_intent(pending['checkpoint_context'], pending,
                            self.state['last_result']).to_dict())
                    self._save()
                    self._finish_idle()
                    return deepcopy(self.state['last_result'])
                return deepcopy(pending)
            except (OSError, KeyError, TypeError, ValueError) as exc:
                # An asynchronous writer/partial image can still be collected on the SAME original claim.
                if (pending['operation'] == 'owned_save' and not pending.get('reason')
                        and (isinstance(exc, OSError) if native_checkpoint(pending) else not isinstance(exc, (KeyError, TypeError)))
                        and 0 <= (datetime.now(timezone.utc)-_utc(pending['submitted_at_utc'])).total_seconds() <= 30):
                    pending.update(phase='unknown', acquisition_error=str(exc))
                else:
                    pending.update(phase='unknown', reason=str(exc))
            self._save()
            return deepcopy(pending)
        if pending and pending.get('channel') == 'gui' and pending.get('operation') in {'pause_to', 'advance_days', 'native_save_guard'}:
            from clock_and_saves import gui_result, native_guard_result
            from observation import fold_observation
            if isinstance(evidence, dict):
                prior = self.state['transport_observation']
                self.state['transport_observation'] = fold_observation(evidence, prior=prior,
                    request_binding=(prior or {}).get('evidence_binding'))
            decoder = native_guard_result if pending['operation'] == 'native_save_guard' else gui_result
            result = decoder(evidence, pending) if isinstance(evidence, dict) else None
            if result is not None:
                self.state['last_result'] = {**deepcopy(pending), **result}
                self.state['pending'] = None
                self._save()
                self._finish_idle()
                return deepcopy(self.state['last_result'])
            self._save()
            return deepcopy(pending)
        identity = self._identity()
        if identity and (run_id, branch_id) != (identity["run_id"], identity["branch_id"]):
            raise TransportError("reconciliation belongs to another run or branch")
        records = []
        validated = isinstance(evidence, dict)
        actor_source = None
        if pending and _has_actor_proof(pending):
            actor_source = _check_actor_request(pending, at=_utc(pending["submitted_at_utc"]))
        if validated:
            from observation import fold_observation
            if (evidence.get("run_id"), evidence.get("branch_id")) != (run_id, branch_id):
                raise TransportError("record provenance belongs to another run or branch")
            if not all(isinstance(record, dict) for record in evidence["records"]):
                raise TransportError("raw persisted backlog lacks terminal provenance")
            prior = self.state["transport_observation"]
            # Existing explicit rebind starts a new binding; the old receipt remains in closed_branch.
            if pending and pending["action"] == 2 and self.state["requires_rebind"]:
                prior = None
            self.state["transport_observation"] = fold_observation(
                evidence, prior=prior, request_binding=pending or self.state["last_result"])
            records = self.state["transport_observation"]["transport_records"]
            view = self.state["transport_observation"]
            if (pending and pending["action"] == 0 and evidence.get("live_eligible") is True
                    and evidence.get("truncated") is False and not view["evidence_blocked"]
                    and not view["identity_conflicts"] and view.get("state_request_id") == pending["request_id"]
                    and any(record["raw"] == view.get("state_line") for record in evidence["records"])):
                # Retain the original state-bearing frame, including its capture eligibility.
                # Completion may arrive in another poll; no cache/flag reconstructs this input.
                pending["source_capture"] = deepcopy(evidence)
        else:
            if not isinstance(evidence, list) or not all(isinstance(line, str) for line in evidence):
                raise TransportError("transport requires a provenance-bearing poll")
            records = [{"raw": line} for line in evidence]
        if pending is None:
            if self.slot["owner"] and self.slot["owner"].get("request"):
                self._finish_idle()
            elif validated and (self.state["transport_observation"]["evidence_blocked"] or any(
                item.get("scope") != "request" for item in self.state["transport_observation"]["identity_conflicts"]
            )):
                self._save()
            return {"phase": "idle", "last_result": self.state["last_result"]}
        if (run_id, branch_id) != (pending["run_id"], pending["branch_id"]):
            raise TransportError("run or branch changed; old request remains unresolved")
        if pending.get("channel") == "gui":
            return dict(pending)
        preentry_candidates = set()
        if (pending.get('preentry_policy') and pending['phase'] != 'unknown'
                and 'preentry_capture_problem' not in pending):
            from runtime_debug import preentry_capture
            try:
                # The transport input contains all telemetry, including rows that
                # fold_observation omits from its list of transport frames.
                preentry_candidates = preentry_capture(evidence, pending, actor_source['log_generation'])
            except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
                # Keep the contradiction with the original claim using its existing save.
                pending['preentry_capture_problem'] = str(exc)
        native_event = pending.get('event_context')
        if native_event:
            from runtime_event import KINDS as EVENT_KINDS

            if pending['phase'] == 'unknown':
                return deepcopy(pending)
            if datetime.now(timezone.utc) >= _utc(pending['deadline_at_utc']):
                pending.update(phase='unknown', reason='original_event_deadline_exhausted')
                self._save()
                return deepcopy(pending)
            if validated:
                native_rows = []
                for row in evidence['records']:
                    decoded = row.get('telemetry') or {}
                    fields = decoded.get('fields') or {}
                    if (decoded.get('kind') in EVENT_KINDS and _number(fields.get('req')) == pending['request_id']
                            and _number(fields.get('epoch')) == pending['epoch']):
                        native_rows.append(row)
                if native_rows:
                    capture = {**evidence, 'records': native_rows}
                    if capture not in pending['event_captures']:
                        pending['event_captures'].append(deepcopy(capture))
        for record in records:
            line = record["raw"]
            event = parse_telemetry(line)
            if not event or _number(event.get("epoch")) != pending["epoch"]:
                continue
            if event["kind"] == "hb":
                seq = _number(event.get("seq"))
                if seq is not None:
                    self.state["heartbeat_seq"] = seq
                continue
            if not matches_request_event(pending, event):
                continue
            if event["kind"] == "ack":
                if pending["phase"] != "unknown":
                    pending["phase"] = "received"
                pending["ack_seen"] = True
            elif event["kind"] in {"complete", "reject"}:
                if not validated:
                    continue
                if pending.get('action') == 0 or pending.get('branch_transition_id') and pending.get('action') == 2:
                    deadline = (_utc(pending['deadline_at_utc']) if pending.get('deadline_at_utc') else
                                _utc(pending['submitted_at_utc']) + timedelta(seconds=30))
                    if _utc(record['observed_at_utc']) >= deadline:
                        pending.update(phase='unknown', reason='original_request_deadline_exhausted')
                        self._save()
                        return deepcopy(pending)
                if "unconfirmed_evidence" in pending:
                    continue  # A later/repeated line cannot settle this uncertain entry.
                if (pending["action"] == 4 and event["kind"] == "reject"
                        and mod_test_rejection_phase(event) == "unknown"):
                    pending["phase"] = "unknown"
                    pending["unconfirmed_evidence"] = {**deepcopy(evidence), "records": [deepcopy(record)]}
                    self._save()
                    return deepcopy(pending)
                execution = ("mod_test_invoked" if pending["action"] == 4 else
                             "transport_probe_complete" if pending["action"] == 0 else
                             "entry_invoked" if pending["action"] == 1 else
                             "bridge_rebound" if pending["action"] == 2 else "actor_scope_matched")
                result = {
                    **pending,
                    "phase": "complete" if event["kind"] == "complete" else "rejected",
                    "execution_status": execution if event["kind"] == "complete" else "rejected",
                    "check_status": "UNKNOWN" if pending["action"] in {1, 4} else "NOT_APPLICABLE",
                    "source_line": line.rstrip("\r\n"),
                    "reason": event.get("reason"),
                    "terminal_evidence": {**deepcopy(evidence), "records": [deepcopy(record)]},
                }
                if pending["action"] in {1, 4}:
                    result["entry_invoked"] = 1 if event["kind"] == "complete" else 0
                if pending["action"] == 4 and event.get("failure_code") is not None:
                    result["failure_code"] = _number(event["failure_code"])
                if _preentry_reject(pending, event):
                    from runtime_debug import _preentry_row_key, preentry_result
                    result.update(preentry_terminal=True,
                                  preentry_decided_at_utc=datetime.now(timezone.utc).isoformat())
                    proof = (preentry_result((), request=pending, terminal=result)
                             if preentry_candidates and _preentry_row_key(record) in preentry_candidates else {})
                    if (proof.get('preentry_terminal_verified') is not True
                            or datetime.now(timezone.utc) >= _utc(pending['deadline_at_utc'])):
                        pending.update(phase='unknown', reason='preentry_rejection_not_qualified',
                                       unconfirmed_evidence=result['terminal_evidence'])
                        self._save()
                        return deepcopy(pending)
                else:
                    result.pop('preentry_capture_problem', None)
                if native_event:
                    if event['kind'] == 'complete':
                        # Keep the same pending and owner until the native consumer returns.
                        pending.setdefault('event_application_terminal', {
                            key: result[key] for key in ('phase', 'execution_status', 'check_status',
                                                         'source_line', 'reason', 'terminal_evidence', 'entry_invoked')})
                        pending['phase'] = 'received'
                        break
                    self._retain_event_terminal(result, {'status': 'REJECTED', 'reason': result['reason']})
                self.state["last_result"] = result
                if event["kind"] == "reject":
                    self.state["rejected_results"].append(deepcopy(result))
                self.state["pending"] = None
                if pending["action"] == 2 and event["kind"] == "complete":
                    self.state["active_binding"] = {"run_id": pending["run_id"],
                                                    "branch_id": pending["branch_id"],
                                                    "epoch": pending["epoch"]}
                    self.state["requires_rebind"] = bool(pending.get('branch_transition_id'))
                self._save()
                self._finish_idle()
                if pending.get('action') == 2 and pending.get('branch_transition_id') and event['kind'] == 'complete':
                    self._commit_branch()
                return result
        if native_event and pending.get('event_application_terminal'):
            import runtime_event

            projection, cursor_before = runtime_event.project_with_cursor(pending['event_captures'], pending)
            if projection['status'] in runtime_event.TERMINAL_STATUSES:
                result = {**pending, **pending['event_application_terminal']}
                self._retain_event_terminal(result, projection)
                self.state.update(pending=None, last_result=result)
                self._save()
                self._finish_idle()
                return deepcopy(result)
            if cursor_before is not None:
                from runtime_native_event import cursor_script

                publications = pending.setdefault('event_scan_publications', {})
                key = str(cursor_before)
                if key not in publications:
                    script = cursor_script(pending, cursor_before)
                    publications[key] = script
                    self._save()
                    try:
                        if datetime.now(timezone.utc) >= _utc(pending['deadline_at_utc']):
                            raise TimeoutError('original event deadline expired before cursor publication')
                        _atomic_text(self.request_path, script)
                    except (OSError, TransportError) as error:
                        pending.update(phase='unknown', reason=str(error))
                        self._save()
                return deepcopy(pending)
        if pending and (pending.get('action') == 0 or pending.get('branch_transition_id') and pending.get('action') == 2):
            deadline = (_utc(pending['deadline_at_utc']) if pending.get('deadline_at_utc') else
                        _utc(pending['submitted_at_utc']) + timedelta(seconds=30))
            if datetime.now(timezone.utc) >= deadline:
                pending.update(phase='unknown',reason='original_request_deadline_exhausted')
        self._save()
        return dict(pending)

    @_exclusive
    def mark_timeout(self, *, request_id=None, reason=None) -> dict:
        pending = self.state["pending"]
        if pending is None or (request_id is not None and pending['request_id'] != request_id):
            raise TransportError("no matching pending request")
        pending["phase"] = "unknown"
        if pending.get('channel') == 'gui' or pending.get('event_context'):
            pending['reason'] = reason or 'request_timeout'
        self._save()
        return dict(pending)


def _diagnostic_number(variable: str) -> str:
    return f"IntToString(FixedPointToInt(GetGlobalVariable('{variable}').GetValueWithDefault('(CFixedPoint)0')))"


def _diagnostic_fingerprint(prefix: str) -> str:
    parts = [_diagnostic_number(f"{prefix}_{key}")
             for key in ("epoch", "id", "action", "actor_hi", "actor_lo")]
    value = parts[0]
    for part in parts[1:]:
        value = f"Concatenate(Concatenate({value}, '/'), {part})"
    return value


def _poll_widget(name: str) -> str:
    stage = f"[ExecuteConsoleCommand('run {REQUEST_FILENAME}')]"
    consume = "[GetScriptedGui('ck3rt_request_consume_gui').Execute( GuiScope.SetRoot( GetPlayer.MakeScope ).End )]"
    return f'''\twidget = {{
\t\tname = "{name}"
\t\tsize = {{ 2 2 }}
\t\tstate = {{
\t\t\tname = ck3rt_stage
\t\t\ttrigger_on_create = yes
\t\t\tduration = 0.5
\t\t\talpha = 0.9
\t\t\ton_finish = "{stage}"
\t\t\tnext = ck3rt_tick
\t\t}}
\t\tstate = {{
\t\t\tname = ck3rt_tick
\t\t\tduration = 0.5
\t\t\talpha = 1
\t\t\ton_finish = "{consume}"
\t\t\tnext = ck3rt_stage
\t\t}}
\t}}\n'''


def _diagnostic_panel(host: str) -> str:
    hud = host == "hud"
    version = "v12" if hud else "v7"
    rows = [f"CK3RT {version} DIAGNOSTIC (not a terminal): epoch/id/action/actor_hi/actor_lo",
            f"wire=[{_diagnostic_fingerprint('ck3rt_wire')}] ready=[{_diagnostic_number('ck3rt_wire_ready')}]",
            f"staged=[{_diagnostic_fingerprint('ck3rt_diag_run')}]",
            f"entered=[{_diagnostic_fingerprint('ck3rt_diag_enter')}]"]
    for source_host in ("hud", "console"):
        for phase in ("stage", "consume"):
            rows.append(f"{source_host} {phase} start=[GetVariableSystem.Get('ck3rt_{source_host}_{phase}_start')]")
    fields = [(f"state_{index}" if index else "state", row)
              for index, row in enumerate(rows)]
    fields += [("root", "ROOT=[GetGlobalVariable('ck3rt_diag_root').Char.GetID]"),
               ("valid", "gui valid NOW=[Select_CString(GetScriptedGui('ck3rt_request_consume_gui').IsValid( GuiScope.SetRoot(GetPlayer.MakeScope).End ), 'yes', 'no')]")]
    textboxes = "".join(f'''\t\ttextbox = {{
\t\t\tname = "ck3rt_{host}_diagnostic_{name}"
\t\t\tsize = {{ 680 18 }}
\t\t\tusing = editor_font
\t\t\tfontsize = 11
\t\t\talwaystransparent = yes
\t\t\tpseudo_localization_enabled = no
\t\t\traw_text = "{row}"
\t\t}}\n''' for name, row in fields)
    placement = ("\t\tparentanchor = top|right\n\t\twidgetanchor = bottom|right\n"
                 "\t\tposition = { -10 -10 }\n\t\tallow_outside = yes\n") if hud else ""
    panel_name = "ck3rt_hud_diagnostic_panel" if hud else "ck3rt_diagnostic_panel"
    return f'''\tflowcontainer = {{
\t\tname = "{panel_name}"
{placement}\t\talwaystransparent = yes
\t\tdirection = vertical
\t\tspacing = 1
{textboxes}
\t}}\n'''


def generate_gui(filename: str, source: str) -> str:
    if MARKER in source or '# CK3RT_NATIVE_GUARD_BEGIN' in source:
        raise TransportError("source GUI already contains the T1 poll widget")
    if filename == "hud.gui":
        anchor = HUD_ANCHOR
    elif filename == "console.gui":
        anchor = CONSOLE_ANCHOR
    elif filename in {'frontend_ingame_menu.gui', 'window_save_game.gui'}:
        anchor = {'frontend_ingame_menu.gui': '\tname = "ingame_pausemenu"\n',
                  'window_save_game.gui': '\tname = "save_game_window"\n'}[filename]
    else:
        raise TransportError("only fixed HUD, console, pause-menu and save-window sources are supported")
    if source.count(anchor) != 1:
        raise TransportError(f"{filename} anchor changed or is ambiguous")
    host = filename.split(".")[0]
    if filename in {'frontend_ingame_menu.gui', 'window_save_game.gui'}:
        from clock_and_saves import (native_guard_widget, native_save_widget, checkpoint_load_widget,
                                     checkpoint_load_open_widgets, inject_load_window_shown,
                                     inject_checkpoint_load_row_override)
        injected = native_guard_widget(host) + native_save_widget(host) + _poll_widget('ck3rt_' + host)
        source = source.replace(anchor, anchor + "\t# CK3RT native modal guard acquisition; engine qualification pending\n" + injected, 1)
        if filename == 'frontend_ingame_menu.gui':
            source = source.replace(anchor, anchor+'\n'+checkpoint_load_open_widgets(), 1)
            load_anchor = '\tname = "ingame_load_ingame"'
            if source.count(load_anchor) != 1:
                raise TransportError('native in-game Load model anchor changed')
            source = source.replace(load_anchor, load_anchor+'\n'+checkpoint_load_widget()+_poll_widget('ck3rt_owned_load_poll'), 1)
            source = inject_load_window_shown(source)
            source = inject_checkpoint_load_row_override(source)
        else:
            from clock_and_saves import native_save_lost_call
            for anchor_event, reason in (('ontextedited = "[SaveGameWindow.UpdateSaveName]"', 'edit'),
                                        ('on_finish = "[GetVariableSystem.Clear(\'pause_submenu\')]"', 'hide')):
                if source.count(anchor_event) != 1:
                    raise TransportError('current native Save name/lifetime anchor changed')
                event = anchor_event.split(' = ', 1)[0]
                source = source.replace(anchor_event, '# CK3RT_NATIVE_SAVE_LIFETIME_BEGIN\n'
                    + f'{event} = "{native_save_lost_call(reason)}"\n# CK3RT_NATIVE_SAVE_LIFETIME_END\n'+anchor_event, 1)
            cancel = 'onclick = "[SaveGameWindow.Cancel]"'
            if source.count(cancel) != 3:
                raise TransportError('current native Save cancellation anchors changed')
            source = source.replace(cancel, '# CK3RT_NATIVE_SAVE_CANCEL_BEGIN\n'
                + f'onclick = "{native_save_lost_call("cancel")}"\n# CK3RT_NATIVE_SAVE_CANCEL_END\n'+cancel)
        return source
    injected = _poll_widget("ck3rt_" + host) + _diagnostic_panel(host)
    if filename == 'hud.gui':
        from clock_and_saves import clock_widget, native_guard_widget, checkpoint_widget
        return source.replace(anchor, anchor + native_guard_widget(host) + f"\t{MARKER}\n" + clock_widget() + '\n'+checkpoint_widget() + injected, 1)
    return source.replace(anchor, anchor + f"\t{MARKER}\n" + injected, 1)


def build_candidate(game_gui_dir: Path, output_mod_dir: Path) -> dict:
    """Generate an isolated Mod candidate; never edit vanilla or a live install."""
    if output_mod_dir.exists():
        raise TransportError(f"candidate already exists: {output_mod_dir}")
    outer = output_mod_dir.parent / "ck3rt_custom_cycle_v12.mod"
    if outer.exists():
        raise TransportError(f"external descriptor already exists: {outer}")
    sources = {}
    for name, expected_hash in GUI_HASHES.items():
        path = game_gui_dir / name
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest != expected_hash:
            raise TransportError(f"{name} differs from the bound CK3 1.19.0.6 source: {digest}")
        sources[name] = data.decode("utf-8-sig").replace("\r\n", "\n")
    generated = {name: generate_gui(name, source) for name, source in sources.items()}
    bridge = Path(__file__).resolve().parent / "bridge"
    observation = bridge / "observation"
    if (bridge / "transport" / "LICENSE.AGICK3").read_bytes() != (observation / "LICENSE.AGICK3").read_bytes():
        raise TransportError("transport and observation licenses differ; review both before packaging")
    output_mod_dir.mkdir(parents=True)
    shutil.copy2(bridge / "descriptor.mod", output_mod_dir / "descriptor.mod")
    shutil.copy2(bridge / "transport" / "LICENSE.AGICK3", output_mod_dir / "LICENSE.AGICK3")
    shutil.copytree(bridge / "transport" / "common", output_mod_dir / "common")
    shutil.copytree(bridge / "transport" / "localization", output_mod_dir / "localization")
    shutil.copytree(observation / "common", output_mod_dir / "common", dirs_exist_ok=True)
    shutil.copytree(observation / "localization", output_mod_dir / "localization", dirs_exist_ok=True)
    shutil.copytree(bridge / "actions" / "common", output_mod_dir / "common", dirs_exist_ok=True)
    for name in ("ck3rt_observation.txt", "ck3rt_actions.txt"):
        script = output_mod_dir / "common" / "scripted_effects" / name
        data = script.read_bytes()
        if not data.startswith(b"\xef\xbb\xbf"):
            script.write_bytes(b"\xef\xbb\xbf" + data)
    gui_dir = output_mod_dir / "gui"
    gui_dir.mkdir()
    for name, source in generated.items():
        (gui_dir / name).write_bytes(b"\xef\xbb\xbf" + source.encode("utf-8"))
    shutil.copy2(bridge / "ck3rt_t1.mod", outer)
    return {"candidate": str(output_mod_dir), "external_descriptor": str(outer),
            "source_sha256": GUI_HASHES, "generated_gui": list(GUI_HASHES)}


def self_check() -> dict:
    class SyntheticTransport(Transport):
        """Offline fixture only: retain capture provenance for synthetic log lines."""
        offset = 0

        def ingest(self, lines, *, run_id, branch_id):
            from observation import _telemetry
            request = self.state["pending"] or self.state["last_result"]
            stamp = datetime.now(timezone.utc).isoformat()
            records = []
            for line in lines:
                records.append({"source": "debug", "generation": "synthetic-self-check",
                                "byte_offset": SyntheticTransport.offset, "raw": line,
                                "telemetry": _telemetry(line), "observed_at_utc": stamp,
                                "file_mtime_utc": stamp})
                SyntheticTransport.offset += len(line.encode("utf-8")) + 1
            poll = {"run_id": run_id, "branch_id": branch_id, "epoch": request["epoch"],
                    "records": records, "live_eligible": True, "gap": False, "truncated": False,
                    "next_cursor": {"historical": False, "sources": {"debug": {
                        "generation": "synthetic-self-check", "blocked": False}}}}
            return super().ingest(records, run_id=run_id, branch_id=branch_id, poll=poll)

    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        binding = Binding("run-1", "branch-1", "obs-1", 1234)
        transport = SyntheticTransport(root / "user", root / "journal.json")
        contender = SyntheticTransport(root / "user", root / "journal.json")
        sent = transport.submit_probe(binding)
        probe_script = (root / "user" / "run" / REQUEST_FILENAME).read_text()
        assert sent["staging"]["script"] == probe_script
        assert "ck3rt_consume_effect" not in probe_script
        diagnostic = "ck3rt_diag> v=5 stage=staged epoch=1234 id=1 action=0 actor_hi=0 actor_lo=0"
        assert probe_script.count(diagnostic) == 1 and parse_telemetry(diagnostic) is None
        assert transport.ingest([diagnostic], run_id="run-1", branch_id="branch-1")["phase"] == "submitted"
        actor_script = compile_actor_probe(901, 2, 70000, source_request_id=1)
        for key, value in (("epoch", 901), ("id", 2), ("action", 3), ("actor_hi", 1), ("actor_lo", 4464)):
            assert f"global_var:ck3rt_diag_run_{key} = {value}" in actor_script
            assert f"name = ck3rt_diag_run_{key} value = {value}" in actor_script
            assert f"remove_global_variable = ck3rt_diag_enter_{key}" in actor_script
        assert transport.ingest(["ck3rt> v=1 kind=ack epoch=1234 req=1 action=0"], run_id="run-1", branch_id="branch-1")["phase"] == "received"
        try:
            transport.submit_probe(binding)
        except TransportError:
            pass
        else:
            raise AssertionError("ACK incorrectly released the single-flight guard")
        try:
            contender.submit_probe(binding)
        except TransportError:
            pass
        else:
            raise AssertionError("second process view allocated a duplicate request")
        result = transport.ingest(["ck3rt> v=1 kind=complete epoch=1234 req=1 action=0 status=probe"], run_id="run-1", branch_id="branch-1")
        assert result["phase"] == "complete" and result["check_status"] == "NOT_APPLICABLE"
        assert (root / "user" / "run" / REQUEST_FILENAME).read_text() == PULSE
        second = contender.submit_probe(binding)
        assert second["request_id"] == sent["request_id"] + 1
        contender.mark_timeout()
        restarted = SyntheticTransport(root / "user", root / "journal.json")
        try:
            restarted.submit_probe(binding)
        except TransportError:
            pass
        else:
            raise AssertionError("unknown request was replayed after restart")
        assert restarted.ingest(["ck3rt> v=1 kind=reject epoch=1234 req=2 action=0 reason=unsupported_action"], run_id="run-1", branch_id="branch-1")["phase"] == "rejected"
        action_binding = Binding("run-action", "branch-action", "obs-action", 901)
        action = SyntheticTransport(root / "action-user", root / "action.json")
        probe = action.submit_probe(action_binding)
        action.ingest(["ck3rt> v=1 kind=state epoch=901 req=1 player_id=70000 root_id=70000 gold=207 prestige=1300 game_date=1066.9.15",
                       "ck3rt> v=1 kind=complete epoch=901 req=1 action=0 status=probe"],
                      run_id="run-action", branch_id="branch-action")
        actor = LocalActor(action_binding, "character", 70000, probe["request_id"], "telemetry")
        try:
            action.submit_invite_knights(action_binding, actor)
        except TransportError:
            pass
        else:
            raise AssertionError("decision published before the actor scope probe")
        scope_request = action.submit_actor_probe(action_binding, actor)
        assert scope_request["request_id"] == 2
        assert scope_request["staging"]["script"] == (root / "action-user" / "run" / REQUEST_FILENAME).read_text()
        assert not matches_request_event(scope_request, parse_telemetry(
            "ck3rt> v=1 kind=ack epoch=901 req=2 action=3 actor_hi=1 actor_lo=4465"))
        scope = action.ingest(["ck3rt> v=1 kind=complete epoch=901 req=2 action=3 actor_hi=1 actor_lo=4464 status=actor_scope"],
                              run_id="run-action", branch_id="branch-action")
        assert scope["execution_status"] == "actor_scope_matched"
        request = action.submit_invite_knights(action_binding, actor)
        assert request["request_id"] == 3
        assert request["scope_probe"] == scope
        assert request["staging"]["script"] == (root / "action-user" / "run" / REQUEST_FILENAME).read_text()
        assert not matches_request_event(request, parse_telemetry(
            "ck3rt> v=1 kind=ack epoch=901 req=3 action=1 actor_hi=1 actor_lo=4465"))
        assert action.ingest(["ck3rt> v=1 kind=ack epoch=901 req=3 action=1 actor_hi=1 actor_lo=4464"],
                             run_id="run-action", branch_id="branch-action")["phase"] == "received"
        terminal = action.ingest(["ck3rt> v=1 kind=complete epoch=901 req=3 action=1 actor_hi=1 actor_lo=4464 status=entry_invoked entry_invoked=1"],
                                 run_id="run-action", branch_id="branch-action")
        assert terminal["execution_status"] == "entry_invoked" and terminal["check_status"] == "UNKNOWN"
        old = Binding("run-old", "branch-old", "obs-old", 111)
        branch = SyntheticTransport(root / "branch-user", root / "branch.json")
        branch.submit_probe(old)
        branch.mark_timeout()
        sealed = branch.close_old_branch_unknown(old)
        assert sealed["sealed_unknown"]["phase"] == "unknown"
        assert (root / "branch-user" / "run" / REQUEST_FILENAME).read_text() == PULSE
        new = Binding("run-old", "branch-new", "obs-new", 222)
        try:
            branch.submit_probe(new)
        except TransportError:
            pass
        else:
            raise AssertionError("old branch barrier allowed a request")
        rebound = branch.submit_rebind(new, game_last_request_id=50)
        assert rebound["request_id"] == 51
        branch.ingest(["ck3rt> v=1 kind=ack epoch=222 req=51 action=2"],
                      run_id="run-old", branch_id="branch-new")
        assert branch.ingest(["ck3rt> v=1 kind=complete epoch=222 req=51 action=2 status=rebound"],
                             run_id="run-old", branch_id="branch-new")["execution_status"] == "bridge_rebound"
        branch.submit_probe(new)
        branch.ingest(["ck3rt> v=1 kind=complete epoch=222 req=52 action=0 status=probe"],
                      run_id="run-old", branch_id="branch-new")
        gui = branch.reserve_gui_action(new, "pause_to", True)
        assert gui["request_id"] == 53 and (root / "branch-user" / "run" / REQUEST_FILENAME).read_text() == PULSE
        assert branch.claim_gui_action_once(53)["phase"] == "unknown"
        try:
            branch.claim_gui_action_once(53)
        except TransportError:
            pass
        else:
            raise AssertionError("GUI callback was claimed twice")
        rejected = SyntheticTransport(root / "rejected-user", root / "rejected.json")
        rejected.submit_probe(old)
        rejected.close_old_branch_unknown(old)
        rebind_request = rejected.submit_rebind(new, game_last_request_id=0)
        assert rejected.ingest([
            f"ck3rt> v=1 kind=reject epoch=222 req={rebind_request['request_id']} action=2 reason=request_id_collision"
        ], run_id="run-old", branch_id="branch-new")["phase"] == "rejected"
        try:
            rejected.submit_probe(new)
        except TransportError:
            pass
        else:
            raise AssertionError("rejected rebind opened the new branch")
        effect = (Path(__file__).resolve().parent / "bridge" / "transport" / "common" /
                  "scripted_effects" / "ck3rt_transport.txt").read_text(encoding="utf-8-sig")
        gui_effect = (Path(__file__).resolve().parent / "bridge" / "transport" / "common" /
                      "scripted_guis" / "ck3rt_transport_gui.txt").read_text(encoding="utf-8-sig")
        widget = _poll_widget("ck3rt_check")
        assert widget.index("ExecuteConsoleCommand") < widget.index(".Execute( GuiScope.SetRoot")
        assert widget.count("name = ck3rt_stage") == widget.count("next = ck3rt_stage") == 1
        assert "name = _show" not in widget and "next = _show" not in widget
        staged = widget.split('name = ck3rt_stage',1)[1].split('\n\t\t}',1)[0]
        consumed = widget.split('name = ck3rt_tick',1)[1].split('\n\t\t}',1)[0]
        assert "trigger_on_create = yes" in staged and "next = ck3rt_tick" in staged
        assert f"on_finish = \"[ExecuteConsoleCommand('run {REQUEST_FILENAME}')]\"" in staged
        assert "GetScriptedGui" not in staged and "GetPlayer" not in staged
        assert 'on_finish = "[GetScriptedGui(\'ck3rt_request_consume_gui\').Execute(' in consumed
        assert 'GuiScope.SetRoot( GetPlayer.MakeScope ).End' in consumed
        assert "ExecuteConsoleCommand" not in consumed and "next = ck3rt_stage" in consumed
        meta = 'widget = {\n\tname = "meta_info"\n\tvisible = "[IsDefaultGUIMode]"\n}\n'
        hud = generate_gui("hud.gui", meta + HUD_ANCHOR + "}\n")
        console = generate_gui("console.gui", CONSOLE_ANCHOR)
        assert "ck3rt_hud_diagnostic_panel" in hud and "ck3rt_diagnostic_panel" in console
        assert hud.startswith(meta) and hud.count('name = "ck3rt_hud"') == 1
        assert hud.index('name = "timeline_widget"') < hud.index('name = "ck3rt_hud"')
        assert "parentanchor = top|right" in hud and "widgetanchor = bottom|right" in hud
        assert "position = { -10 -10 }" in hud and "allow_outside = yes" in hud
        assert "CK3RT v12 DIAGNOSTIC" in hud and "CK3RT v7 DIAGNOSTIC" in console
        for host, generated in (("hud", hud), ("console", console)):
            assert all(f"ck3rt_{host}_diagnostic_{field}" in generated for field in ("state", "root", "valid"))
            state = generated.split(f'name = "ck3rt_{host}_diagnostic_state"', 1)[1].split("\t\t}", 1)[0]
            assert "GetScriptedGui" not in state and "ck3rt_diag_root" not in state
            panel_name = "ck3rt_hud_diagnostic_panel" if host == "hud" else "ck3rt_diagnostic_panel"
            panel = generated.split(f'name = "{panel_name}"', 1)[1].split("\n\t}\n", 1)[0]
            assert "\\n" not in panel and "size = { 680 190 }" not in panel
            assert panel.count("raw_text =") == 10
        assert gui_effect.index("name = ck3rt_diag_root value = this") < gui_effect.index("ck3rt_pulse_effect = yes")
        assert "is_local_player" not in effect + gui_effect + compile_actor_probe(901, 2, 70000, source_request_id=1)
        assert "is_valid = { exists = root }" in gui_effect
        assert "global_var:ck3rt_wire_ready = 1" in gui_effect
        assert gui_effect.index("exists = global_var:ck3rt_wire_actor_lo") < gui_effect.index("remove_global_variable = ck3rt_wire_ready")
        assert gui_effect.index("this = global_var:ck3rt_wire_actor") < gui_effect.index("ck3rt_consume_effect = yes")
        assert "var:ck3rt_bound_epoch = 0 var:ck3rt_action = 0" in effect
        assert "var:ck3rt_req_actor_hi = var:ck3rt_last_actor_hi" in effect
        assert "var:ck3rt_req_actor_lo = var:ck3rt_last_actor_lo" in effect
        assert "ck3rt_invite_knights_effect = yes" in effect
    return {"offline_check": "PASS", "ack_is_not_terminal": True,
            "second_instance_single_flight": True, "unknown_is_not_replayed": True,
            "actor_scope_probe": True, "action_payload_correlation": True, "old_branch_rebind": True,
            "rebind_reject_keeps_barrier": True,
            "gui_claim_at_most_once": True, "game_live": "NOT_RUN"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("self-check")
    build = sub.add_parser("build")
    build.add_argument("--game-gui", type=Path, required=True)
    build.add_argument("--output-mod", type=Path, required=True)
    args = parser.parse_args()
    result = self_check() if args.command == "self-check" else build_candidate(args.game_gui, args.output_mod)
    print(json.dumps(result, indent=2))
