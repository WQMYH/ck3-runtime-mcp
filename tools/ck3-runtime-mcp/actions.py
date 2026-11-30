"""One fixed invite-knights attempt; durable checkpoints never authorize replay."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping
from uuid import uuid4

from observation import (ACTION_SOURCE_SCOPE, SUPPORTED_FIELDS, action_poll_scope,
                         fold_observation, poll_action_logs, poll_logs,
                         query_observed_fields, seed_cursor, transport_records)
from transport import Binding, LocalActor, Transport, TransportError
from mod_test_assertions import evaluate_assertions
from mod_test_dispatch import validate_payload

FLAG = "invite_knights_decision_active"
COUNT = "number_of_invite_knights_countdown"
FIELDS = ["player_character", "root_character", "prestige", FLAG, COUNT, "game_date"]
STAGES = {"before": 0, "actor": 3, "decision": 1, "after": 0}
STOPPED = {"done", "refused", "unknown", "blocked"}
REQUEST_KEYS = ("run_id", "branch_id", "epoch", "observation_id", "request_id",
                "action", "actor", "operation", "channel", "submitted_at_utc")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _unchanged_empty_action_capture(poll, cursor, binding):
    """Recognize a healthy capture with no new input to persist before ingest."""
    status = poll.get("source_status")
    debug = status.get("debug") if isinstance(status, dict) else None
    return (
        poll.get("records") == []
        and poll.get("gap") is False
        and poll.get("truncated") is False
        and poll.get("live_eligible") is True
        and poll.get("next_cursor") == cursor
        and cursor.get("historical") is False
        and all(poll.get(key) == getattr(binding, key) for key in ("run_id", "branch_id", "epoch"))
        and isinstance(debug, dict)
        and len(status) == 1
        and debug.get("status") == "CURRENT"
        and debug.get("pending_bytes", 0) == 0
        and cursor.get("sources", {}).get("debug", {}).get("blocked") is False
    )


class InviteKnights:
    """One explicit attempt; one serial caller must own this bound T1 journal."""
    VERSION = 1
    STAGE_ACTIONS = STAGES
    SAMPLE_FIELDS = FIELDS
    DECISION_STATUS = "entry_invoked"
    REQUEST_IDENTITY = REQUEST_KEYS
    SAMPLE_STAGES = ("before", "after")

    def __init__(self, transport: Transport, binding: Binding,
                 sources: Mapping[str, Path], *, max_age_seconds: float = 5,
                 checkpoint=None, saved: dict | None = None, cursor: dict | None = None,
                 initial_world: dict | None = None, scenario_world: dict | None = None,
                 capture=None) -> None:
        if type(max_age_seconds) not in (int, float) or not 0 < max_age_seconds <= 5:
            raise ValueError("sample age must be in (0, 5] seconds")
        if "debug" not in sources:
            raise ValueError("a trusted debug log source is required")
        self.transport, self.binding = transport, binding
        self.sources, self.max_age = dict(sources), max_age_seconds
        self.action_source_scope = (saved.get("action_source_scope") if isinstance(saved, dict)
                                    else ACTION_SOURCE_SCOPE)
        if self.action_source_scope not in {None, ACTION_SOURCE_SCOPE}:
            raise ValueError("unsupported durable action source scope")
        self.checkpoint = checkpoint
        self.capture = capture
        self.initial_world = deepcopy(initial_world)
        self.scenario_world = deepcopy(scenario_world)
        if self.initial_world is not None:
            from bootstrap import entry_world_fields
            self.SAMPLE_FIELDS = sorted(set(self.SAMPLE_FIELDS) | entry_world_fields(self.initial_world['spec']))
        self.cursor = deepcopy(cursor) if cursor is not None else (
            deepcopy(saved["cursor"]) if saved is not None else
            seed_cursor(binding.run_id, binding.branch_id,
                        {"debug": self.sources["debug"]} if self.action_source_scope else self.sources,
                        epoch=binding.epoch, at_end=True))
        self.attempt_id = uuid4().hex
        self.base_request_id = transport.slot["last_request_id"]
        self.generation = self.cursor["sources"]["debug"]["generation"]
        self.requests, self.samples = {}, {name: [] for name in self.SAMPLE_STAGES}
        self.inbox = None
        self.publication = "ready"
        self.stage = "new"
        self.request = self.observation = self.actor = None
        self.before = self.after = self.decision = self.terminal = None
        self.actor_scope = None
        self.check: dict = {"status": "PENDING"}
        self.error = None
        if saved is not None:
            self._restore(saved)

    def snapshot(self) -> dict:
        return deepcopy({"v": self.VERSION, "binding": asdict(self.binding),
            **({"action_source_scope": self.action_source_scope} if self.action_source_scope else {}),
            **({"initial_world": self.initial_world} if self.initial_world is not None else {}),
            **({"scenario_world": self.scenario_world} if self.scenario_world is not None else {}),
            **{key: getattr(self, key) for key in (
                "attempt_id", "base_request_id", "generation", "cursor", "stage", "publication",
                "requests", "samples", "inbox", "request", "terminal", "actor_scope",
                "decision", "check", "error")}})

    def _save(self) -> None:
        if self.checkpoint is not None:
            self.checkpoint(self)

    def _view(self, stage: str) -> dict | None:
        view = None
        for poll in self.samples[stage]:
            self._capture_scope(poll)
            if poll["next_cursor"]["sources"]["debug"]["generation"] != self.generation:
                raise ValueError("saved sample generation changed")
            view = fold_observation(poll, prior=view, request_binding=self.requests[stage])
        return view

    def _capture_scope(self, poll):
        if action_poll_scope(poll) != self.action_source_scope:
            raise ValueError("captured workflow source scope differs; preserve original evidence")

    def _poll(self, cursor):
        reader = poll_action_logs if self.action_source_scope else poll_logs
        return reader(self.binding.run_id, self.binding.branch_id, self.sources, cursor)

    def _terminal(self, result: dict, stage: str) -> None:
        if not isinstance(result, dict):
            raise ValueError("durable terminal is missing")
        request = self.requests[stage]
        if any(result.get(key) != request.get(key) for key in REQUEST_KEYS):
            raise ValueError("saved terminal does not match its fixed workflow request")
        view = fold_observation(result["terminal_evidence"], request_binding=request)
        if not any(record["raw"].rstrip("\r\n") == result["source_line"]
                   for record in view["transport_records"]):
            raise ValueError("saved terminal lacks authoritative T2 provenance")
        expected = "rejected" if view.get("terminal_phase") == "rejected" else {
            "before": "transport_probe_complete", "after": "transport_probe_complete",
            "actor": "actor_scope_matched", "decision": self.DECISION_STATUS}[stage]
        if result.get("phase") != view.get("terminal_phase") or result.get("execution_status") != expected:
            raise ValueError("saved terminal labels differ from validated wire evidence")

    def _restore(self, saved: dict) -> None:
        if not isinstance(saved, dict) or set(saved) != set(self.snapshot()) or saved["v"] != self.VERSION:
            raise ValueError("unsupported durable invite-knights attempt; inspect without restarting it")
        if saved["binding"] != asdict(self.binding):
            raise ValueError("workflow binding changed")
        if self.initial_world is not None and saved["initial_world"] != self.initial_world:
            raise ValueError("initial-world workflow differs from the owned immutable profile context")
        if self.scenario_world is not None and saved['scenario_world'] != self.scenario_world:
            raise ValueError('scenario transition witness changed during a stable actor attempt')
        for key in self.snapshot().keys() - {"v", "binding", "initial_world", "scenario_world"}:
            setattr(self, key, deepcopy(saved[key]))
        if (not isinstance(self.attempt_id, str) or len(self.attempt_id) != 32
                or self.stage not in {*STAGES, *STOPPED, "new"}
                or self.publication not in {"ready", "intent", "bound"}
                or type(self.base_request_id) is not int or self.base_request_id < 0
                or not isinstance(self.requests, dict) or not isinstance(self.samples, dict)
                or set(self.samples) != set(self.SAMPLE_STAGES)
                or any(self.cursor.get(k) != v for k, v in asdict(self.binding).items() if k != "observation_id")
                or self.cursor["sources"]["debug"]["generation"] != self.generation):
            raise ValueError("incompatible durable workflow state")
        if self.initial_world is not None and self.check.get("status") == "PASSED" and self.stage != "done":
            raise ValueError("initial-world PASS requires the completed before/after proofs")
        previous = self.base_request_id
        for stage, action in self.STAGE_ACTIONS.items():
            if stage not in self.requests:
                if any(later in self.requests for later in list(STAGES)[list(STAGES).index(stage) + 1:]):
                    raise ValueError("workflow skipped a fixed stage")
                break
            request = self.requests[stage]
            if (not isinstance(request, dict)
                    or any(request.get(k) != v for k, v in asdict(self.binding).items())
                    or type(request.get("request_id")) is not int or request["request_id"] != previous + 1
                    or request.get('action') != action
                    or (action is not None and type(request.get('action')) is not int)
                    or (action is None and request.get('channel') != 'gui')):
                raise ValueError("workflow request identity or allocation changed")
            previous = request["request_id"]
        if set(self.requests) - set(STAGES):
            raise ValueError("unknown workflow request stage")
        if self.publication == "intent":
            self.stage, self.error = "unknown", "interrupted publication; inspect the existing slot/journal, never replay"
            self.check = {"status": "UNKNOWN"}
            return
        if self.requests:
            latest_stage = next(stage for stage in reversed(STAGES) if stage in self.requests)
            latest = self.requests[latest_stage]
            current = self.transport.state["pending"] or self.transport.state["last_result"] or {}
            if (self.request != latest or (self.stage not in {"done", "refused"}
                    and any(current.get(k) != latest.get(k) for k in self.REQUEST_IDENTITY))
                    or (self.stage in STAGES and self.stage != latest_stage)):
                raise ValueError("workflow and authoritative journal differ; preserve both for inspection")
            if self.stage in {"done", "refused"}:
                self._terminal(self.terminal, latest_stage)
                if self.stage == "refused" and self.terminal["phase"] != "rejected":
                    raise ValueError("unsupported terminal workflow stage")
        elif self.stage != "new" or self.transport.slot["last_request_id"] != self.base_request_id:
            raise ValueError("unstarted workflow no longer matches the shared allocation")
        if self.stage in {"actor", "decision", "after", "done"}:
            self._restore_actor_chain(scope_required=self.stage != "actor")
        if self.stage in {"after", "done"}:
            self._terminal(self.decision, "decision")
        if self.stage == "done":
            self._restore_done(latest_stage)

    def _restore_actor_chain(self, *, scope_required):
        self.before = self._sample(self._view("before"), self.requests["before"], fresh=False)
        self.actor = LocalActor(self.binding, "character", self.before["typed_fields"]["player_character"]["id"],
                                self.requests["before"]["request_id"], "telemetry")
        for stage in ("actor", "decision"):
            if stage in self.requests and self.requests[stage].get("actor") != {
                "kind": "character", "id": self.actor.id,
                "source_probe_request_id": self.actor.probe_request_id, "source_kind": "telemetry"}:
                raise ValueError("durable actor differs from typed before-probe")
        if scope_required:
            self._terminal(self.actor_scope, "actor")
            if self.actor_scope.get("execution_status") != "actor_scope_matched":
                raise ValueError("durable actor scope was not confirmed")

    def _restore_done(self, latest_stage):
        if latest_stage != 'after':
            raise ValueError('unsupported terminal workflow stage')
        self.after = self._sample(self._view('after'), self.requests['after'], fresh=False)
        self.check = self._compare()

    def _decision_complete(self):
        self._send('after', self.transport.submit_probe)

    def result(self) -> dict:
        return deepcopy({
            "operation": "decision.invite_knights", "stage": self.stage,
            "attempt_id": self.attempt_id,
            "request": self.request, "transport_result": self.terminal,
            "actor_scope_result": self.actor_scope, "decision_result": self.decision,
            "execution_status": (self.decision or {}).get("execution_status",
                                  (self.decision or {}).get("phase", "not_submitted")),
            "check_status": self.check["status"], "check": self.check,
            "before": self.before, "after": self.after, "error": self.error,
            "current_observation": self.observation if self.stage in {"before", "after", "blocked"} else None,
            "evidence_kind": "bound_telemetry", "runtime_verified": False,
        })

    def _send(self, stage: str, method, *args) -> None:
        submitted = _now().isoformat()  # T2 requires time recorded BEFORE publish.
        self.stage, self.observation = stage, None
        self.request = self.terminal = None
        self.inbox, self.publication = None, "intent"
        if stage == "decision":
            self.decision = {"execution_status": "UNKNOWN"}
        self._save()  # Intent first; losing the allocated-request callback cannot cause a retry.

        def allocated(pending):
            previous = max([self.base_request_id] + [r["request_id"] for r in self.requests.values()])
            if pending["request_id"] != previous + 1:
                raise TransportError("another request intervened in this workflow; inspect the shared owner")
            if stage in {"actor", "decision"}:
                self._fresh(self.before)
            self.request = deepcopy(pending)
            self.requests[stage] = deepcopy(pending)
            self.publication = "bound"
            self._save()  # Exact real ID, after T1 ownership and before wire publication.
            if stage in {"actor", "decision"}:
                self._fresh(self.before)  # Checkpoint latency cannot renew the original sample.

        try:
            self.request = method(self.binding, *args, submitted_at_utc=submitted, before_publish=allocated)
            self.terminal = self.request
            if stage == "decision":
                self.decision = self.request
        except (OSError, ValueError, TransportError) as exc:
            # Publication can fail after the journal was saved. Never retry here.
            self.stage, self.error = "unknown", str(exc)
            self.check = {"status": "UNKNOWN", "reason": "inspect_T1_journal_before_recovery"}

    def _fresh(self, observation: dict) -> None:
        interval = observation.get("sampled_interval_utc") or {}
        try:
            lower = datetime.fromisoformat(interval["after"])
            upper = datetime.fromisoformat(interval["before"])
            now = _now()
            fresh = lower.tzinfo and upper.tzinfo and lower <= upper <= now
            fresh = fresh and (now - lower).total_seconds() <= self.max_age
        except (KeyError, TypeError, ValueError):
            fresh = False
        if not observation.get("live_available") or not fresh:
            raise ValueError("bounded fresh same-request observation required")

    def _sample(self, view=None, request=None, *, fresh=True) -> dict:
        view = self.observation if view is None else view
        request = self.request if request is None else request
        if not isinstance(view, dict) or view.get("identity_conflicts") or not view.get("sampled_interval_utc"):
            raise ValueError("sample lacks validated state-before-complete evidence")
        if fresh:
            self._fresh(view)
        query = query_observed_fields(view, self.SAMPLE_FIELDS, allowed_fields=SUPPORTED_FIELDS, live_required=fresh)
        missing = set(query["missing_fields"])
        if query["missing_reasons"].get(COUNT) == "VARIABLE_NOT_SET":
            missing.discard(COUNT)
        if query["errors"] or query["conversion_errors"] or missing:
            raise ValueError("decision sample has missing or invalid typed fields")
        if self.scenario_world is not None:
            from yu_succession import qualify_world
            if fresh:
                qualify_world(self.scenario_world, view)
            elif (query['typed_values'].get('game_date') != self.scenario_world['date']
                  or query['typed_values'].get('player_character') != self.scenario_world['player']):
                raise ValueError('durable scenario sample differs from its witnessed world')
        elif self.initial_world is not None:
            from bootstrap import validate_entry_world
            validate_entry_world(self.initial_world['spec'], query['typed_values'])
        identity = view["identity_probe"]
        expected = {"run_id": self.binding.run_id, "branch_id": self.binding.branch_id,
                    "epoch": self.binding.epoch, "observation_id": self.binding.observation_id,
                    "request_id": request["request_id"], "source": "debug",
                    "log_generation": self.cursor["sources"]["debug"]["generation"]}
        if any(identity.get(key) != value for key, value in expected.items()):
            raise ValueError("sample binding, request or log generation mismatch")
        if identity["same_character"] is not True or identity["player"] != identity["root"]:
            raise ValueError("player and ROOT must identify the same typed character")
        if self.actor and identity["player"] != {"kind": "character", "id": self.actor.id}:
            raise ValueError("player changed during the decision attempt")
        return deepcopy(view)

    def _compare(self) -> dict:
        before, after = self.before["typed_fields"], self.after["typed_fields"]
        delta = after["prestige"] - before["prestige"]
        same_date = before["game_date"] == after["game_date"]
        changed = (before[FLAG], before.get(COUNT)) != (after[FLAG], after.get(COUNT))
        result = {
            "status": "INCONCLUSIVE", "same_game_date": same_date,
            "prestige_delta": delta, "flag_before": before[FLAG], "flag_after": after[FLAG],
            "countdown_before": before.get(COUNT), "countdown_after": after.get(COUNT),
            "date_before": before["game_date"], "date_after": after["game_date"],
            "paused": self.after["typed_fields"].get("paused"),
            "cost_check": "UNKNOWN", "expected_prestige_cost": None,
            "cost_reason": "culture discount and dynasty/activity modifiers are not observed",
            "causal_attribution": "unverified; unrelated same-day changes are possible",
            "comparison_basis": "legacy 1.19.0.6 expectations; not verified for CK3 1.20",
        }
        # 1.19.0.6 common/decisions/00_guest_decisions.txt:54-80,96-115.
        # The engine chooses cost (including zero) and countdown 3 or 3+2.
        if not same_date:
            result["reason"] = "game_date_changed; delayed consumers or other changes may intervene"
        elif self.decision["execution_status"] == "rejected":
            result["status"] = "OBSERVED_UNCHANGED" if not changed and delta == 0 else "INCONCLUSIVE"
        elif not after[FLAG] or after.get(COUNT) not in (3, 5):
            result["status"] = "CONTRADICTED"
        elif changed and delta <= 0:
            result["status"] = "OBSERVED_PARTIAL"
        return result

    def step(self) -> dict:
        """At most one bounded poll and one next submission; no waits or retries."""
        if self.stage == "new":
            self._send("before", self.transport.submit_probe)
            self._save()
            return self.result()
        if self.stage in STOPPED:
            return self.result()
        try:
            if self.inbox is None:
                poll = (self.capture(self.cursor) if self.capture is not None else
                        self._poll(self.cursor))
                self._capture_scope(poll)
                publication_ready = getattr(self.capture, "publication_ready", None)
                defer_empty_inbox = (
                    type(self) in (RuntimeDebug, RuntimeClock)
                    and _unchanged_empty_action_capture(poll, self.cursor, self.binding)
                    and (self.capture is None or (callable(publication_ready) and publication_ready()))
                )
                self.inbox, self.cursor = poll, poll["next_cursor"]
                if self.stage in self.samples and (poll["records"] or not poll["live_eligible"]):
                    self.samples[self.stage].append(deepcopy(poll))
                if not defer_empty_inbox:
                    self._save()  # Persist new captures before T1 consumes them.
            else:
                # A recovered capture keeps its original timestamps. Inspect the current
                # source once for rotation, without advancing past this unconsumed inbox.
                current = self._poll(self.cursor)
                if current["gap"] or current["next_cursor"]["sources"]["debug"]["generation"] != self.generation:
                    raise ValueError("log generation changed after captured workflow progress")
            poll = self.inbox
            self._capture_scope(poll)
            if (poll["next_cursor"]["sources"]["debug"]["generation"] != self.generation
                    or poll["gap"]):
                raise ValueError("workflow log generation changed; explicit recovery required")
            terminal = self.transport.ingest(transport_records(poll), poll=poll,
                                            run_id=self.binding.run_id, branch_id=self.binding.branch_id)
            if terminal.get("phase") == "idle":
                terminal = terminal.get("last_result") or {}
            if any(terminal.get(key) != self.request[key] for key in
                   ("run_id", "branch_id", "epoch", "observation_id", "request_id", "action")):
                raise ValueError("T1 journal result does not match this workflow request")
            self.terminal, self.inbox = terminal, None
            if self.stage == "decision":
                self.decision = {**terminal, "observed_at_utc": _now().isoformat()}
            self.observation = deepcopy(self.transport.state.get("transport_observation"))
            if terminal["phase"] == "unknown":
                if (terminal.get('channel') == 'gui' and terminal.get('gui_claimed') and not terminal.get('reason')
                        and (_now()-datetime.fromisoformat(terminal['submitted_at_utc'])).total_seconds() <= 30):
                    self.check = {'status': 'PENDING', 'reason': 'claimed_once_waiting_for_native_result'}
                else:
                    self.stage, self.check = "unknown", {"status": "UNKNOWN"}
            elif (terminal["phase"] in {"complete", "rejected"} and not poll["truncated"]
                  and (self.capture is None or self.capture.publication_ready())):
                if self.stage == "decision":
                    self._decision_complete()
                elif terminal["phase"] == "rejected":
                    self.stage, self.error = "refused", terminal.get("reason")
                    self.check = {"status": "UNKNOWN" if self.decision else "NOT_APPLICABLE"}
                elif self.stage == "before":
                    self.before = self._sample()
                    self.actor = LocalActor(self.binding, "character",
                                            self.before["typed_fields"]["player_character"]["id"],
                                            self.request["request_id"], "telemetry")
                    self._send("actor", self.transport.submit_actor_probe, self.actor)
                elif self.stage == "actor":
                    self.actor_scope = deepcopy(terminal)
                    self.before = self._sample(self._view("before"), self.requests["before"])
                    self._fresh(self.before)
                    if terminal.get("execution_status") != "actor_scope_matched":
                        raise ValueError("T1 did not confirm the game-side actor scope")
                    self._send("decision", self._submit_effect, self.actor)
                elif self.stage == "after":
                    self.after = self._sample()
                    if self.after["log_generation"] != self.before["log_generation"]:
                        raise ValueError("before/after log generations differ")
                    self.check, self.stage = self._compare(), "done"
        except (OSError, ValueError, TransportError) as exc:
            self.stage, self.error = "blocked", str(exc)
            self.check = {"status": "UNKNOWN"}
        self._save()
        return self.result()

    def _submit_effect(self, binding, actor, **parameters):
        return self.transport.submit_invite_knights(binding, actor, **parameters)


class ModScriptTest(InviteKnights):
    """The same durable actor workflow with one approved preloaded Mod entry."""
    VERSION = 2
    STAGE_ACTIONS = {**STAGES, "decision": 4}
    DECISION_STATUS = "mod_test_invoked"
    REQUEST_IDENTITY = REQUEST_KEYS + ("mod_test",)
    SAMPLE_STAGES = ("before", "decision", "after")

    def __init__(self, *args, mod_test=None, saved=None, **parameters):
        self.mod_test = validate_payload(saved["mod_test"] if saved is not None else mod_test)
        if mod_test is not None and self.mod_test != validate_payload(mod_test):
            raise ValueError("Mod workflow selection/arguments changed")
        self.SAMPLE_FIELDS = sorted({'player_character', 'root_character', 'game_date'} |
                                   {a['field'] for a in self.mod_test['definition']['assertions']})
        super().__init__(*args, saved=saved, **parameters)
        from mod_test_dispatch import is_pfa1_fixture, PFA1_FIXTURE_FIELD_TYPES
        if is_pfa1_fixture(self.mod_test):
            from bootstrap import is_pfa1_world
            if not self.initial_world or not is_pfa1_world(self.initial_world['spec']):
                raise ValueError('fixed fixture requires its new owned Vanilla1178 policy')
            self.SAMPLE_FIELDS = sorted(set(self.SAMPLE_FIELDS) | set(PFA1_FIXTURE_FIELD_TYPES))

    def snapshot(self):
        return {**super().snapshot(), "mod_test": deepcopy(self.mod_test)}

    def _sample(self, view=None, request=None, *, fresh=True):
        from yu_succession import is_death_entry
        result = super()._sample(view, request, fresh=fresh)
        from mod_test_dispatch import is_pfa1_fixture
        if is_pfa1_fixture(self.mod_test):
            actual = self.request if request is None else request
            if actual['request_id'] == self.requests['before']['request_id'] and (
                    result['typed_fields']['pfa1_dirty_count'] != 0
                    or result['typed_fields']['pfa1_fixture_claimed'] is not False):
                raise ValueError('fixture baseline is dirty or already claimed; no retry/clearing')
        if is_death_entry(self.mod_test) and result['typed_fields'].get('paused') is not True:
            raise ValueError('fixed death entry requires a measured paused source before publication')
        return result

    def _terminal(self, result, stage):
        super()._terminal(result, stage)
        if stage == 'decision' and (result.get('mod_test') != self.mod_test or
                                    self.requests[stage].get('mod_test') != self.mod_test):
            raise ValueError('Mod entry result differs from the durable selection/arguments')

    def _submit_effect(self, binding, actor, **parameters):
        return self.transport.submit_mod_script_test(binding, actor, self.mod_test,
            scenario_world=self.scenario_world, **parameters)

    def _compare(self):
        check = self._compare_business()
        from observation import project_pfa1_execution_context
        context = project_pfa1_execution_context(self.decision, self.requests.get('decision'), self.generation)
        if context is not None:
            check['execution_context'] = context
        return check

    def _compare_business(self):
        if (not self.decision or self.decision.get('phase') != 'complete'
                or self.decision.get('execution_status') != self.DECISION_STATUS):
            return {'status': 'INCONCLUSIVE', 'assertions': [], 'errors': ['Mod entry was not confirmed']}
        from mod_test_dispatch import is_pfa1_entry
        if is_pfa1_entry(self.mod_test):
            from observation import validate_pfa1_witness
            errors = validate_pfa1_witness(self.before, self.after, self.requests, self.decision)
            if errors:
                return {'status': 'INCONCLUSIVE', 'assertions': [], 'errors': errors}
        from mod_test_dispatch import is_pfa1_fixture
        if is_pfa1_fixture(self.mod_test):
            from observation import validate_pfa1_fixture_witness
            errors = validate_pfa1_fixture_witness(self.before, self.after, self.requests, self.decision)
            if errors:
                return {'status': 'INCONCLUSIVE', 'assertions': [], 'errors': errors}
        from mod_test_dispatch import is_pfa1_model
        if is_pfa1_model(self.mod_test):
            from observation import validate_pfa1_model_witness
            errors = validate_pfa1_model_witness(self.before, self.after, self.requests, self.decision)
            if errors:
                return {'status': 'INCONCLUSIVE', 'assertions': [], 'errors': errors}
        from mod_test_dispatch import is_pfa1_native_report
        if is_pfa1_native_report(self.mod_test):
            from observation import validate_pfa1_native_report_witness
            errors=validate_pfa1_native_report_witness(self.before,self.after,self.requests,self.decision)
            if errors:
                return {'status':'INCONCLUSIVE','assertions':[],'errors':errors}
        return evaluate_assertions(self.mod_test['definition']['assertions'],
            self.before['typed_fields'], self.after['typed_fields'], self.mod_test['arguments'])

    def result(self):
        result = super().result()
        result.update(workflow='mod.script_test', test_id=self.mod_test['definition']['id'],
                      arguments=deepcopy(self.mod_test['arguments']), dispatch_id=self.mod_test['dispatch_id'])
        result['current_observation'] = deepcopy(self.observation)
        captures = self.samples.get('decision', [])
        result['observed_refusals'] = [deepcopy(record) for record in
            (captures[-1]['records'] if captures else []) if (record.get('telemetry') or {}).get('kind') == 'reject']
        if self.stage == 'decision':
            result['stage'] = 'execute'
        if self.stage == 'done':
            result['fresh_result'] = bool(self.after and self.after.get('live_available'))
        return result


class RuntimeDebug(ModScriptTest):
    """Declared core controls with generic probes and same-effect differences."""
    VERSION = 7

    def __init__(self, *args, mod_test=None, world_provenance=None, saved=None, **parameters):
        from runtime_debug import validate_operation
        self.mod_test = validate_operation(validate_payload(saved['mod_test'] if saved is not None else mod_test),
                                           historical=saved is not None)
        if self.mod_test['dispatch_id'] != 1:
            raise ValueError('debug workflow requires the declared core operation')
        if mod_test is not None and self.mod_test != validate_payload(mod_test):
            raise ValueError('debug operation or arguments changed')
        self.world_provenance = deepcopy(world_provenance)
        if saved is not None and saved.get('world_provenance') != self.world_provenance:
            raise ValueError('debug owned-entry provenance changed')
        self.SAMPLE_FIELDS = ['player_character', 'root_character', 'game_date']
        parameters.pop('initial_world', None)
        parameters.pop('scenario_world', None)
        InviteKnights.__init__(self, *args, saved=saved, initial_world=None, scenario_world=None, **parameters)

    def _preentry_check(self):
        from runtime_debug import preentry_result
        value = preentry_result(self.samples['decision'], request=self.requests['decision'],
                                terminal=self.decision)
        if value.get('preentry_terminal_verified') is not True:
            raise ValueError('pre-entry refusal lacks original negative terminal authority')
        return {'status': 'NOT_APPLICABLE', 'debug_result': value}

    def _decision_complete(self):
        if self.decision.get('preentry_terminal') is True:
            self.check = self._preentry_check()
            self.stage, self.error = 'refused', self.check['debug_result']['reason']
            return
        super()._decision_complete()

    def _restore(self, saved):
        super()._restore(saved)
        if self.stage != 'refused' or 'decision' not in self.requests:
            return
        if (set(self.requests) != {'before', 'actor', 'decision'} or self.after is not None
                or self.samples['after'] or self.terminal.get('preentry_terminal') is not True
                or self.decision.get('source_line') != self.terminal.get('source_line')
                or self.decision.get('terminal_evidence') != self.terminal.get('terminal_evidence')):
            raise ValueError('unsupported refused decision chain')
        self.before = self._sample(self._view('before'), self.requests['before'], fresh=False)
        self.actor = LocalActor(self.binding, 'character', self.before['typed_fields']['player_character']['id'],
                                self.requests['before']['request_id'], 'telemetry')
        actor = {'kind': 'character', 'id': self.actor.id,
                 'source_probe_request_id': self.actor.probe_request_id, 'source_kind': 'telemetry'}
        if any(self.requests[stage].get('actor') != actor for stage in ('actor', 'decision')):
            raise ValueError('refused decision changed the original actor')
        self._terminal(self.actor_scope, 'actor')
        if self.actor_scope.get('phase') != 'complete' or self.actor_scope.get('execution_status') != 'actor_scope_matched':
            raise ValueError('refused decision lacks its original actor-scope terminal')
        self._terminal(self.decision, 'decision')
        self.check = self._preentry_check()

    def snapshot(self):
        return {**super().snapshot(), 'world_provenance': deepcopy(self.world_provenance)}

    def _sample(self, view=None, request=None, *, fresh=True):
        return InviteKnights._sample(self, view, request, fresh=fresh)

    def _compare(self):
        from runtime_debug import validate_debug_result
        value = validate_debug_result(self.samples.get('decision', []),
            request=self.requests.get('decision'), terminal=self.decision)
        return {'status': {'DONE': 'PASSED', 'FAILED': 'FAILED', 'REFUSED': 'NOT_APPLICABLE'}.get(value['status'], 'INCONCLUSIVE'),
                'debug_result': value}

    def result(self):
        result = super().result()
        return dict(result, workflow='runtime.debug', debug_operation=self.mod_test['definition']['id'],
                    debug_result=deepcopy(self.check.get('debug_result')))


class EngineClock(InviteKnights):
    """One native pause/day operation in the same four-stage current-actor workflow."""
    VERSION = 3
    STAGE_ACTIONS = {**STAGES, 'decision': None}
    SAMPLE_FIELDS = ['player_character', 'root_character', 'game_date', 'paused']
    SAMPLE_STAGES = ('before', 'decision', 'after')
    DECISION_STATUS = 'gui_completed'

    def __init__(self, *args, clock_operation=None, saved=None, **parameters):
        self.clock_operation = saved['clock_operation'] if saved is not None else clock_operation
        if self.clock_operation not in {'pause_to', 'advance_days'}:
            raise ValueError('fixed pause/day operation required')
        if clock_operation is not None and clock_operation != self.clock_operation:
            raise ValueError('clock operation changed')
        super().__init__(*args, saved=saved, **parameters)

    def snapshot(self):
        return {**super().snapshot(), 'clock_operation': self.clock_operation}

    def _terminal(self, result, stage):
        if stage != 'decision':
            return super()._terminal(result, stage)
        from clock_and_saves import gui_result
        request = self.requests[stage]
        actual = gui_result(result['terminal_evidence'], request)
        if (actual is None or any(actual[key] != result.get(key)
                for key in ('phase', 'execution_status', 'source_line'))
                or (actual['phase'] == 'rejected' and (actual['reason'] != result.get('reason')
                    or result.get('paused_by_event') is not True))
                or any(result.get(k) != request.get(k) for k in (*REQUEST_KEYS, 'gui_modal_block'))):
            raise ValueError('saved clock result lacks original matching native evidence')

    def _finish_modal_refusal(self):
        self._terminal(self.decision, 'decision')
        if self.decision.get('execution_status') != 'gui_blocked':
            raise ValueError('clock refusal lacks an original modal terminal')
        self.stage, self.error = 'refused', self.decision['reason']
        self.check = {'status': 'NOT_APPLICABLE', 'reason': self.error,
                      'game_date': self.decision['game_date'], 'paused_by_event': True}

    def _decision_complete(self):
        if self.decision.get('phase') == 'rejected':
            self._finish_modal_refusal()
            return
        super()._decision_complete()

    def _restore(self, saved):
        super()._restore(saved)
        if self.stage != 'refused' or 'decision' not in self.requests:
            return
        if (set(self.requests) != {'before', 'actor', 'decision'} or self.after is not None
                or self.samples['after'] or self.decision.get('source_line') != self.terminal.get('source_line')
                or self.decision.get('terminal_evidence') != self.terminal.get('terminal_evidence')):
            raise ValueError('unsupported refused clock chain')
        self._restore_actor_chain(scope_required=True)
        self._finish_modal_refusal()

    def _submit_effect(self, binding, actor, **parameters):
        return self.transport.submit_gui_clock(binding, actor, self.clock_operation, **parameters)

    def _sample(self, view=None, request=None, *, fresh=True):
        request = self.request if request is None else request
        if request != self.requests.get('after'):
            return super()._sample(view, request, fresh=fresh)
        initial, scenario, actor = self.initial_world, self.scenario_world, self.actor
        try:
            self.initial_world = self.scenario_world = self.actor = None
            return super()._sample(view, request, fresh=fresh)
        finally:
            self.initial_world, self.scenario_world, self.actor = initial, scenario, actor

    def _compare(self):
        target = self.requests['decision']['target_game_date']
        good = (self.decision.get('phase') == 'complete'
                and self.after['typed_fields']['game_date'] == target
                and self.after['typed_fields'].get('paused') is True)
        return {'status': 'PASSED' if good else 'FAILED', 'target_game_date': target,
                'gameplay_acceptance': 'NOT_CLAIMED'}

    def result(self):
        from yu_succession import fold_frames
        result = super().result()
        frames = None
        for stage in self.SAMPLE_STAGES:
            for poll in self.samples.get(stage, []):
                frames = fold_frames({**poll, 'observation_id': self.binding.observation_id}, frames)
        return {**result, 'workflow': 'engine.clock', 'clock_operation': self.clock_operation,
                'yu_frames': frames, 'current_observation': deepcopy(self.observation)}


class RuntimeClock(EngineClock):
    """Generic clock controls retain entry provenance without fixture eligibility."""
    VERSION = 6

    def __init__(self, *args, world_provenance=None, saved=None, **parameters):
        self.world_provenance = deepcopy(world_provenance)
        if saved is not None and saved.get('world_provenance') != self.world_provenance:
            raise ValueError('runtime clock owned-entry provenance changed')
        super().__init__(*args, saved=saved, initial_world=None, scenario_world=None, **parameters)

    def snapshot(self):
        return {**super().snapshot(), 'world_provenance': deepcopy(self.world_provenance)}


class NativeSaveGuard(InviteKnights):
    """Acquire actual modal safety facts; it cannot serialize, load or qualify death."""
    VERSION = 4
    STAGE_ACTIONS = {**STAGES, 'decision': None}
    SAMPLE_FIELDS = ['player_character', 'root_character', 'game_date', 'paused']
    SAMPLE_STAGES = ('before', 'decision', 'after')
    DECISION_STATUS = 'native_guards_measured'

    def _submit_effect(self, binding, actor, **parameters):
        return self.transport.submit_gui_clock(binding, actor, 'native_save_guard', **parameters)

    def _terminal(self, result, stage):
        if stage != 'decision':
            return super()._terminal(result, stage)
        from clock_and_saves import native_guard_result
        actual = native_guard_result(result['terminal_evidence'], self.requests[stage])
        if (actual is None or actual['source_line'] != result.get('source_line')
                or result.get('phase') != actual['phase']
                or result.get('execution_status') != actual['execution_status']
                or result.get('native_facts') != actual['native_facts']
                or result.get('atomic_collision_safety') != 'UNQUALIFIED'
                or any(result.get(k) != self.requests[stage].get(k) for k in REQUEST_KEYS)):
            raise ValueError('native guard result lacks original actual modal evidence')

    def _compare(self):
        good = (self.after['typed_fields']['game_date'] == self.before['typed_fields']['game_date']
                and self.after['typed_fields']['paused'] is True
                and all(self.after['typed_fields'][key] == self.before['typed_fields'][key]
                        for key in ('player_character', 'root_character')))
        return {'status': 'MEASURED' if good else 'UNKNOWN',
                'native_facts': deepcopy(self.decision['native_facts']),
                'atomic_collision_safety': 'UNQUALIFIED', 'save_or_load_issued': False}

    def result(self):
        return {**super().result(), 'workflow': 'native.save_guard'}


class NativeCheckpoint(InviteKnights):
    VERSION = 5
    STAGE_ACTIONS = {**STAGES, 'decision': None}
    SAMPLE_FIELDS = ['player_character', 'root_character', 'game_date', 'paused']
    SAMPLE_STAGES = ('before', 'decision', 'after')
    DECISION_STATUS = 'checkpoint_completed'

    def __init__(self, *args, checkpoint_mode=None, checkpoint_context=None, saved=None, **parameters):
        self.checkpoint_mode = saved['checkpoint_mode'] if saved else checkpoint_mode
        self.checkpoint_context = deepcopy(saved['checkpoint_context'] if saved else checkpoint_context)
        if self.checkpoint_mode not in {'owned_save', 'owned_mark_b', 'owned_load'}:
            raise ValueError('only the fixed owned checkpoint transaction is supported')
        if checkpoint_mode is not None and checkpoint_mode != self.checkpoint_mode:
            raise ValueError('checkpoint mode changed during reconstruction')
        if checkpoint_context is not None and saved and checkpoint_context != self.checkpoint_context:
            raise ValueError('checkpoint ownership context changed during reconstruction')
        super().__init__(*args, saved=saved, **parameters)

    def snapshot(self):
        return {**super().snapshot(), 'checkpoint_mode': self.checkpoint_mode,
                'checkpoint_context': deepcopy(self.checkpoint_context)}

    def _submit_effect(self, binding, actor, **parameters):
        from bootstrap import OwnedDomain
        context = deepcopy(self.checkpoint_context)
        domain = OwnedDomain(Path(context['domain_path']))
        context['qualification'] = domain.qualify(self.actor_scope['actor_proof']['probe'], context['qualification']['launch'], self.before)
        # The caller callback sees the actual possibly-issued context in the original journal.
        return self.transport.submit_gui_clock(binding, actor, self.checkpoint_mode, checkpoint_context=context, **parameters)

    def _terminal(self, result, stage):
        if stage != 'decision':
            return super()._terminal(result, stage)
        from clock_and_saves import checkpoint_result
        actual = checkpoint_result(self.requests[stage], result['checkpoint_frames'], acquire=False)
        if (not actual or actual['phase'] != 'complete' or actual['source_line'] != result.get('source_line')
                or any(result.get(k) != self.requests[stage].get(k) for k in REQUEST_KEYS)
                or actual['marker'] != result.get('marker')):
            raise ValueError('checkpoint result lacks same original native terminal evidence')

    def _compare(self):
        good = (self.after['typed_fields']['game_date'] == self.before['typed_fields']['game_date']
                and self.after['typed_fields']['paused'] is True
                and all(self.after['typed_fields'][k] == self.before['typed_fields'][k] for k in ('player_character', 'root_character'))
                and self.decision.get('execution_status') == 'checkpoint_completed')
        return {'status': 'PASSED' if good else 'UNKNOWN', 'operation': self.checkpoint_mode,
                'marker': self.decision.get('marker')}

    def result(self):
        return {**super().result(), 'workflow': 'native.owned_checkpoint', 'checkpoint_mode': self.checkpoint_mode}


class RuntimeCheckpoint(NativeCheckpoint):
    """Owned native Save/Load with current-world authority and immutable artifact facts."""
    VERSION = 8

    def __init__(self, *args, world_provenance=None, checkpoint_mode=None,
                 checkpoint_context=None, saved=None, **parameters):
        from runtime_checkpoint import SaveContext, LoadContext
        mode = saved['checkpoint_mode'] if saved is not None else checkpoint_mode
        context = saved['checkpoint_context'] if saved is not None else checkpoint_context
        schema = SaveContext if mode == 'owned_save' else LoadContext
        schema.from_dict(context)
        self.world_provenance = deepcopy(world_provenance)
        self.branch_intent = deepcopy(saved.get('branch_intent')) if saved is not None else None
        if saved is not None and saved.get('world_provenance') != self.world_provenance:
            raise ValueError('runtime checkpoint owned-entry provenance changed')
        parameters.pop('initial_world', None)
        parameters.pop('scenario_world', None)
        super().__init__(*args, checkpoint_mode=checkpoint_mode, checkpoint_context=checkpoint_context,
                         saved=saved, initial_world=None, scenario_world=None, **parameters)
        if self.stage != 'done' and self.branch_intent is not None:
            raise ValueError('branch intent precedes the actual loaded-world terminal')

    def snapshot(self):
        return {**super().snapshot(), 'world_provenance': deepcopy(self.world_provenance),
                'branch_intent': deepcopy(self.branch_intent)}

    def _submit_effect(self, binding, actor, **parameters):
        from bootstrap import OwnedDomain
        context = deepcopy(self.checkpoint_context)
        domain = OwnedDomain(Path(context['domain_path']))
        qualification = domain.qualify(self.actor_scope['actor_proof']['probe'],
            context['qualification']['launch'], self.before, entry=False)
        launch = qualification.get('launch')
        if (qualification.get('domain') != context['qualification']['domain']
                or type(launch) is not dict
                or any(type(launch.get(key)) is not type(value) or launch.get(key) != value
                       for key, value in context['owned_origin']['launch'].items())):
            raise ValueError('current checkpoint actor belongs to another owned child/domain')
        return self.transport.submit_gui_clock(binding, actor, self.checkpoint_mode,
                                                checkpoint_context=context, **parameters)

    def _loaded_intent(self):
        from runtime_checkpoint import loaded_branch_intent
        self._terminal(self.decision, 'decision')
        return loaded_branch_intent(self.checkpoint_context, self.requests['decision'], self.decision).to_dict()

    def _decision_complete(self):
        if self.checkpoint_mode != 'owned_load' or self.decision.get('phase') != 'complete':
            return super()._decision_complete()
        self.branch_intent = self._loaded_intent()
        self.stage = 'done'
        self.check = {'status': 'LOADED_A_REBIND_REQUIRED', 'operation': 'owned_load', 'marker': 1}

    def _restore_done(self, latest_stage):
        if self.checkpoint_mode != 'owned_load' or self.decision.get('phase') != 'complete':
            if self.branch_intent is not None:
                raise ValueError('non-load checkpoint cannot carry a branch intent')
            return super()._restore_done(latest_stage)
        if latest_stage != 'decision' or 'after' in self.requests or self.samples['after']:
            raise ValueError('loaded branch cannot publish an old-binding after-probe')
        if self.branch_intent != self._loaded_intent():
            raise ValueError('loaded branch intent differs from actual original Load evidence')
        self.check = {'status': 'LOADED_A_REBIND_REQUIRED', 'operation': 'owned_load', 'marker': 1}

    def _terminal(self, result, stage):
        super()._terminal(result, stage)
        if stage == 'decision' and self.checkpoint_mode == 'owned_load':
            from clock_and_saves import checkpoint_result
            actual = checkpoint_result(self.requests[stage], result['checkpoint_frames'], acquire=False)
            if actual.get('loaded_world') != result.get('loaded_world'):
                raise ValueError('loaded-world projection differs from original native frames')

    def _compare(self):
        from runtime_checkpoint import expected_world
        expected = expected_world(self.requests['decision'])
        fields = self.after['typed_fields']
        good = (fields['game_date'] == expected['game_date'] and fields['paused'] is True
                and fields['player_character']['id'] == expected['player']
                and fields['root_character']['id'] == expected['root']
                and self.decision.get('execution_status') == 'checkpoint_completed')
        return {'status': 'PASSED' if good else 'UNKNOWN', 'operation': self.checkpoint_mode,
                'marker': self.decision.get('marker')}

    def result(self):
        result = {**super().result(), 'workflow': 'runtime.owned_checkpoint',
                  'branch_intent': deepcopy(self.branch_intent),
                  'transition_phase': 'LOADED_A_REBIND_REQUIRED' if self.branch_intent is not None else None}
        if self.branch_intent is not None:
            result['execution_status'] = 'LOADED_A_REBIND_REQUIRED'
        return result
