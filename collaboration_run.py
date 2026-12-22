"""Depth-one, sequential read-only collaboration over the existing execution controller."""
from dataclasses import dataclass, field, replace
from datetime import date
from typing import TYPE_CHECKING
from math import isfinite
from time import monotonic
from uuid import uuid4

from agents.fahas_agent import inspect_admitted_task
from agents.muwaffaq_agent import get_muwaffaq_agent
from agents.tool_registry import ToolRegistry
from count_run import Authority, scope_key
from execution_control import ExecutionStopped, current_execution
from fahas_inspection import ContextReference, FahasInspection, MAX_PAGES, TOOL
from odoo_config_manager import current_odoo_scope
from seraj_session_manager import current_session_owner


if TYPE_CHECKING:
    from agents.mudaqqiq_agent import ReviewedReference


@dataclass(frozen=True)
class Need:
    key: str
    kind: str
    term: str = field(repr=False)
    dependencies: tuple[str, ...] = ()
    model: str = "hr.job"
    reference: "ReviewedReference | None" = field(default=None, repr=False)
    review_on: date | None = None


@dataclass(frozen=True)
class Limits:
    tasks: int = 3
    reads: int = 4
    model_requests: int = 2
    context_bytes: int = 2048


@dataclass(frozen=True)
class Role:
    name: str
    deliverable: str
    capability: str


ROLES = (
    Role("fahas", "identity", TOOL),
    Role("muwaffaq", "comparison", "verified_label_comparison"),
    Role("musleh", "diagnosis", "diagnose_verified_reference_failure"),
    Role("mudaqqiq", "reference_assessment", "assess_reviewed_reference"),
)


@dataclass(frozen=True)
class Recommendation:
    kind: str
    text: str


@dataclass(frozen=True)
class Evidence:
    reference: str
    run_id: str
    task_id: str
    invocation_id: str
    role: str
    scope: tuple = field(repr=False)
    deliverable: str
    sources: tuple
    value: object = field(repr=False)
    observed_at: float = field(default_factory=monotonic)
    entity_projection: tuple[str, str | None, str | None] | None = None
    version: int = 1


@dataclass(frozen=True)
class Child:
    task_id: str
    role: str
    deliverable: str
    dependencies: tuple
    disposition: str
    evidence: tuple = ()
    assistance_request: str | None = None
    limitation: str | None = None
    observation_refs: tuple = ()
    recommendation: Recommendation | None = None
    version: int = 1


@dataclass(frozen=True)
class BoundTask:
    run_id: str
    task_id: str
    root_parent_task_id: str
    assigned_role: str
    objective: Need = field(repr=False)
    authority: Authority = field(repr=False)
    context_ref: ContextReference = field(repr=False)
    dependencies: tuple
    deadline: float
    task_budget: tuple
    version: int = 1


@dataclass(frozen=True)
class RootOutcome:
    run_id: str
    state: str
    children: tuple
    required: tuple
    stop_reason: str | None
    usage: tuple
    limitations: tuple = ()
    version: int = 1

    @property
    def legacy_status(self):
        return {"partial": "inconclusive", "needs_clarification": "waiting_clarification",
                "denied": "failed", "unsupported": "failed", "timed_out": "failed"}.get(self.state, self.state)

    def event_fields(self):
        proven = {e.deliverable for child in self.children for e in child.evidence}
        return {"version": self.version, "run_id": self.run_id, "status": self.state,
                "verified_deliverables": len(proven), "missing_deliverables": len(self.required)-len(proven),
                "evidence_refs": [e.reference for c in self.children for e in c.evidence],
                "verified_observation_refs": [ref for c in self.children for ref in c.observation_refs],
                "stop_reason": self.stop_reason, "usage": dict(self.usage), "limitations": list(self.limitations)}


def validate_needs(needs):
    needs = tuple(needs)
    if not 1 <= len(needs) <= 3 or not all(isinstance(n, Need) for n in needs):
        raise ValueError("Unsupported collaborative plan")
    if not all(isinstance(n.key, str) and isinstance(n.dependencies, tuple)
               and all(isinstance(dep, str) for dep in n.dependencies) for n in needs):
        raise ValueError("Invalid deliverable reference")
    indexed = {n.key:n for n in needs}
    if len(indexed) != len(needs):
        raise ValueError("Duplicate deliverable")
    pending = list(needs)
    ready = set()
    while pending:
        available = [n for n in pending if set(n.dependencies) <= ready]
        if not available:
            raise ValueError("Missing dependency or cycle")
        ready.update(n.key for n in available)
        pending = [n for n in pending if n not in available]
    for n in needs:
        if (not isinstance(n.key,str) or not 1 <= len(n.key) <= 32 or not isinstance(n.term,str)
                or not 1 <= len(n.term.strip()) <= 120 or any(ord(c) < 32 for c in n.term)
                or n.kind not in {role.deliverable for role in ROLES}):
            raise ValueError("Invalid bounded deliverable")
        if n.kind == "identity" and n.dependencies:
            raise ValueError("A read identity has no dependency")
        if n.kind != "identity" and (not n.dependencies or len(set(n.dependencies)) != len(n.dependencies)
                                    or any(indexed[k].kind != "identity" for k in n.dependencies)):
            raise ValueError("Specialist requires verified identity dependencies")
        if n.kind in ("diagnosis", "reference_assessment") and indexed[n.dependencies[0]].term != n.term:
            raise ValueError("The first prerequisite must verify the same reference objective")
        if n.kind == "reference_assessment":
            from agents.mudaqqiq_agent import ReviewedReference

            if (len(n.dependencies) != 1 or not isinstance(n.reference, ReviewedReference)
                    or type(n.review_on) is not date):
                raise ValueError("Reference assessment requires one HR fact and a dated review input")
        elif n.reference is not None or n.review_on is not None:
            raise ValueError("Reference metadata is only used by reference assessment")
    return needs


class CollaborationRun:
    def __init__(self, control, session, events, needs, *, deadline, limits, model, disabled_roles):
        scope = current_odoo_scope()
        self.needs = validate_needs(needs)
        with control.condition:
            control.check()
            if (control.collaboration is not None or control.fahas_inspection is not None or control.count_run is not None
                    or current_execution() is not control or control.is_finished or scope is None
                    or type(scope.company_id) is not int or scope.company_id < 1
                    or not current_session_owner() or session.owner != current_session_owner()
                    or (session.target_identity, session.connection_id, session.company_id)
                    != (scope.target_identity,scope.connection_id,scope.company_id)):
                raise PermissionError("Collaboration needs an owned idle root")
            ceilings = (3, 4, 2, 2048)
            quantities = (limits.tasks, limits.reads, limits.model_requests, limits.context_bytes)
            if (not isinstance(deadline, (int,float)) or not isfinite(deadline)
                    or not all(type(v) is int and 0 <= v <= cap for v,cap in zip(quantities,ceilings))):
                raise ValueError("Invalid root limits")
            self.control, self.session, self.events = control, session, events
            self.run_id, self.scope, self.owner = control.operation_id, scope_key(scope), session.owner
            self.context_ref = ContextReference(uuid4().hex, self.run_id, (self.owner, session.chat_id, self.scope))
            control.set_run_deadline(min(deadline, monotonic()+90))
            self.deadline = control.run_deadline
            self.started_at = monotonic()
            self.authority = Authority(self.owner,session.chat_id,self.scope,self.deadline,
                operations=frozenset(role.capability for role in ROLES if role.name not in disabled_roles))
            self.limits, self.model = limits, model
            self.disabled_roles = frozenset(disabled_roles)
            self.children = {}
            self.active = None
            self.active_task = None
            self.reads = self.models = self.admissions = self.model_bytes = 0
            self.result = None
            control.collaboration = self

    def check(self):
        self.control.check()
        current = current_odoo_scope()
        if (self.result is not None or current_execution() is not self.control or current is None
                or scope_key(current) != self.scope or current_session_owner() != self.owner):
            raise PermissionError("Collaboration is outside the current authority")

    def event(self, kind, **metadata):
        self.events.emit_event(self.run_id, "seraj", "collaboration_"+kind, "in_progress",
                               update_status=False, metadata=metadata)

    def child_authority(self, capability):
        if capability not in self.authority.operations:
            raise PermissionError("Capability outside the root grant")
        return replace(self.authority, reference=uuid4().hex, parent_reference=self.authority.reference,
                       operations=frozenset({capability}))

    def eligible_roles(self, need):
        return [r for r in ROLES if r.deliverable == need.kind and r.name not in self.disabled_roles
                and (r.capability != TOOL or FahasInspection._can_read(ToolRegistry.get_instance()))]

    def model_disclosure(self, task_id):
        self.check()
        if task_id == self.run_id and self.active_task is None:
            context = self.context_ref
        elif self.active_task is not None and task_id == self.active_task.task_id:
            context = self.active_task.context_ref
        else:
            raise PermissionError("No admitted model context for task")
        return context.disclosure_class

    def reserve_model(self, task_id, byte_count):
        with self.control.condition:
            self.check()
            if (task_id != (self.active or self.run_id) or self.models >= self.limits.model_requests
                    or self.model_bytes + byte_count > self.limits.context_bytes):
                return False
            self.models += 1
            self.model_bytes += byte_count
            return True

    def reserve_read(self, task_id):
        with self.control.condition:
            self.check()
            if self.active != task_id or self.reads >= self.limits.reads:
                return False
            self.reads += 1
            return True

    def dependency_evidence(self, need):
        proofs = []
        for key in need.dependencies:
            child = self.children.get(key)
            if child is None or child.disposition != "completed" or len(child.evidence) != 1:
                return None
            proof = child.evidence[0]
            if ((proof.run_id,proof.task_id,proof.scope,proof.deliverable,proof.role)
                    != (self.run_id,child.task_id,self.scope,key,"fahas")
                    or not proof.sources or proof.sources != child.observation_refs
                    or proof.entity_projection is None or proof.entity_projection[0] != need.model
                    or not self.started_at <= proof.observed_at <= self.deadline):
                return None
            proofs.append(proof)
        return tuple(proofs)

    def child(self, need, role):
        with self.control.condition:
            self.check()
            if self.active is not None or need not in self.needs or need.key in self.children:
                raise PermissionError("Child admission must be sequential")
            sources = self.dependency_evidence(need)
            if sources is None or role not in self.eligible_roles(need):
                return "dependency_unavailable" if sources is None else "role_unavailable"
            if sources and len({e.entity_projection for e in sources}) != 1:
                return "dependency_unavailable"
            if need.kind == "comparison":
                if len({e.value for e in sources}) != 1:
                    return "conflicting_evidence"
                if sources[0].value is None:
                    return "dependency_unavailable"
            elif need.kind == "diagnosis" and sources[0].value is not None:
                return "no_verified_lookup_failure"
            elif need.kind == "reference_assessment" and sources[0].value is None:
                return "dependency_unavailable"
            pages = min(MAX_PAGES, self.limits.reads-self.reads) if role.name=="fahas" else 0
            if self.admissions >= self.limits.tasks or (role.name=="fahas" and not pages):
                return "budget_exhausted"
            self.admissions += 1
            dependency_ids = tuple(e.task_id for e in sources)
            if role.name == "fahas":
                inspection = FahasInspection(self.control, self.session, need.model, need.term, self.deadline,
                                             self.events.emit_event, parent=self, page_budget=pages)
                task_id = inspection.task.task_id
            else:
                inspection = None
                task_id = uuid4().hex
            self.active = task_id
            task = BoundTask(self.run_id,task_id,self.run_id,role.name,need,
                inspection.task.authority if inspection is not None else self.child_authority(role.capability),
                replace(self.context_ref, context_ref=uuid4().hex, purpose=need.kind),
                dependency_ids,self.deadline,(pages,self.limits.model_requests-self.models))
            self.active_task = task
        self.event("child_admitted",task_id=task_id,role=role.name,dependencies=list(dependency_ids),
                   reserved_reads=pages)
        try:
            if inspection is not None:
                result = self._inspect(task, inspection)
            else:
                result = self._reconcile(task, sources)
            with self.control.condition:
                self.check()
                self.children[need.key] = result
            self.event("child_finished",task_id=task_id,role=role.name,disposition=result.disposition,
                       root_finished=self.control.is_finished,read_usage=inspection.reads if inspection else 0,
                       evidence_refs=[e.reference for e in result.evidence])
            return result
        except ExecutionStopped as exc:
            with self.control.condition:
                self._accept_interrupted_child(exc)
            raise
        finally:
            with self.control.condition:
                if inspection is not None:
                    self.control.fahas_inspection = None
                self.active = None
                self.active_task = None

    def _accept_interrupted_child(self, stopped):
        task = self.active_task
        if task is None or self.result is not None or task.objective.key in self.children:
            return
        inspection = self.control.fahas_inspection
        refs = tuple(r.evidence_id for r in inspection.receipts) if inspection is not None else ()
        disposition = "timed_out" if stopped.reason == "timeout" else "cancelled"
        self.children[task.objective.key] = Child(task.task_id, task.assigned_role, task.objective.key,
            task.dependencies, disposition, limitation=stopped.reason, observation_refs=refs)

    def _inspect(self, task, inspection):
        def decide(*, messages):
            return self.model.choose(self,task.task_id,messages) if self.model else None

        result = inspection.finish(inspect_admitted_task(inspection,decide))
        evidence = ()
        refs = tuple(receipt.evidence_id for receipt in inspection.receipts)
        if result.disposition == "completed" and refs and refs == result.evidence_refs:
            admitted = inspection.task
            evidence = (Evidence(uuid4().hex, self.run_id, task.task_id, inspection.receipts[-1].invocation_id,
                                 task.assigned_role, self.scope, task.objective.key, refs, result.verified_match,
                                 entity_projection=(admitted.model, admitted.label_field, admitted.mapping_revision)),)
        return Child(task.task_id, task.assigned_role, task.objective.key, task.dependencies,
                     result.disposition if evidence or result.disposition != "completed" else "failed",
                     evidence, result.assistance_request, result.limitation, refs)

    def _reconcile(self, task, sources):
        self.check()
        objective = task.objective
        recommendation = None
        if task.assigned_role == "muwaffaq":
            record_id, label = sources[0].value
            answer = get_muwaffaq_agent().compare_verified_label(objective.term, record_id, label)
        elif task.assigned_role == "musleh":
            from musleh_service import MuslehService

            alternate = sources[1].value if len(sources) == 2 else None
            answer = MuslehService.diagnose_verified_reference_failure(objective.term,
                                                                       alternate[1] if alternate else None)
            recommendation = Recommendation("review_reference", "Confirm the intended reference before changing it.")
        elif task.assigned_role == "mudaqqiq":
            from agents.mudaqqiq_agent import MudaqqiqAgent

            proof = sources[0]
            answer = MudaqqiqAgent.assess_reviewed_reference(objective.reference, observed_scope=proof.scope,
                                                             observed_model=proof.entity_projection[0],
                                                             on=objective.review_on)
            recommendation = Recommendation("review_reference_applicability",
                                            "Review the source and applicable date before relying on it.")
        else:
            raise PermissionError("No admitted specialist capability")
        self.check()
        evidence = Evidence(uuid4().hex, self.run_id, task.task_id, uuid4().hex, task.assigned_role, self.scope,
                            objective.key, tuple(e.reference for e in sources), answer)
        return Child(task.task_id, task.assigned_role, objective.key, task.dependencies, "completed", (evidence,),
                     recommendation=recommendation)

    def finish(self, *, stopped=None, limitations=()):
        with self.control.condition:
            if self.result is not None:
                return self.result
            if stopped is None:
                try:
                    self.control.finish()
                except ExecutionStopped as exc:
                    stopped = exc
            if stopped is not None:
                self._accept_interrupted_child(stopped)
            results=tuple(self.children.values())
            proven={e.deliverable for c in results for e in c.evidence}
            required=tuple(n.key for n in self.needs)
            if self.control.write_dispatched:
                status="inconclusive"
            elif stopped is not None:
                status="timed_out" if stopped.reason=="timeout" else "cancelled"
            elif proven==set(required):
                status="completed"
            elif any(c.assistance_request for c in results):
                status="needs_clarification"
            elif proven:
                status="partial"
            elif any(c.disposition=="denied" for c in results):
                status="denied"
            elif "role_unavailable" in limitations or any(c.disposition=="unsupported" for c in results):
                status="unsupported"
            else:
                status="failed"
            self.result=RootOutcome(self.run_id,status,results,required,stopped.reason if stopped else None,
                (("tasks",self.admissions),("reads",self.reads),("model_requests",self.models),("context_bytes",self.model_bytes)),
                tuple(dict.fromkeys(limitations)))
            return self.result
