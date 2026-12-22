"""One scoped Fahas inspection inside the existing execution control."""
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
from math import isfinite
from time import monotonic
from uuid import uuid4

from agent_runtime import run_with_tool_budget
from agents.tool_registry import ToolRegistry, tool_failure, tool_result_status
from count_run import Authority, scope_key
from execution_control import ExecutionStopped, current_execution
from odoo_config_manager import current_odoo_scope
from odoo_verified_mapping import mapping_for_model
from seraj_session_manager import current_session_owner


TOOL = "read_bounded_records"
DELIVERABLE = "record_identity"
PAGE_LIMIT = 10
MAX_PAGES = 2


@dataclass(frozen=True)
class ContextReference:
    context_ref: str
    provenance_ref: str
    owner_target_partition: tuple = field(repr=False)
    source_kind: str = "authorized_session"
    purpose: str = DELIVERABLE
    freshness_status: str = "current_turn"
    disclosure_class: str = "projected"
    budget_class: str = "bounded_inspection"


@dataclass(frozen=True)
class Task:
    run_id: str
    task_id: str
    root_parent_task_id: str
    objective: str = field(repr=False)
    authority: Authority = field(repr=False)
    context: ContextReference = field(repr=False)
    model: str
    label_field: str | None
    mapping_revision: str | None
    deadline: float
    assigned_role: str = "fahas"
    typed_deliverables: tuple = (DELIVERABLE,)
    evidence_requirements: tuple = ("scoped_exhaustive_label_lookup",)
    page_budget: int = MAX_PAGES
    dependency_ids: tuple = ()
    version: int = 1

    @property
    def cancellation_lineage(self):
        return (self.run_id, self.task_id)

    @property
    def budget_reservation_ref(self):
        return self.task_id


@dataclass(frozen=True)
class Receipt:
    evidence_id: str
    run_id: str
    task_id: str
    invocation_id: str
    effective_scope: tuple = field(repr=False)
    model: str
    query: str
    snapshot: str = field(repr=False)
    observed_at: float
    session: str
    mapping_revision: str | None
    role: str = "fahas"
    deliverable_id: str = DELIVERABLE
    operation: str = "search_read"
    source_ref: str = TOOL
    verification_rule: str = "verified_scoped_page"
    status: str = "verified"
    sensitivity: str = "projected"
    version: int = 1


@dataclass(frozen=True)
class Result:
    run_id: str
    task_id: str
    disposition: str
    completed_deliverables: tuple
    missing_deliverables: tuple
    evidence_refs: tuple
    verified_match: tuple | None = field(default=None, repr=False)
    assistance_request: str | None = None
    limitation: str | None = None
    assigned_role: str = "fahas"
    version: int = 1

    @property
    def legacy_status(self):
        return {"partial": "inconclusive", "needs_clarification": "waiting_clarification",
                "denied": "failed", "unsupported": "failed", "timed_out": "failed"}.get(self.disposition, self.disposition)

    def event_fields(self):
        return {"version": self.version, "run_id": self.run_id, "task_id": self.task_id,
                "role": self.assigned_role, "status": self.disposition,
                "verified_deliverables": len(self.completed_deliverables),
                "missing_deliverables": len(self.missing_deliverables), "evidence_refs": list(self.evidence_refs)}


@dataclass
class ReadAttempt:
    args: dict
    invocation_id: str
    dispatched: bool = False
    receipt: Receipt | None = None


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def check_inspection_dispatch(name, agent, is_read_only, requires_approval, args):
    control = current_execution()
    inspection = control.fahas_inspection if control is not None else None
    if inspection is None:
        return
    attempt = inspection.active_read.get()
    with control.condition:
        inspection.check_scope()
        if (attempt is None or attempt.dispatched or name not in inspection.task.authority.operations
                or agent != inspection.task.assigned_role or not is_read_only or requires_approval
                or encoded(attempt.args) != encoded(args)):
            raise PermissionError("Read does not match the admitted Fahas task")
        attempt.dispatched = True


def record_inspection_page(model, query, result):
    """Receive validated projection directly from the existing bounded read gateway."""
    control = current_execution()
    inspection = control.fahas_inspection if control is not None else None
    if inspection is None:
        return
    attempt = inspection.active_read.get()
    with control.condition:
        inspection.check_scope()
        task = inspection.task
        expected = {"domain": [["company_id", "=", task.authority.scope[2]], ["id", ">", attempt.args["after_id"]]],
                    "options": {"context": {"allowed_company_ids": [task.authority.scope[2]]},
                                "fields": sorted(["company_id", "id", task.label_field]),
                                "limit": PAGE_LIMIT + 1, "order": "id asc"}} if attempt else None
        if not attempt or not attempt.dispatched or attempt.receipt is not None or model != task.model or query != expected:
            raise ValueError("Bounded read provenance does not match its invocation")
        attempt.receipt = Receipt(uuid4().hex, task.run_id, task.task_id, attempt.invocation_id,
                                  task.authority.scope, model, encoded(query), encoded(result), monotonic(),
                                  task.authority.session, task.mapping_revision)


class FahasInspection:
    """Runtime-owned child admission, bounded dispatch and evidence reconciliation."""

    def __init__(self, control, session, model, label, deadline, publish, *, parent=None, page_budget=MAX_PAGES):
        scope = current_odoo_scope()
        owner = current_session_owner()
        with control.condition:
            control.check()
            if (current_execution() is not control or not control.operation_id or control.fahas_inspection is not None
                    or control.collaboration is not parent or control.count_run is not None
                    or control.is_finished or not owner or scope is None
                    or type(scope.company_id) is not int or scope.company_id < 1
                    or (session.owner, session.target_identity, session.connection_id, session.company_id)
                    != (owner, scope.target_identity, scope.connection_id, scope.company_id)):
                raise PermissionError("Fahas inspection requires an owned scoped root execution")
            if (not isinstance(label, str) or not 1 <= len(label.strip()) <= 120
                    or any(ord(char) < 32 for char in label) or not isinstance(model, str) or not 1 <= len(model) <= 64):
                raise ValueError("Invalid bounded inspection objective")
            if type(deadline) not in (float, int) or not isfinite(deadline):
                raise ValueError("A finite parent deadline is required")
            control.set_run_deadline(min(deadline, monotonic() + 90))
            deadline = control.run_deadline
            run_id, task_id = control.operation_id, uuid4().hex
            partition = (owner, session.chat_id, scope_key(scope))
            grant = (parent.child_authority(TOOL) if parent is not None else
                     Authority(owner, session.chat_id, scope_key(scope), deadline, operations=frozenset({TOOL})))
            mapping = mapping_for_model(scope, model) if model != "hr.job" else None
            projection = "name" if model == "hr.job" else mapping.label_field if mapping else None
            self.task = Task(run_id, task_id, run_id, label.strip(), grant,
                             ContextReference(uuid4().hex, run_id, partition), model, projection,
                             mapping.revision if mapping else None, deadline, page_budget=page_budget)
            self.parent = parent
            self.control = control
            self.publish = publish
            self.active_read = ContextVar("fahas_inspection_read", default=None)
            self.receipts = []
            self.reads = 0
            self.cursor = 0
            self.result = None
            control.fahas_inspection = self

    def check_scope(self):
        self.control.check()
        scope = current_odoo_scope()
        grant = self.task.authority
        if (current_execution() is not self.control or scope is None or current_session_owner() != grant.principal
                or (grant.principal, grant.session, scope_key(scope)) != self.task.context.owner_target_partition
                or self.result is not None):
            raise PermissionError("Fahas task is outside its admitted scope")

    def event(self, kind, **metadata):
        self.publish(self.task.run_id, agent="fahas", event_type=f"fahas_{kind}", status="in_progress",
                     update_status=False, task_id=self.task.task_id, metadata=metadata)

    @staticmethod
    def _can_read(registry):
        tool = registry.get_tool(TOOL)
        return bool(tool and tool.is_read_only and not tool.requires_approval and tool.can_be_used_by("fahas"))

    def eligible_actions(self, observation):
        """Eligibility for a unique identity, evaluated against trusted current evidence."""
        self.check_scope()
        if not self.receipts:
            return ()
        matches, more, intact = observation
        if not intact or len(matches) > 1:
            return ("clarify",)
        if not more:
            return ("complete",)
        if self.reads >= self.task.page_budget:
            return ("clarify",)
        if not self._can_read(ToolRegistry.get_instance()):
            return ()
        # With one provisional match, either check the remaining rows for duplicates
        # or ask for a record reference instead of scanning further.
        return ("follow_up", "clarify") if matches else ("follow_up",)

    def read(self):
        with self.control.condition:
            self.check_scope()
            if self.reads >= self.task.page_budget:
                return "budget_exhausted", None
            registry = ToolRegistry.get_instance()
            if not self._can_read(registry):
                return "capability_unavailable", None
            args = {"model": self.task.model, "fields": ["id", self.task.label_field],
                    "limit": PAGE_LIMIT, "after_id": self.cursor}
            if self.task.mapping_revision is not None:
                args["mapping_revision"] = self.task.mapping_revision
            if self.parent is not None and not self.parent.reserve_read(self.task.task_id):
                return "budget_exhausted", None
            attempt = ReadAttempt(args, uuid4().hex)
            self.reads += 1
        self.event("read_admitted", invocation_id=attempt.invocation_id)

        def dispatch():
            token = self.active_read.set(attempt)
            try:
                return registry.execute_tool(TOOL, "fahas", args, read_only=True)
            finally:
                self.active_read.reset(token)

        try:
            value = run_with_tool_budget(dispatch)
        except ExecutionStopped:
            raise
        except Exception as exc:
            return tool_failure(exc)[0], None
        with self.control.condition:
            self.check_scope()
            status = tool_result_status(TOOL, value)
            if status not in ("success", "empty_result"):
                return status, None
            receipt = attempt.receipt
            task = self.task
            if (not receipt or encoded(value) != receipt.snapshot
                    or (receipt.run_id, receipt.task_id, receipt.session, receipt.invocation_id,
                        receipt.effective_scope, receipt.model, receipt.mapping_revision, receipt.role,
                        receipt.deliverable_id, receipt.operation, receipt.source_ref, receipt.status)
                    != (task.run_id, task.task_id, task.authority.session, attempt.invocation_id,
                        task.authority.scope, task.model, task.mapping_revision, task.assigned_role,
                        DELIVERABLE, "search_read", TOOL, "verified")):
                return "invalid_evidence", None
            self.receipts.append(receipt)
            self.cursor = value["next_after_id"]
        self.event("observation_received", invocation_id=receipt.invocation_id, records=len(value["records"]))
        self.event("evidence_accepted", invocation_id=receipt.invocation_id, evidence_id=receipt.evidence_id)
        return status, value

    def observation(self):
        self.check_scope()
        pages = [json.loads(receipt.snapshot) for receipt in self.receipts]
        matches = [(row["id"], row[self.task.label_field]) for page in pages for row in page["records"]
                   if isinstance(row[self.task.label_field], str)
                   and row[self.task.label_field].casefold() == self.task.objective.casefold()]
        intact = all(not page["truncated_fields"] and all(isinstance(row[self.task.label_field], str)
                      and row[self.task.label_field].strip() for row in page["records"]) for page in pages)
        return matches, bool(self.cursor), intact

    def finish(self, proposal, *, stopped=None):
        with self.control.condition:
            if self.result is not None:
                return self.result
            matched = None
            assistance = None
            status = "failed"
            if stopped is None:
                try:
                    if self.receipts:
                        observation = self.observation()
                        matches, _, _ = observation
                        eligible = self.eligible_actions(observation)
                        if proposal == "complete" and proposal in eligible:
                            status = "completed"
                            matched = matches[0] if matches else None
                        elif proposal == "clarify" and proposal in eligible:
                            status = "needs_clarification"
                            assistance = "record_reference"
                        else:
                            status = "partial"
                    elif proposal in ("permission_denied", "authentication_failed"):
                        status = "denied"
                    elif proposal in ("capability_unavailable", "schema_drift", "schema_incompatible",
                                      "introspection_restricted", "access_probe_unsupported",
                                      "missing_model", "missing_module", "unsupported"):
                        status = "unsupported"
                    if self.parent is None:
                        self.control.finish()
                    else:
                        self.control.check()
                except ExecutionStopped as exc:
                    stopped = exc
            if stopped is not None:
                status = "timed_out" if stopped.reason == "timeout" else "cancelled"
                matched = assistance = None
            if self.control.write_dispatched:
                status = "inconclusive"
                matched = assistance = None
            done = status == "completed"
            self.result = Result(self.task.run_id, self.task.task_id, status,
                                 (DELIVERABLE,) if done else (), () if done else (DELIVERABLE,),
                                 tuple(receipt.evidence_id for receipt in self.receipts), matched, assistance,
                                 None if done else stopped.reason if stopped else proposal)
            return self.result
