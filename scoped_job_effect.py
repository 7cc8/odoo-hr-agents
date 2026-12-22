"""Internal, offline-only I4 lane for one approved hr.job name update."""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import hmac
import json
from secrets import token_hex
import sqlite3
from uuid import uuid4

from agent_runtime import run_with_tool_budget

from agent_events_service import get_events_service
from approval_plan_schema import ApprovalPlan, ApprovalPlanError, CapabilityApprovalError, _approval_capability
from count_run import Authority, POLICY_REVISION, scope_key
from environment_policy import ALLOWED_TEST_DBS
from execution_control import ExecutionStopped, current_execution
from katib_service import KatibService
from odoo_capability_service import _RPC_FAILURES, classify_read_failure
from odoo_config_manager import current_odoo_scope
from odoo_readonly_repository import OdooReadonlyRepository
from odoo_write_gateway import InvalidOdooWriteAcknowledgement
from seraj_session_manager import SerajSessionManager, current_session_owner


MODEL = "hr.job"
CAPABILITY = "scoped_job_rename"
PROJECTION = ("id", "company_id", "name")
RECOVERY_WINDOW = timedelta(days=1)


def _encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value):
    return sha256(_encoded(value).encode()).hexdigest()


def _now():
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class EffectOutcome:
    run_id: str
    plan_ref: str
    status: str
    phase: str
    attempt: dict | None
    reason: str
    receipt: dict | None = None

    @property
    def legacy_status(self):
        return "failed" if self.status in ("failed", "timed_out") else self.status

    def event_fields(self):
        return {"version": 1, "run_id": self.run_id, "plan_ref": self.plan_ref, "status": self.status,
                "dispatch_status": self.phase, "reason": self.reason,
                "claim_ref": self.attempt and self.attempt["claim_ref"],
                "task_id": self.attempt and self.attempt["task_id"],
                "invocation_id": self.attempt and self.attempt["invocation_id"],
                "attempt_ref": self.attempt and self.attempt["attempt_ref"],
                "evidence_refs": [self.receipt["evidence_id"]] if self.receipt else [],
                "verified_deliverables": int(self.receipt is not None),
                "missing_deliverables": int(self.receipt is None)}


@dataclass(frozen=True)
class ReconciliationOutcome:
    run_id: str
    result: dict

    @property
    def legacy_status(self):
        return "completed" if self.result["disposition"] in ("verified","not_dispatched") else "inconclusive"

    def event_fields(self):
        receipt = self.result["receipt"]
        return {"version":1,"run_id":self.run_id,"status":self.legacy_status,
                "plan_ref":self.result["plan_ref"],"prior_run":self.result["prior_run"],
                "sequence":self.result["sequence"],"disposition":self.result["disposition"],
                "evidence_refs":[receipt["evidence_id"]] if receipt else []}


class ScopedJobEffect:
    """The legacy JSON plan store has no atomic effect-state transaction for recovery."""

    def __init__(self, path):
        self.path = path
        with self._transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS identity (id INTEGER PRIMARY KEY, secret TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO identity VALUES (1, ?)", (token_hex(32),))
            self._secret = db.execute("SELECT secret FROM identity WHERE id=1").fetchone()[0]
            db.execute("""CREATE TABLE IF NOT EXISTS effects (
                plan_ref TEXT PRIMARY KEY, preview TEXT NOT NULL, binding TEXT NOT NULL, plan TEXT NOT NULL,
                phase TEXT NOT NULL, attempt TEXT, updated_at TEXT NOT NULL, terminal TEXT
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS reconciliations (
                sequence INTEGER PRIMARY KEY, plan_ref TEXT NOT NULL,
                recovery_run TEXT NOT NULL, state TEXT NOT NULL, UNIQUE(plan_ref,recovery_run)
            )""")

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous=FULL")
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db

    @staticmethod
    def _read(db, ref):
        row = db.execute("SELECT * FROM effects WHERE plan_ref=?", (ref,)).fetchone()
        if row is None:
            raise ApprovalPlanError("Preview unavailable.")
        return row

    def _load(self, ref):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            return self._read(db, ref)

    def _context(self, session_id, ref=None):
        control, target, owner = current_execution(), current_odoo_scope(), current_session_owner()
        if (control is None or control.run_deadline is None or target is None or not owner
                or target.config.get("url") != "https://synthetic.invalid"
                or target.config.get("db") not in ALLOWED_TEST_DBS
                or type(target.company_id) is not int or target.company_id < 1):
            raise ApprovalPlanError("The offline effect requires an owned synthetic operation.")
        control.check()
        if control.is_finished or any((control.count_run, control.fahas_inspection, control.collaboration)):
            raise ApprovalPlanError("The root is unavailable for this effect.")
        session = SerajSessionManager.get_instance().find_session(session_id)
        op = get_events_service().get_operation(control.operation_id) or {}
        if (session is None or op.get("execution_stop") or op.get("runtime_outcome")
                or (op.get("session_owner"),op.get("chat_id"),op.get("session_target"),
                    op.get("connection_id"),op.get("company_id"))
                != (owner,session_id,target.target_identity,target.connection_id,target.company_id)):
            raise ApprovalPlanError("The operation is unavailable to this scope.")
        if any(event["event_type"] == "scoped_effect_preview" and event["metadata"].get("plan_ref") != ref
               for event in op["events"]):
            raise ApprovalPlanError("This operation already owns a different preview.")
        generation = self._credential_generation(target)
        binding = {"owner": owner, "session": session_id, "scope": list(scope_key(target)),
                   "credential_generation": generation}
        return control, target, binding

    @contextmanager
    def _root_transaction(self, control, ref=None):
        # Caller holds the controller lock. BEGIN IMMEDIATE serializes the durable check and change.
        control.check()
        if control.is_finished or control.scoped_effect_ref not in (None, ref):
            raise ApprovalPlanError("The root is unavailable for this effect.")
        with self._transaction() as db:
            owners = db.execute(
                "SELECT plan_ref FROM effects WHERE json_extract(preview, '$.body.run_id') = ? LIMIT 2",
                (control.operation_id,),
            ).fetchall()
            if [row["plan_ref"] for row in owners] != ([] if ref is None else [ref]):
                raise ApprovalPlanError("The root requires one exact effect owner.")
            yield db

    def _bind(self, control, ref):
        if control.scoped_effect_ref is None:
            control.scoped_effect_ref = ref
            control.scoped_effect_finish = lambda stopped: self._finish(control, ref, "cancelled", stopped.reason)

    def _credential_generation(self,target):
        key = target.require_credentials()["api_key"]
        return hmac.new(self._secret.encode(),key.encode(),"sha256").hexdigest()

    @staticmethod
    def _validate(row, binding, control, digest=None, *, recovery=False):
        payload = json.loads(row["plan"])
        plan = ApprovalPlan.from_dict(payload)
        preview = json.loads(row["preview"])
        if (plan.plan_id != row["plan_ref"] or preview["plan_ref"] != plan.plan_id
                or json.loads(row["binding"]) != binding
                or (not recovery and plan.source_operation_id != control.operation_id)):
            raise ApprovalPlanError("Preview unavailable to this scope.")
        action = plan.execution_action()
        if (_digest(preview["body"]) != preview["preview_digest"]
                or preview["action_digest"] != _digest(action)
                or preview["body"]["action"] != action
                or preview["body"]["run_id"] != plan.source_operation_id
                or preview["body"]["expires_at"] != plan.expires_at
                or preview["body"]["owner"] != plan.owner
                or preview["body"]["schema"] != plan.operation_details["_verified_schema"]
                or digest is not None and digest != preview["preview_digest"]):
            raise ApprovalPlanError("The approved preview changed.")
        return plan, preview, action

    @staticmethod
    def _observe(target, record, pin):
        repo = OdooReadonlyRepository(**target.require_credentials())
        domain = [["id", "=", record], ["company_id", "=", target.company_id]]
        try:
            rows = run_with_tool_budget(lambda: repo._execute_kw(MODEL, "search_read", [domain], {
                "fields": list(PROJECTION), "limit": 1,
                "context": {"allowed_company_ids": [target.company_id], "active_test": False},
            }))
        except _RPC_FAILURES as exc:
            raise CapabilityApprovalError(classify_read_failure(exc, MODEL)) from None
        if repo.uid != pin["uid"] or not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise ApprovalPlanError("Scoped observation could not be verified.")
        result = rows[0]
        company = result.get("company_id")
        value = result.get("name")
        if (type(result.get("id")) is not int or result["id"] != record or not isinstance(company, (list, tuple))
                or len(company) != 2 or type(company[0]) is not int or company[0] != target.company_id
                or not isinstance(value, str) or not 1 <= len(value) <= 120):
            raise CapabilityApprovalError("mismatched_receipt")
        return value

    def preview(self, session_id, record_id, name):
        control, target, binding = self._context(session_id)
        if (type(record_id) is not int or record_id < 1 or not isinstance(name,str)
                or not 1 <= len(name) <= 120 or not name.strip() or not name.isprintable()):
            raise ApprovalPlanError("A single record and a bounded job name are required.")
        plan = ApprovalPlan.create("update", MODEL, [record_id], {"values": {"name": name}},
                                   session_id, source_operation_id=control.operation_id)
        action = plan.execution_action()
        pin = plan.operation_details["_verified_schema"]
        previous = self._observe(target, record_id, pin)
        if previous == name:
            raise ApprovalPlanError("The proposed name already exists on this record.")
        body = {"action": action, "schema": pin, "owner": binding["owner"], "run_id": control.operation_id,
                "target": binding["scope"], "expires_at": plan.expires_at,
                "previous_name": previous, "readback": list(PROJECTION)}
        preview = {"body": body, "plan_ref": plan.plan_id, "action_digest": _digest(action),
                   "preview_digest": _digest(body)}
        with control.condition:
            with self._root_transaction(control) as db:
                db.execute("INSERT INTO effects VALUES (?, ?, ?, ?, 'not_dispatched', NULL, ?, NULL)",
                           (plan.plan_id,_encoded(preview),_encoded(binding),_encoded(plan.to_dict()),_now().isoformat()))
            self._bind(control, plan.plan_id)
        get_events_service().emit_event(control.operation_id,"seraj","scoped_effect_preview","waiting_approval",
                                  metadata={"plan_ref":plan.plan_id,"preview_digest":preview["preview_digest"]})
        return preview

    def decide(self, ref, session_id, preview_digest, *, accept):
        control, _, binding = self._context(session_id, ref)
        if type(accept) is not bool or not isinstance(preview_digest,str):
            raise ApprovalPlanError("Explicit approval or rejection is required.")
        with control.condition:
            with self._root_transaction(control, ref) as db:
                row = self._read(db, ref)
                plan, _, _ = self._validate(row, binding, control, preview_digest)
                if row["terminal"] or plan.is_expired():
                    raise ApprovalPlanError("The preview is closed or expired.")
                if accept:
                    # The trusted authenticated session owner is the designated approver.
                    plan.approve(session_id)
                else:
                    plan.reject()
                db.execute("UPDATE effects SET plan=?,updated_at=? WHERE plan_ref=?",
                           (_encoded(plan.to_dict()),_now().isoformat(),ref))
            self._bind(control, ref)
        events=get_events_service()
        events.emit_event(control.operation_id,"seraj","scoped_effect_decision","waiting_approval",
            update_status=False,metadata={"plan_ref":ref,"decision":plan.status})
        if not accept:
            events.record_runtime_outcome(self._finish(control, ref, "failed","approval_rejected"))
        return plan.status

    def _claim(self, ref, control, binding, digest):
        with control.condition:
            with self._root_transaction(control, ref) as db:
                row = self._read(db, ref)
                plan, preview, action = self._validate(row,binding,control,digest)
                if row["terminal"] or row["attempt"] or plan.approved_by != binding["session"]:
                    raise ApprovalPlanError("The preview has no available approved claim.")
                plan.require_actor(plan.approved_by)
                plan.consume()
                grant = Authority(binding["owner"],binding["session"],tuple(binding["scope"]),control.run_deadline,
                                  operations=frozenset({CAPABILITY}))
                attempt = {"claim_ref": uuid4().hex, "attempt_ref": uuid4().hex, "task_id": uuid4().hex,
                           "invocation_id": uuid4().hex, "action_digest": preview["action_digest"],
                           "owner": binding["owner"], "run_id": control.operation_id, "target": binding["scope"],
                           "plan_ref": ref, "authority_ref": grant.reference, "policy_revision": grant.policy_revision,
                           "effect_class": CAPABILITY, "claimed_at": _now().isoformat()}
                db.execute("UPDATE effects SET plan=?,phase='claimed',attempt=?,updated_at=? WHERE plan_ref=?",
                    (_encoded(plan.to_dict()),_encoded(attempt),_now().isoformat(),ref))
        return attempt

    def _advance(self, ref, attempt, before, after):
        with self._transaction() as db:
            changed = db.execute("""UPDATE effects SET phase=?,updated_at=?
                WHERE plan_ref=? AND phase=? AND attempt=? AND terminal IS NULL""",
                (after,_now().isoformat(),ref,before,_encoded(attempt))).rowcount
            if changed!=1:
                raise ApprovalPlanError("The admitted attempt is unavailable.")

    def execute(self, ref, session_id, preview_digest):
        control,target,binding = self._context(session_id, ref)
        if not isinstance(preview_digest,str):
            raise ApprovalPlanError("The approved preview digest is required.")
        with control.condition:
            with self._root_transaction(control, ref) as db:
                row = self._read(db, ref)
                plan,preview,action = self._validate(row,binding,control,preview_digest)
                if row["terminal"] or row["attempt"] or plan.status!="approved" or plan.is_expired():
                    raise ApprovalPlanError("The preview has no available approved claim.")
            self._bind(control, ref)
        pin = preview["body"]["schema"]
        record = action["record_id"]
        previous = preview["body"]["previous_name"]
        desired = action["values"]["name"]
        if _approval_capability(target,action)[0]!=pin or self._observe(target,record,pin)!=previous:
            raise ApprovalPlanError("The preview is stale. A new approval is required.")
        attempt = self._claim(ref,control,binding,preview_digest)
        try:
            def revalidate():
                # Repeat permissions, schema and before-state after gateway authentication.
                if _approval_capability(target,action)[0]!=pin or self._observe(target,record,pin)!=previous:
                    raise ApprovalPlanError("Dispatch scope or schema changed.")

            def mark_possible(model, method, args, options):
                self._validate(self._load(ref),binding,control,preview_digest)
                actual = (model, method, args, options)
                expected = (MODEL,"write",[[record],action["values"]],
                            {"context":{"allowed_company_ids":[target.company_id]}})
                current = current_odoo_scope()
                if (plan.is_expired() or attempt["action_digest"]!=_digest(action)
                        or _encoded(actual)!=_encoded(expected) or current_execution() is not control
                        or current_session_owner()!=binding["owner"] or current is not target
                        or self._credential_generation(target)!=binding["credential_generation"]):
                    raise ApprovalPlanError("The admitted dispatch changed or expired.")
                self._advance(ref,attempt,"claimed","possible_dispatch")

            with control.condition:
                control.check()
                control.scoped_effect_writer = mark_possible
            try:
                acknowledged = run_with_tool_budget(
                    lambda: KatibService().execute_scoped_job_rename(action,pin,revalidate,mark_possible))
            finally:
                with control.condition:
                    control.scoped_effect_writer = None
            if acknowledged is not True:
                outcome=self._finish(control, ref, "failed","missing_positive_acknowledgment")
            else:
                self._advance(ref,attempt,"possible_dispatch","acknowledged")
                value = self._observe(target,record,pin)
                if value!=desired:
                    outcome=self._finish(control, ref, "failed","readback_mismatch")
                else:
                    receipt = self._receipt(attempt,control.operation_id,value)
                    outcome=self._finish(control, ref, "completed","acknowledged_and_verified",receipt)
        except ExecutionStopped as stopped:
            outcome=self._finish(control, ref, "cancelled",stopped.reason)
        except CapabilityApprovalError as exc:
            outcome=self._finish(control, ref, "failed",exc.status)
        except InvalidOdooWriteAcknowledgement:
            outcome=self._finish(control, ref, "failed","invalid_acknowledgment")
        except Exception:
            # The durable stage determines whether any error can imply no dispatch.
            outcome=self._finish(control, ref, "failed","dispatch_or_verification_failed")
        get_events_service().record_runtime_outcome(outcome)
        return outcome

    @staticmethod
    def _receipt(attempt, observed_run, value):
        return {"evidence_id":uuid4().hex,"version":1,"run_id":attempt["run_id"],
                "task_id":attempt["task_id"],"invocation_id":attempt["invocation_id"],
                "attempt_ref":attempt["attempt_ref"],"action_digest":attempt["action_digest"],
                "role":"fahas","source_ref":"scoped_job_search_read","deliverable_id":"verified_job_rename",
                "effective_scope_ref":_digest(attempt["target"]), "observed_run":observed_run,
                "verification_rule":"changed_from_preview_and_acknowledged_target_readback",
                "status":"verified","observed_at":_now().isoformat(),"sensitivity":"projected",
                "value_digest":_digest(value)}

    def _finish(self, control, ref, status, reason, receipt=None):
        with control.condition:
            if control.scoped_effect_ref != ref:
                raise ApprovalPlanError("Only the root's effect may finish the operation.")
            try:
                control.finish()
            except ExecutionStopped as stopped:
                status,reason,receipt="cancelled",stopped.reason,None
            with self._transaction() as db:
                row = self._read(db,ref)
                if row["terminal"]:
                    return EffectOutcome(**json.loads(row["terminal"]))
                attempt = json.loads(row["attempt"]) if row["attempt"] else None
                if receipt is None:
                    if row["phase"] in ("possible_dispatch","acknowledged"):
                        status="inconclusive"
                    elif reason=="timeout":
                        status="timed_out"
                run_id=json.loads(row["plan"])["source_operation_id"]
                outcome=EffectOutcome(run_id,ref,status,row["phase"],attempt,reason,receipt)
                db.execute("UPDATE effects SET terminal=?,updated_at=? WHERE plan_ref=?",
                           (_encoded(outcome.__dict__),_now().isoformat(),ref))
        return outcome

    def reconcile(self, ref, session_id):
        control,target,binding = self._context(session_id)
        row=self._load(ref)
        plan,preview,action=self._validate(row,binding,control,recovery=True)
        if control.operation_id==plan.source_operation_id or _now()>=datetime.fromisoformat(plan.expires_at)+RECOVERY_WINDOW:
            raise ApprovalPlanError("Reconciliation needs a fresh scoped operation.")
        # Read-only. Neither the approval nor its original terminal event is opened again.
        phase=row["phase"]
        attempt=json.loads(row["attempt"]) if row["attempt"] else None
        terminal=json.loads(row["terminal"]) if row["terminal"] else None
        prior_receipt=terminal and terminal["receipt"]
        receipt=None
        if attempt is not None and (
            (attempt["plan_ref"],attempt["run_id"],attempt["owner"],attempt["target"],
             attempt["action_digest"],attempt["policy_revision"])
            != (ref,plan.source_operation_id,binding["owner"],binding["scope"],preview["action_digest"],POLICY_REVISION)
        ):
            raise ApprovalPlanError("The recovery checkpoint does not match the current policy.")
        disposition="not_dispatched"
        if attempt and phase in ("possible_dispatch","acknowledged"):
            disposition="inconclusive"
            try:
                pin=preview["body"]["schema"]
                if _approval_capability(target,action)[0]!=pin:
                    raise ApprovalPlanError("Recovery capability changed.")
                observed=self._observe(target,action["record_id"],pin)
                if observed==action["values"]["name"]:
                    disposition="desired_state_observed_unattributed"
                    if phase=="acknowledged":
                        receipt=self._receipt(attempt,control.operation_id,observed)
                        disposition="verified"
            except (ApprovalPlanError,OSError):
                pass
        check={"recovery_run":control.operation_id,"prior_run":plan.source_operation_id,"plan_ref":ref,
               "attempt_ref": attempt and attempt["attempt_ref"],"disposition":disposition,
               "receipt":receipt,"prior_receipt":prior_receipt,
               "policy_revision":POLICY_REVISION,"recorded_at":_now().isoformat()}
        with control.condition:
            with self._root_transaction(control) as db:
                db.execute("INSERT OR IGNORE INTO reconciliations(plan_ref,recovery_run,state) VALUES (?,?,?)",
                           (ref,control.operation_id,_encoded(check)))
                record=db.execute("SELECT sequence,state FROM reconciliations WHERE plan_ref=? AND recovery_run=?",
                                  (ref,control.operation_id)).fetchone()
            control.finish()
        result=json.loads(record["state"])|{"sequence":record["sequence"]}
        get_events_service().emit_event(control.operation_id,"fahas","scoped_effect_reconciled","in_progress",
          update_status=False,metadata={"plan_ref":ref,"prior_run":plan.source_operation_id,
           "disposition":result["disposition"],"sequence":result["sequence"],"attempt_ref":result["attempt_ref"]})
        get_events_service().record_runtime_outcome(ReconciliationOutcome(control.operation_id,result))
        return result

