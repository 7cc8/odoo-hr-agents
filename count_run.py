"""I1 run contracts for trusted, deterministic Web counts.

Only this read lane is enrolled. Legacy model, approval and channel lifecycles
retain their current contracts until a later migration proves compatibility.
"""
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from time import monotonic
from types import MappingProxyType
from uuid import uuid4

from count_evidence import CountTask, count_task, invoke_count
from execution_control import ExecutionControl, ExecutionStopped, current_execution
from odoo_config_manager import OdooExecutionScope, current_odoo_scope
from seraj_session_manager import current_session_owner
from seraj_turn_policy import CountRequest


POLICY_REVISION = 1
COUNT_CAPABILITY = "count_records"


def scope_key(scope: OdooExecutionScope):
    return scope.connection_id, scope.target_identity, scope.company_id


@dataclass(frozen=True)
class Authority:
    principal: str = field(repr=False)
    session: str = field(repr=False)
    scope: tuple[str, str, int | None] = field(repr=False)
    expires_at: float
    operations: frozenset[str] = frozenset({COUNT_CAPABILITY})
    policy_revision: int = POLICY_REVISION
    reference: str = field(default_factory=lambda: uuid4().hex, repr=False)
    parent_reference: str | None = field(default=None, repr=False)


@dataclass
class _Invocation:
    task: CountTask
    deliverable: str
    dispatched: bool = False
    disposition: str = "pending"


@dataclass(frozen=True)
class EvidenceReceipt:
    evidence_id: str
    run_id: str
    task_id: str
    invocation_id: str
    deliverable: str
    scope: tuple[str, str, int | None] = field(repr=False)
    value: int = field(repr=False)
    observed_at: float
    version: int = 1
    role: str = "seraj"
    source: str = COUNT_CAPABILITY
    verification_rule: str = "scoped_rpc_count"
    verification_status: str = "verified"
    sensitivity: str = "scoped"


@dataclass(frozen=True)
class Outcome:
    run_id: str
    status: str
    verified_deliverables: int
    missing_deliverables: int
    version: int = 1
    evidence_refs: tuple[str, ...] = ()

    @property
    def legacy_status(self):
        return {"partial": "inconclusive", "denied": "failed", "timed_out": "failed"}.get(self.status, self.status)

    def event_fields(self):
        return {"version": self.version, "run_id": self.run_id, "status": self.status,
                "verified_deliverables": self.verified_deliverables, "missing_deliverables": self.missing_deliverables,
                "evidence_refs": list(self.evidence_refs)}


_invocation: ContextVar[_Invocation | None] = ContextVar("i1_count_invocation", default=None)


class CountRun:
    """Own admitted work and proof under the existing ExecutionControl lock."""

    version = 1
    route = "/api/seraj/chat"
    budget_policy = "scoped_counts_v1"

    def __init__(self, control: ExecutionControl, run_id: str, authority: Authority, objective: str):
        self.control = control
        self.run_id = run_id
        self.authority = authority
        self._objective = objective
        self._requirements = MappingProxyType({})
        self.receipts: dict[str, EvidenceReceipt] = {}
        self._attempts: dict[str, _Invocation] = {}
        self._outcome: Outcome | None = None
        self.programmatic_profile: tuple | None = None
        self.programmatic_legacy_listing = False

    def validate(self, grant: Authority):
        scope = current_odoo_scope()
        bound = self.authority
        if (current_execution() is not self.control or current_session_owner() != bound.principal
                or scope is None or scope_key(scope) != bound.scope
                or (grant.principal, grant.session, grant.scope) != (bound.principal, bound.session, bound.scope)
                or grant.policy_revision != POLICY_REVISION or not grant.operations <= bound.operations
                or not monotonic() < grant.expires_at <= bound.expires_at
                or (grant is not bound and grant.parent_reference != bound.reference)):
            raise PermissionError("Invalid or expired scoped execution authority")

    def _check(self):
        if monotonic() >= self.authority.expires_at:
            self.control.stop("timeout")
        self.control.check()
        if self._outcome is not None:
            raise PermissionError("Run already finalized")
        self.validate(self.authority)

    @property
    def required(self):
        return self._requirements.keys()

    def begin(self, plan: CountRequest, objective: str):
        from fahas_service import FahasAgent

        with self.control.condition:
            self._check()
            if self.required or not plan.metrics or objective.strip() != self._objective.strip():
                raise PermissionError("Count requirements are missing or do not match the admitted objective")
            company = self.authority.scope[2]
            requirements = {}
            for metric in plan.metrics:
                domain, context = FahasAgent.count_query(metric.model, metric.domain, company)
                requirements[metric.key] = count_task(
                    self.run_id, "", self.authority.session, metric.model, company, domain, context,
                )
            if plan.unresolved:
                requirements["unresolved_deliverable"] = None
            self.control.set_run_deadline(self.authority.expires_at)
            self._requirements = MappingProxyType(requirements)
            self.control.check()

    def count(self, deliverable: str, task: CountTask, invoke):
        with self.control.condition:
            self._check()
            requirement = self._requirements.get(deliverable)
            if (requirement is None or replace(requirement, task_id=task.task_id) != task
                    or deliverable in self.receipts or task.task_id in self._attempts
                    or sum(attempt.deliverable == deliverable for attempt in self._attempts.values()) >= 2):
                raise PermissionError("Count invocation does not match the admitted run or budget")
            invocation = self._attempts[task.task_id] = _Invocation(task, deliverable)
        token = _invocation.set(invocation)
        try:
            from agents.tool_registry import tool_failure, tool_result_status

            try:
                raw, verified = invoke_count(task, invoke)
            except ExecutionStopped:
                raise
            except Exception as exc:
                with self.control.condition:
                    if self._outcome is None:
                        invocation.disposition = tool_failure(exc)[0]
                raise
            with self.control.condition:
                self._check()
                status = tool_result_status(COUNT_CAPABILITY, raw)
                if status == "success" and (not invocation.dispatched or verified is None):
                    status = "execution_failure"
                invocation.disposition = status
                if status != "success":
                    return raw, None
                if verified is not None:
                    self.receipts[deliverable] = EvidenceReceipt(
                        uuid4().hex, self.run_id, task.task_id, task.task_id,
                        deliverable, self.authority.scope, verified, monotonic(),
                    )
                return raw, verified
        finally:
            _invocation.reset(token)

    def authorize_tool(self, name, agent, effect_is_read, requires_approval, args):
        with self.control.condition:
            self._check()
            invocation = _invocation.get()
            if (name != COUNT_CAPABILITY or name not in self.authority.operations or agent != "seraj" or not effect_is_read
                    or requires_approval or invocation is None or invocation.dispatched
                    or args.get("model") != invocation.task.model
                    or args.keys() - {"model", "domain", "company_id", "connection_id", "include_archived"}):
                raise PermissionError("Tool is outside the admitted count invocation")
            from fahas_service import FahasAgent

            task = invocation.task
            domain, context = FahasAgent.count_query(
                task.model, args.get("domain"), task.company_id, args.get("include_archived", False),
            )
            expected = count_task(self.run_id, task.task_id, task.chat_id, task.model, task.company_id, domain, context)
            if expected != task:
                raise PermissionError("Tool input does not match the admitted count query")
            invocation.dispatched = True

    def finish(self, *, stopped: ExecutionStopped | None = None, failed=False):
        with self.control.condition:
            if self._outcome is not None:
                return self._outcome
            if stopped is None:
                if monotonic() >= self.authority.expires_at:
                    self.control.stop("timeout")
                try:
                    self.control.finish()
                except ExecutionStopped as exc:
                    stopped = exc
            verified = len(self.receipts)
            missing = len(self.required) - verified
            if self.control.write_dispatched or (stopped is not None and stopped.write_dispatched):
                status = "inconclusive"
            elif stopped is not None:
                status = "timed_out" if stopped.reason == "timeout" else "cancelled"
            elif failed:
                status = "failed"
            elif self.required and not missing:
                status = "completed"
            elif verified:
                status = "partial"
            elif self.required and all(
                {attempt.deliverable: attempt.disposition for attempt in self._attempts.values()}.get(key)
                == "permission_denied" for key in self.required
            ):
                status = "denied"
            else:
                status = "failed"
            self._outcome = Outcome(self.run_id, status, verified, missing,
                                    evidence_refs=tuple(r.evidence_id for r in self.receipts.values()))
            return self._outcome


def admit_web_run(control: ExecutionControl, run_id: str, session: str, objective: str):
    """Attach a candidate envelope after existing Web authentication and scope resolution."""
    scope = current_odoo_scope()
    principal = current_session_owner()
    if (current_execution() is not control or control.count_run is not None
            or not principal or not run_id or run_id != control.operation_id or not session or scope is None
            or type(scope.company_id) is not int or scope.company_id < 1):
        raise PermissionError("Missing trusted Web count admission context")
    control.check()
    from llm_config_manager import load_llm_config
    from programmatic_job_read import READ, job_listing, profile, standalone_program_objective

    admitted_profile = profile(load_llm_config()) if standalone_program_objective(objective) else None
    operations = frozenset({COUNT_CAPABILITY, READ}) if admitted_profile else frozenset({COUNT_CAPABILITY})
    authority = Authority(principal, session, scope_key(scope), monotonic() + 90, operations=operations)
    control.count_run = run = CountRun(control, run_id, authority, objective)
    run.programmatic_profile = admitted_profile
    run.programmatic_legacy_listing = bool(admitted_profile and job_listing(objective))
    return run


def active_count_run():
    control = current_execution()
    run = control.count_run if control is not None else None
    return run if run is not None and run.required else None

