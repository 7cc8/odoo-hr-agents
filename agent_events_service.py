"""
خدمة الأحداث وإدارة سير العمليات لمنظومة الوكلاء (Agent Events & Operations Service)
=====================================================================================
المصدر الحقيقي والمركزي لأحداث التنفيذ الفعلي لمنظومة وكلاء Odoo HR:
- تسجيل الأحداث الحقيقية وتوثيق مسار العمليات دون تزييف أو مؤقتات وهمية.
- متابعة الحالات التشغيلية الدقيقة لكل وكيل من الوكلاء الـ 8 المعتمدين.
- ربط الأحداث مع سجل (Sijil) وتخزينها في الدفتر اللاتراجعي logs/agent_operations_log.jsonl.
- دعم البث المباشر للأحداث (SSE) والاسترجاع المستقل عند انقطاع الاتصال أو تحديث الصفحة.
- حماية سرية البيانات وعزل النطاقات والشركات.
"""

from __future__ import annotations

from copy import deepcopy

import os
import re
import json
import uuid
import time
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent
LOGS_DIR = ROOT_DIR / "logs"
LOGS_DIR.mkdir(parents=True, exist_ok=True)
AGENT_OPS_LOG_FILE = LOGS_DIR / "agent_operations_log.jsonl"

# تعريف الوكلاء الـ 8 المعتمدين
AGENTS_REGISTRY: Dict[str, Dict[str, Any]] = {
    "seraj": {
        "id": "seraj",
        "name_ar": "سراج",
        "title_ar": "المنسق العام والمحاور",
        "role_ar": "المنسق والمحاور ومتابع المهام",
        "accent_color": "#38bdf8",  # Sky Blue
        "border_color": "#0284c7",
        "bg_soft": "rgba(56, 189, 248, 0.08)",
        "icon": "sparkles",
        "is_helper": False,
        "description_short": "إدارة الحوار وتوجيه الطلبات وتنسيق المهام بين الوكلاء وشرح النتائج",
    },
    "fahas": {
        "id": "fahas",
        "name_ar": "فاحص",
        "title_ar": "وكيل الاستعلام والتحقق",
        "role_ar": "القراءة والتحقق من بيانات Odoo",
        "accent_color": "#06b6d4",  # Cyan
        "border_color": "#0891b2",
        "bg_soft": "rgba(6, 182, 212, 0.08)",
        "icon": "search",
        "is_helper": False,
        "description_short": "القراءة والاستعلام والتحقق المستقل بعد التنفيذ",
    },
    "modaqeq": {
        "id": "modaqeq",
        "name_ar": "مدقق",
        "title_ar": "وكيل التدقيق والامتثال",
        "role_ar": "التحقق من البيانات والقواعد",
        "accent_color": "#6366f1",  # Indigo
        "border_color": "#4f46e5",
        "bg_soft": "rgba(99, 102, 241, 0.08)",
        "icon": "shield-check",
        "is_helper": False,
        "description_short": "فحص سلامة البيانات وقواعد نظام العمل والتطابق المرجعي",
    },
    "mowafaq": {
        "id": "mowafaq",
        "name_ar": "موفق",
        "title_ar": "وكيل المطابقة الذكية",
        "role_ar": "المطابقة عند الحاجة",
        "accent_color": "#ec4899",  # Pink
        "border_color": "#db2777",
        "bg_soft": "rgba(236, 72, 153, 0.08)",
        "icon": "git-merge",
        "is_helper": False,
        "description_short": "مطابقة الأسماء والمسميات والكيانات عند الالتباس أو تباين الصياغة",
    },
    "hares": {
        "id": "hares",
        "name_ar": "حارس",
        "title_ar": "وكيل الحوكمة والصلاحيات",
        "role_ar": "الصلاحيات والسياسات والاعتماد",
        "accent_color": "#ef4444",  # Coral Red
        "border_color": "#dc2626",
        "bg_soft": "rgba(239, 68, 68, 0.08)",
        "icon": "lock",
        "is_helper": False,
        "description_short": "حواجز الأمان وعزل النماذج وإصدار خطط الاعتماد والتحقق المزدوج",
    },
    "musleh": {
        "id": "musleh",
        "name_ar": "مصلح",
        "title_ar": "وكيل المعالجة الذاتية",
        "role_ar": "التشخيص والمعالجة ضمن الحدود",
        "accent_color": "#f59e0b",  # Amber
        "border_color": "#d97706",
        "bg_soft": "rgba(245, 158, 11, 0.08)",
        "icon": "wrench",
        "is_helper": False,
        "description_short": "تشخيص الأخطاء التشغيلية والمعالجة الذاتية ضمن السياسات والحجر الصحي",
    },
    "katib": {
        "id": "katib",
        "name_ar": "كاتب",
        "title_ar": "وكيل التنفيذ والكتابة",
        "role_ar": "تنفيذ العملية المعتمدة",
        "accent_color": "#10b981",  # Emerald / Phosphor Green
        "border_color": "#059669",
        "bg_soft": "rgba(16, 185, 129, 0.08)",
        "icon": "pencil",
        "is_helper": False,
        "description_short": "المنفذ الحصري لعمليات الكتابة والتعديل والأرشفة والحذف المحكوم في Odoo",
    },
    "sijil": {
        "id": "sijil",
        "name_ar": "سجل",
        "title_ar": "وكيل الرقابة والتوثيق",
        "role_ar": "توثيق الأحداث والنتائج",
        "accent_color": "#9281f7",  # Iris Violet
        "border_color": "#7c3aed",
        "bg_soft": "rgba(146, 129, 247, 0.08)",
        "icon": "book-open",
        "is_helper": False,
        "description_short": "التوثيق اللاتراجعي للعمليات وإصدار تقارير التدقيق والحوكمة الرسمية PDF",
    },
}

# الحالات التشغيلية الدقيقة المنصوص عليها
STATUS_LABELS_AR: Dict[str, str] = {
    "idle": "جاهز",
    "ready": "جاهز",
    "analyzing_request": "يحلل الطلب",
    "querying_odoo": "يستعلم من Odoo",
    "inspecting_data": "يفحص البيانات",
    "matching_references": "يقارن المراجع",
    "verifying_permissions": "يتحقق من الصلاحيات",
    "waiting_user_clarification": "ينتظر توضيح المستخدم",
    "waiting_clarification": "ينتظر توضيح المستخدم",
    "waiting_approval": "ينتظر الاعتماد",
    "executing_write": "ينفذ التعديل",
    "verifying_result": "يتحقق من النتيجة",
    "documenting_audit": "يوثق العملية",
    "completed": "اكتمل",
    "failed": "تعذر التنفيذ",
    "denied": "رُفض التنفيذ",
    "timed_out": "انتهت مهلة التنفيذ",
    "unknown": "حالة التنفيذ غير متاحة",
    "inconclusive": "النتيجة غير محسومة",
    "partial": "تنفيذ جزئي",
    "cancelled": "أُلغيت",
    "disconnected": "انقطع اتصال متابعة الأحداث",
}

TERMINAL_OPERATION_STATUSES = frozenset({"completed", "failed", "cancelled", "inconclusive", "partial"})


OPERATION_REPLAY_LIMIT = 200
_WAITING_STATUS = {
    "waiting_user_clarification": "needs_clarification",
    "waiting_clarification": "needs_clarification",
    "waiting_approval": "waiting_approval",
}


def operation_state(operation):
    """Project runtime truth and identify the confidence of legacy-only status."""
    outcome = public_event(operation.get("runtime_outcome"))
    legacy = operation.get("status") or "unknown"
    status = outcome["status"] if outcome else _WAITING_STATUS.get(legacy, legacy)
    source = "runtime" if outcome else "legacy" if status != "unknown" else "unavailable"
    return {
        "version": 1,
        "run_id": operation.get("operation_id"),
        "status": status,
        "status_label": STATUS_LABELS_AR.get(status, STATUS_LABELS_AR.get(legacy, status)),
        "source": source,
        "terminal": status in TERMINAL_OPERATION_STATUSES | {"denied", "timed_out", "unsupported", "rejected"},
        "verified_completion": bool(
            outcome and status == "completed"
            and type(outcome.get("verified_deliverables")) is int
            and outcome["verified_deliverables"] > 0
            and outcome.get("missing_deliverables") == 0
            and operation.get("operation_id")
            and outcome.get("run_id") == operation["operation_id"]
            and isinstance(outcome.get("evidence_refs"), list)
            and all(isinstance(ref, str) and ref for ref in outcome["evidence_refs"])
            and len(set(outcome["evidence_refs"])) >= outcome["verified_deliverables"]
        ),
        "runtime_outcome": outcome,
        "stop_reason": operation.get("execution_stop") or (outcome or {}).get("stop_reason"),
    }


def public_event(event):
    private = {"reasoning", "reasoningcontent", "privatereasoning", "hiddenreasoning", "thinking",
               "thoughtsignature", "continuation", "continuationpayload", "privatecontinuationmetadata",
               "prompt", "messages", "rawrecord", "rawrecords", "rawexception", "storagepath"}
    def project(value):
        if isinstance(value, dict):
            return {key: project(data) for key, data in value.items()
                    if re.sub(r"[^a-z0-9]", "", str(key).lower()) not in private}
        if isinstance(value, list):
            return [project(data) for data in value]
        return value
    return project(mask_audit_secrets(event))


def operation_replay(operation, after):
    events = operation.get("events", [])
    first = events[0]["sequence"] if events else 0
    last = events[-1]["sequence"] if events else 0
    gap = after > last or (after != 0 and after < first - 1)
    return {
        "events": [] if gap else [event for event in events if event["sequence"] > after],
        "first_sequence": first,
        "last_sequence": last,
        "replay_gap": gap,
    }


class AuditLogPersistenceError(RuntimeError):
    """يُطلق عند تعذّر حفظ حدث العملية في ملف التدقيق الدائم على القرص."""


def normalize_agent_id(agent_name: Optional[str]) -> str:
    """توحيد معرفات الوكلاء لضمان التطابق التام عبر كافة المنظومة."""
    if not agent_name:
        return "seraj"
    a = str(agent_name).lower().strip()
    mapping = {
        "mudaqqiq": "modaqeq",
        "modaqqeq": "modaqeq",
        "muwaffaq": "mowafaq",
        "mowaffaq": "mowafaq",
        "mosleh": "musleh",
        "muslih": "musleh",
        "fahas": "fahas",
        "fahes": "fahas",
        "hares": "hares",
        "haris": "hares",
        "katib": "katib",
        "kateb": "katib",
        "sijil": "sijil",
        "seraj": "seraj",
        "siraj": "seraj",
    }
    return mapping.get(a, a)


_REDACTED = "••••••••"
_APPROVAL_OR_PROVIDER_TOKEN = re.compile(
    r"\b(?:(?:DISC|APR|ATTEND|CTR|EOS|GR|LEAVE|LOAN|PAY|APP|LTR|WARN|EXP)-[0-9a-f]{8}"
    r"|sk-[A-Za-z0-9_-]{18,}|AQ\.[A-Za-z0-9_-]{20,}|AIza[A-Za-z0-9_-]{30,}"
    r"|(?:ghp_|github_pat_)[A-Za-z0-9_-]{20,}|\d{7,11}:[A-Za-z0-9_-]{30,})\b",
    re.IGNORECASE,
)
_LABELLED_SECRET = re.compile(
    r"(\b(?:bearer\s+|(?:api[_ -]?key|x-api-key|x-auth-token|approval[_ -]?token|"
    r"access[_ -]?token|token|password|authorization|iban|passport[_ -]?(?:id|number)|"
    r"national[_ -]?id|identification[_ -]?id|iqama(?:[_ -]?id)?)['\"]?\s*[=:]\s*(?:(?:bearer|basic)\s+)?['\"]?))"
    r"([\w./+%~=-]{4,})",
    re.IGNORECASE,
)
_URL_CREDENTIAL = re.compile(r"(https?://)[^\s/@]+:[^\s/@]+@", re.IGNORECASE)


def scoped_specialist_audit_metadata(repository: Any) -> dict[str, Any]:
    from odoo_config_manager import OdooExecutionScope, current_odoo_scope
    from seraj_session_manager import current_session_owner

    owner = current_session_owner()
    if not owner:
        return {}
    metadata = {"session_owner": owner}
    scope = current_odoo_scope()
    if scope is None:
        # Legacy HTTP services use the repository already bound to their default destination.
        config = {key: getattr(repository, key, None) for key in ("url", "db", "username")}
        connection = getattr(repository, "_connection_id", "default")
        if not isinstance(connection, str) or not all(isinstance(value, str) and value for value in config.values()):
            return metadata
        scope = OdooExecutionScope(connection, config)
    return {**metadata, "session_target": scope.target_identity,
            "connection_id": scope.connection_id, "company_id": scope.company_id}


def mask_audit_secrets(obj: Any) -> Any:
    """Make a logging copy with credential values removed, retaining identifiers and usage counts."""
    if isinstance(obj, dict):
        clean = {}
        for key, value in obj.items():
            normalized = re.sub(r"[^a-z0-9]", "", str(key).lower())
            sensitive = (
                normalized in {"authorization", "proxyauthorization", "authentication", "cookie", "setcookie",
                               "pin", "passphrase", "apikey", "xapikey", "privkey", "privatekey",
                               "bankaccountnumber", "iban", "bankaccountid", "identificationid", "nationalid",
                               "nationalidnumber", "iqama", "iqamaid", "passportid", "passportnumber",
                               "workemail", "privateemail", "attemptedworkemail",
                               "mobilephone", "privatephone", "phone", "mobile", "jawwal", "email",
                               "homeaddress", "privateaddress"}
                or normalized.endswith(("token", "password", "secret", "credential", "credentials", "apikey", "privatekey"))
                or normalized in {"approvalcode", "confirmationcode"}
            )
            clean[key] = _REDACTED if sensitive else mask_audit_secrets(value)
        return clean
    if isinstance(obj, (list, tuple)):
        return [mask_audit_secrets(item) for item in obj]
    if isinstance(obj, str):
        text = _APPROVAL_OR_PROVIDER_TOKEN.sub(_REDACTED, obj)
        text = _LABELLED_SECRET.sub(lambda m: m[1] + _REDACTED, text)
        return _URL_CREDENTIAL.sub(lambda m: m[1] + _REDACTED + "@", text)
    return obj


def is_odoo_operation_event(event_data: Dict[str, Any]) -> bool:
    """
    التحقق الصارم مما إذا كان الحدث يمثل عملية فعلية مؤثرة داخل Odoo تستوجب التوثيق في «سجل»:
    - حذف (delete / unlink / remove)
    - أرشفة (archive / unarchive)
    - إضافة / إنشاء (create / add / insert / new_employee / batch_imported)
    - تعديل (update / modify / edit / write)

    يُستبعد تماماً وبشكل قاطع:
    - أسئلة واستفسارات المستخدم والرسائل العادية (chat_turn, message_received)
    - استعلامات القراءة والبحث من Odoo (read, count, search, fields_get, odoo_query)
    - استشارات نظام العمل وشروحات المواد القانونية (labor_law_consultation)
    - رسائل المتابعة وطلب التوضيح وتحديثات الحالة العادية
    """
    evt_type = str(event_data.get("event_type", "")).lower()
    desc = str(event_data.get("description_ar", "")).lower()
    agent = str(event_data.get("agent", "")).lower()
    metadata = event_data.get("metadata") or {}
    action = str(metadata.get("action") or event_data.get("action") or "").lower()

    # 1. استبعاد صريح وقاطع لكافة الأسئلة واستعلامات القراءة والاستشارات
    EXCLUDED_TYPES = {
        "operation_started", "query_received", "odoo_query", "task_completed",
        "waiting_clarification", "clarification_answered", "labor_law_consult",
        "labor_law_consultation", "chat_turn", "message_received", "search",
        "read", "count", "browse"
    }
    if evt_type in EXCLUDED_TYPES:
        return False

    # استبعاد أي وصف يرتبط بالاستعلام أو القراءة أو الاستشارة أو المحادثة
    EXCLUDED_WORDS = ("استعلام", "يحلل الطلب", "يشرح النتيجة", "استشارة", "استفسار", "سؤال", "بحث عن")
    if any(w in desc for w in EXCLUDED_WORDS):
        return False

    # 2. أحداث تنفيذ العمليات الفعلية المؤثرة في Odoo
    MUTATING_EVENT_TYPES = {
        "write_executed", "deletion_executed", "record_created", "record_updated",
        "record_archived", "record_unarchived", "record_deleted", "batch_imported",
        "contract_applied", "payroll_applied", "loan_applied", "warning_applied",
        "letter_applied", "expense_applied", "leave_applied", "record_audit_logged"
    }
    if evt_type in MUTATING_EVENT_TYPES:
        return True

    # 3. عمليات كاتب المعتمدة (المنفذ الحصري للعمليات المؤثرة في Odoo)
    if agent == "katib" and event_data.get("status") in ("completed", "executing_write", "success", "executing_delete"):
        return True

    # 4. فحص الإجراء المباشر الصريح (حذف، أرشفة، إضافة، تعديل)
    MUTATING_ACTIONS = {
        "create", "add", "insert", "update", "modify", "edit", "write",
        "archive", "unarchive", "delete", "unlink", "remove", "apply", "import",
        "حذف", "أرشفة", "إضافة", "إنشاء", "تعديل"
    }
    if action in MUTATING_ACTIONS:
        return True

    return False


class AgentEventsService:
    """
    محرك إدارة الأحداث والعمليات لمنظومة الوكلاء.
    Thread-safe، يحفظ السجلات في الذاكرة وفي ملف JSONL اللاتراجعي الموحد مع سجل.
    """

    _instance: Optional[AgentEventsService] = None
    _lock = threading.Lock()

    def __init__(self):
        self._lock = threading.Lock()
        self.operations: Dict[str, Dict[str, Any]] = {}
        self.operation_events: Dict[str, List[Dict[str, Any]]] = {}
        self._local_operations: set[str] = set()
        self.agent_statuses: Dict[str, Dict[str, Any]] = {
            a_id: {
                "agent_id": a_id,
                "status_code": "ready",
                "status_label": "جاهز",
                "active_operation_id": None,
                "last_active_at": None,
                "last_task": "في انتظار المهام",
            }
            for a_id in AGENTS_REGISTRY
        }
        self._load_recent_from_disk()

    @classmethod
    def get_instance(cls) -> AgentEventsService:
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def _load_recent_from_disk(self) -> None:
        """قراءة آخر أحداث مسجلة لتهيئة الحالة عند إعادة تشغيل الخادم."""
        if not AGENT_OPS_LOG_FILE.exists():
            return
        try:
            with open(AGENT_OPS_LOG_FILE, "r", encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()
                # P3: تحسين - تحميل آخر 200 سطر بدلاً من 100 لضمان تغطية أفضل
                for line in lines[-200:]:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        evt = json.loads(line)
                        op_id = evt.get("operation_id")
                        if not op_id:
                            continue
                        agent_id = normalize_agent_id(evt.get("agent"))
                        evt["agent"] = agent_id
                        if op_id not in self.operation_events:
                            self.operation_events[op_id] = []
                        history = self.operation_events[op_id]
                        seq = evt.get("sequence", 0)
                        if type(seq) is not int or seq < 0 or (history and seq <= history[-1]["sequence"]):
                            continue
                        evt["sequence"] = seq
                        history.append(evt)
                        del history[:-OPERATION_REPLAY_LIMIT]
                        clean_status = "unknown"
                        if op_id not in self.operations:
                            self.operations[op_id] = {
                                "operation_id": op_id,
                                "created_at": evt.get("timestamp"),
                                "updated_at": evt.get("timestamp"),
                                "user_query": evt.get("user_query", "عملية موثقة"),
                                "operation_type": evt.get("operation_type", "operation"),
                                "session_owner": evt.get("session_owner"),
                                "session_target": evt.get("session_target"),
                                "chat_id": evt.get("chat_id"),
                                "status": clean_status,
                                "status_label": STATUS_LABELS_AR.get(clean_status, STATUS_LABELS_AR["unknown"]),
                                "active_agent": agent_id,
                                "company_id": evt.get("company_id"),
                                "company_name": evt.get("company_name"),
                                "connection_id": evt.get("connection_id", "default"),
                                "requester": evt.get("requester", "المستخدم"),
                                "plan_id": evt.get("plan_id"),
                                "plan": None,
                                "clarification": None,
                            }
                        self._restore_status(self.operations[op_id], evt)
                    except Exception:
                        continue
        except Exception:
            pass

    @staticmethod
    def _restore_status(operation, event):
        if operation.get("runtime_outcome") or operation.get("execution_stop"):
            return
        kind = event.get("event_type")
        metadata = event.get("metadata") or {}
        operation["updated_at"] = event.get("timestamp")
        if kind not in ("runtime_outcome", "execution_stopped"):
            if event.get("updates_operation_status", kind in {"preview", "checkpoint"}) and event.get("status") in _WAITING_STATUS:
                operation["status"] = event["status"]
                operation["status_label"] = STATUS_LABELS_AR[event["status"]]
            return
        status = event.get("status") or "unknown"
        operation["status"] = status
        operation["status_label"] = STATUS_LABELS_AR.get(status, status)
        outcome = event.get("runtime_outcome")
        if outcome is None and metadata.get("version") == 1:
            outcome = {k: v for k, v in metadata.items() if k != "write_dispatched"}
        if outcome and outcome.get("run_id") == operation["operation_id"]:
            operation["runtime_outcome"] = outcome
        if kind == "execution_stopped":
            operation["execution_stop"] = metadata.get("stop_reason", "cancelled")

    def start_operation(
        self,
        user_query: str,
        operation_type: str = "query",
        company_id: Optional[int] = None,
        company_name: Optional[str] = None,
        connection_id: str = "default",
        requester: str = "المستخدم",
        chat_id: str = "default",
        operation_id: Optional[str] = None,
    ) -> str:
        """بدء عملية جديدة وتسجيلها في المنظومة."""
        from odoo_config_manager import current_odoo_scope
        from seraj_session_manager import current_session_owner

        scope = current_odoo_scope()
        owner = current_session_owner()

        with self._lock:
            user_query = mask_audit_secrets(user_query)
            requester = mask_audit_secrets(requester)
            op_id = operation_id or f"op_{int(time.time())}_{uuid.uuid4().hex[:6]}"
            if op_id in self.operations and (owner is not None or self.operations[op_id].get("session_owner")):
                op_id = f"op_{int(time.time())}_{uuid.uuid4().hex}"
            now_iso = datetime.now(timezone.utc).isoformat()

            self.operations[op_id] = {
                "operation_id": op_id,
                "created_at": now_iso,
                "updated_at": now_iso,
                "user_query": user_query.strip(),
                "operation_type": operation_type,
                "status": "analyzing_request",
                "status_label": STATUS_LABELS_AR.get("analyzing_request", "يحلل الطلب"),
                "active_agent": "seraj",
                "company_id": company_id,
                "company_name": company_name,
                "connection_id": connection_id,
                "requester": requester,
                "chat_id": chat_id,
                "session_owner": owner,
                "session_target": scope.target_identity if owner and scope else None,
                "plan_id": None,
                "plan": None,
                "clarification": None,
                "result": None,
                "error": None,
            }
            self.operation_events[op_id] = []
            self._local_operations.add(op_id)

            # تحديث حالة سراج
            self.agent_statuses["seraj"]["status_code"] = "analyzing_request"
            self.agent_statuses["seraj"]["status_label"] = STATUS_LABELS_AR["analyzing_request"]
            self.agent_statuses["seraj"]["active_operation_id"] = op_id
            self.agent_statuses["seraj"]["last_active_at"] = now_iso
            self.agent_statuses["seraj"]["last_task"] = f"استلام وتحليل الطلب: «{user_query[:40]}...»"

            # تسجيل الحدث الأولي
            self._emit_event_locked(
                operation_id=op_id,
                agent="seraj",
                event_type="operation_started",
                status="analyzing_request",
                description_ar="بدء العملية وتنسيق مهام الوكلاء",
                from_agent=None,
                to_agent="seraj",
                company_id=company_id,
                company_name=company_name,
                connection_id=connection_id,
            )

            return op_id

    def emit_event(
        self,
        operation_id: str,
        agent: str = "system",
        event_type: str = "custom",
        status: str = "completed",
        description_ar: str = "",
        from_agent: Optional[str] = None,
        to_agent: Optional[str] = None,
        plan_id: Optional[str] = None,
        plan_version: Optional[str] = None,
        task_id: Optional[str] = None,
        attempt_id: Optional[str] = None,
        result_ref: Optional[Dict[str, Any]] = None,
        company_id: Optional[int] = None,
        company_name: Optional[str] = None,
        connection_id: Optional[str] = None,
        plan: Optional[Dict[str, Any]] = None,
        clarification: Optional[Dict[str, Any]] = None,
        final_result: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        update_status: bool = True,
        require_persisted: bool = False,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """تسجيل حدث تنفيذي فعلي ونشره وتوثيقه في ملف التدقيق."""
        # توافقية مع استدعاءات تمرر agent_name أو details
        if "agent_name" in kwargs and (not agent or agent == "system"):
            agent = kwargs.pop("agent_name")
        if "details" in kwargs and result_ref is None:
            result_ref = kwargs.pop("details")
        if not description_ar:
            description_ar = f"{agent}: {event_type}"

        with self._lock:
            op = self.operations.get(operation_id, {})
            if op.get("execution_stop") or op.get("runtime_outcome"):
                return {}
            return self._emit_event_locked(
                operation_id=operation_id,
                agent=agent,
                event_type=event_type,
                status=status,
                description_ar=description_ar,
                from_agent=from_agent,
                to_agent=to_agent,
                plan_id=plan_id,
                plan_version=plan_version,
                task_id=task_id,
                attempt_id=attempt_id,
                result_ref=result_ref,
                company_id=company_id,
                company_name=company_name,
                connection_id=connection_id,
                plan=plan,
                clarification=clarification,
                final_result=final_result,
                error=error,
                metadata=metadata,
                update_status=update_status,
                require_persisted=require_persisted,
                **kwargs,
            )

    def _emit_event_locked(
        self,
        operation_id: str,
        agent: str,
        event_type: str,
        status: str,
        description_ar: str,
        from_agent: Optional[str] = None,
        to_agent: Optional[str] = None,
        plan_id: Optional[str] = None,
        plan_version: Optional[str] = None,
        task_id: Optional[str] = None,
        attempt_id: Optional[str] = None,
        result_ref: Optional[Dict[str, Any]] = None,
        company_id: Optional[int] = None,
        company_name: Optional[str] = None,
        connection_id: Optional[str] = None,
        plan: Optional[Dict[str, Any]] = None,
        clarification: Optional[Dict[str, Any]] = None,
        final_result: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        update_status: bool = True,
        require_persisted: bool = False,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        now_iso = datetime.now(timezone.utc).isoformat()
        evt_list = self.operation_events.setdefault(operation_id, [])
        seq = evt_list[-1]["sequence"] + 1 if evt_list else 1
        evt_id = f"evt_{operation_id}_{seq}"

        safe_result = mask_audit_secrets(result_ref) if result_ref else None
        meta_dict = metadata or {}
        reasoning = kwargs.get("reasoning") or meta_dict.get("reasoning")
        decision = kwargs.get("decision") or meta_dict.get("decision")
        action = kwargs.get("action") or meta_dict.get("action") or event_type

        event_data: Dict[str, Any] = {
            "event_id": evt_id,
            "operation_id": operation_id,
            "sequence": seq,
            "timestamp": now_iso,
            "agent": agent,
            "event_type": event_type,
            "action": action,
            "reasoning": reasoning,
            "decision": decision,
            "status": status,
            "status_label": STATUS_LABELS_AR.get(status, status),
            "description_ar": description_ar,
            "from_agent": from_agent,
            "to_agent": to_agent,
            "plan_id": plan_id,
            "plan_version": plan_version,
            "task_id": task_id,
            "attempt_id": attempt_id,
            "result_ref": safe_result,
            "company_id": company_id,
            "company_name": company_name,
            "connection_id": connection_id,
            "metadata": meta_dict,
            "updates_operation_status": update_status,
        }
        if "runtime_outcome" in kwargs:
            event_data["runtime_outcome"] = kwargs["runtime_outcome"]
        operation = self.operations.get(operation_id, {})
        if operation:
            event_data["operation_type"] = operation.get("operation_type")
        if operation.get("session_owner"):
            event_data.update(
                session_owner=operation["session_owner"], session_target=operation.get("session_target"),
                chat_id=operation.get("chat_id"), company_id=operation.get("company_id"),
                connection_id=operation.get("connection_id"),
            )
        if error:
            event_data["error"] = error
        event_data = mask_audit_secrets(event_data)

        # قيد الحدث في دفتر سجل اللاتراجعي قبل اعتماد التغييرات بالذاكرة لضمان الاتساق
        try:
            with open(AGENT_OPS_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(event_data, ensure_ascii=False) + "\n")
                f.flush()
        except Exception as exc:
            if require_persisted:
                raise AuditLogPersistenceError("تعذّر حفظ حدث العملية في سجل التدقيق الدائم.") from exc

        # إغلاق الأحداث السابقة المفتوحة وحساب المدة المنقضية بدقة لمنع بقاء أي شارة معلقة في الـ Timeline
        if update_status and evt_list:
            prev_evt = evt_list[-1]
            if prev_evt.get("status") in ("in_progress", "analyzing_request", "inspecting_data", "matching_references", "executing_write", "pending", "querying_odoo"):
                prev_status = status if event_type == "execution_stopped" else "completed"
                prev_evt["status"] = prev_status
                prev_evt["status_label"] = STATUS_LABELS_AR.get(prev_status, prev_status)
                try:
                    prev_ts = datetime.fromisoformat(prev_evt["timestamp"])
                    curr_ts = datetime.fromisoformat(now_iso)
                    diff_ms = int((curr_ts - prev_ts).total_seconds() * 1000)
                    prev_evt["duration_ms"] = max(diff_ms, 50)
                except Exception:
                    prev_evt["duration_ms"] = 120

        evt_list.append(event_data)
        del evt_list[:-OPERATION_REPLAY_LIMIT]

        # تحديث العملية
        if operation_id in self.operations:
            op = self.operations[operation_id]
            op["updated_at"] = now_iso
            if update_status:
                op["active_agent"] = to_agent or agent
                op["status"] = status
                op["status_label"] = STATUS_LABELS_AR.get(status, status)
                if plan_id:
                    op["plan_id"] = plan_id
                if plan:
                    op["plan"] = mask_audit_secrets(plan)
                    op["pending_action"] = op["plan"]
                if clarification:
                    op["clarification"] = mask_audit_secrets(clarification)
                if final_result:
                    op["result"] = mask_audit_secrets(final_result)
                if error:
                    op["error"] = mask_audit_secrets(error)

        # تحديث حالة الوكيل النشط عند انتقالات دورة الحياة فقط
        if update_status:
            target_agent = normalize_agent_id(to_agent or agent)
            if target_agent in self.agent_statuses:
                self.agent_statuses[target_agent]["status_code"] = status
                self.agent_statuses[target_agent]["status_label"] = STATUS_LABELS_AR.get(status, status)
                self.agent_statuses[target_agent]["active_operation_id"] = operation_id
                self.agent_statuses[target_agent]["last_active_at"] = now_iso
                self.agent_statuses[target_agent]["last_task"] = event_data["description_ar"]

            # إذا اكتملت العملية أو فشلت، إغلاق كافة الخطوات العالقة وتعود الوكلاء تدريجياً لحالة الجاهزية
            if status in ("completed", "failed", "cancelled", "inconclusive", "partial"):
                for e in evt_list:
                    if e.get("status") in ("in_progress", "analyzing_request", "inspecting_data", "matching_references", "executing_write", "pending", "querying_odoo"):
                        e["status"] = "completed" if status == "completed" else status
                        e["status_label"] = STATUS_LABELS_AR.get(e["status"], e["status"])
                        if not e.get("duration_ms"):
                            e["duration_ms"] = 120
                if target_agent in self.agent_statuses:
                    self.agent_statuses[target_agent]["active_operation_id"] = None
                    self.agent_statuses[target_agent]["status_code"] = "ready"
                    self.agent_statuses[target_agent]["status_label"] = "جاهز"

        return event_data

    def _record_count_outcome_locked(self, op, snapshot, *, stopped=None):
        if op.get("runtime_outcome"):
            return op.get("audit_persisted", True)
        fields = snapshot.event_fields()
        persisted = True
        metadata = fields if stopped is None else {
            **fields, "stop_reason": stopped.reason, "write_dispatched": stopped.write_dispatched,
        }
        try:
            self._emit_event_locked(
                snapshot.run_id, "seraj", "runtime_outcome" if stopped is None else "execution_stopped",
                snapshot.legacy_status, "انتهت عملية الاستعلام المحددة النطاق.",
                metadata=metadata, require_persisted=True, runtime_outcome=fields,
            )
        except AuditLogPersistenceError:
            persisted = False
            op["status"] = snapshot.legacy_status
            op["status_label"] = STATUS_LABELS_AR.get(snapshot.legacy_status, snapshot.legacy_status)
            if self.agent_statuses["seraj"].get("active_operation_id") == snapshot.run_id:
                self.agent_statuses["seraj"].update(active_operation_id=None, status_code="ready", status_label="جاهز")
        op["runtime_outcome"] = fields
        op["audit_persisted"] = persisted
        if stopped is not None:
            op["execution_stop"] = stopped.reason
        return persisted

    def record_runtime_outcome(self, snapshot, *, stopped=None):
        """Project one authoritative runtime outcome onto the protected operation."""
        with self._lock:
            op = self.operations.get(snapshot.run_id)
            if op and not op.get("execution_stop"):
                self._record_count_outcome_locked(op, snapshot, stopped=stopped)

    record_count_outcome = record_runtime_outcome

    def _record_execution_stop_locked(self, op, stopped, *, require_persisted: bool = False, count_run=None) -> bool:
        if count_run is not None and count_run.required:
            return self._record_count_outcome_locked(
                op, count_run.finish(stopped=stopped), stopped=stopped,
            )
        persisted = True
        try:
            self._emit_event_locked(
                operation_id=op["operation_id"], agent="seraj", event_type="execution_stopped", status=stopped.status,
                description_ar=str(stopped), metadata={
                    "stop_reason": stopped.reason, "write_dispatched": stopped.write_dispatched,
                },
                require_persisted=require_persisted,
            )
        except AuditLogPersistenceError:
            persisted = False
            now_iso = datetime.now(timezone.utc).isoformat()
            op["updated_at"] = now_iso
            op["status"] = stopped.status
            op["status_label"] = STATUS_LABELS_AR.get(stopped.status, stopped.status)
            if "seraj" in self.agent_statuses and self.agent_statuses["seraj"].get("active_operation_id") == op["operation_id"]:
                self.agent_statuses["seraj"]["active_operation_id"] = None
                self.agent_statuses["seraj"]["status_code"] = "ready"
                self.agent_statuses["seraj"]["status_label"] = "جاهز"
        op["execution_stop"] = stopped.reason
        op["audit_persisted"] = persisted
        return persisted

    def _cancel_operation_locked(self, op, control, *, require_persisted: bool = False):
        from execution_control import ExecutionStopped

        operation_id = op["operation_id"]
        if op.get("execution_stop"):
            return dict(op)
        if op.get("approval_started") and op.get("approval_operation_id") != operation_id:
            return None
        if control is not None:
            stopped = control.stop()
        elif (operation_id in self._local_operations and not op.get("approval_started")
              and op.get("status") in {"waiting_approval", "waiting_user_clarification", "waiting_clarification"}):
            stopped = ExecutionStopped("cancelled", "cancelled", False)
        else:
            stopped = None
        if stopped is None:
            return None
        collaboration = control.collaboration if control is not None else None
        inspection = control.fahas_inspection if control is not None else None
        effect = control.scoped_effect_finish if control is not None else None
        if effect is not None:
            self._record_count_outcome_locked(op, effect(stopped), stopped=stopped)
        elif collaboration is not None:
            self._record_count_outcome_locked(op, collaboration.finish(stopped=stopped), stopped=stopped)
        elif inspection is not None:
            self._record_count_outcome_locked(op, inspection.finish(None, stopped=stopped), stopped=stopped)
        elif control is not None and control.programmatic_read is not None:
            self._record_count_outcome_locked(op, control.programmatic_read.finish(stopped), stopped=stopped)
        else:
            self._record_execution_stop_locked(op, stopped, require_persisted=require_persisted,
                                               count_run=control.count_run if control is not None else None)
        return dict(op)

    def stop_execution(self, operation_id: str, stopped, *, count_run=None, program=None) -> None:
        """Persist an accepted runtime stop once, even when the worker returns late."""
        with self._lock:
            op = self.operations.get(operation_id)
            if op and not op.get("execution_stop") and not op.get("runtime_outcome"):
                if program is not None:
                    self._record_count_outcome_locked(op, program.finish(stopped), stopped=stopped)
                else:
                    self._record_execution_stop_locked(op, stopped, count_run=count_run)

    def request_execution_cancel(self, operation_id, control):
        # The caller holds the execution registry lock. No session lock is taken here.
        with self._lock:
            op = self.operations.get(operation_id)
            if not op:
                return None
            return self._cancel_operation_locked(op, control)

    def record_user_decision(
        self,
        operation_id: str,
        user_choice: str,
        *,
        approved_by: str = "Dashboard User",
        chat_id: Optional[str] = None,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """Atomically record a conditional user choice without corrupting lifecycle states."""
        from execution_control import active_execution

        with active_execution(operation_id) as control:
            with self._lock:
                op = self.operations.get(operation_id)
                if op is None:
                    disk_op = self._search_operation_on_disk(operation_id)
                    if disk_op is None:
                        return False, "not_found", None
                    if disk_op.get("status") in TERMINAL_OPERATION_STATUSES or disk_op.get("execution_stop"):
                        return False, "terminal_state", dict(disk_op)
                    return False, "historical_operation", dict(disk_op)

                current_status = op.get("status")
                if op.get("execution_stop") or (user_choice != "cancel" and control is not None and control.is_stopped):
                    return False, "stopped", dict(op)
                if current_status in TERMINAL_OPERATION_STATUSES:
                    return False, "terminal_state", dict(op)
                if op.get("approval_started") or current_status in {"executing_write", "verifying_result"}:
                    return False, "approval_already_started", dict(op)
                if operation_id not in self._local_operations and control is None:
                    return False, "historical_operation", dict(op)

                if user_choice == "cancel":
                    if control is not None and control.is_finished:
                        return False, "invalid_state", dict(op)
                    can_cancel = control is not None or (
                        operation_id in self._local_operations
                        and current_status in {"waiting_approval", "waiting_user_clarification", "waiting_clarification"}
                    )
                    if not can_cancel:
                        return False, "invalid_state", dict(op)
                elif operation_id not in self._local_operations or current_status != "waiting_approval":
                    return False, "invalid_state", dict(op)

                evt_status = current_status or "waiting_approval"
                self._emit_event_locked(
                    operation_id=operation_id,
                    agent="seraj",
                    event_type=f"user_decision_{user_choice}",
                    action=f"user_decision_{user_choice}",
                    status=evt_status,
                    description_ar=f"المستخدم اختار: {user_choice} (بواسطة {approved_by})",
                    reasoning=f"المستخدم اختار: {user_choice} (بواسطة {approved_by})",
                    metadata={
                        "user_choice": user_choice,
                        "approved_by": approved_by,
                        "chat_id": chat_id,
                    },
                    update_status=False,
                    require_persisted=True,
                )

                if user_choice == "cancel":
                    cancelled = self._cancel_operation_locked(op, control, require_persisted=True)
                    if cancelled is None:
                        return False, "invalid_state", dict(op)
                    audit_persisted = bool(cancelled.get("audit_persisted", True))
                    cancel_status = str(cancelled.get("status") or "cancelled")
                    reason = cancel_status if audit_persisted else f"{cancel_status}_audit_unpersisted"
                    return True, reason, cancelled

                recorded = dict(self.operations.get(operation_id) or op)
                recorded["audit_persisted"] = True
                return True, "recorded", recorded

    def begin_conversation_approval(self, source_id: str, operation_id: Optional[str]) -> bool:
        """Close the preview's cancellation window before a linked approval proceeds."""
        from execution_control import active_execution

        with active_execution(source_id) as control:
            with self._lock:
                source = self.operations.get(source_id)
                if (not source or source_id not in self._local_operations or source.get("execution_stop")
                        or (control is not None and control.is_stopped)
                        or source.get("approval_started") or source["status"] != "waiting_approval"):
                    return False
                source["approval_started"] = True
                source["approval_operation_id"] = operation_id
                if source_id != operation_id:
                    self._emit_event_locked(
                        operation_id=source_id, agent="hares", event_type="preview_approval_started",
                        status="completed", description_ar="أُغلقت المعاينة بعد بدء تنفيذ اعتماد مرتبط.",
                        metadata={"approval_operation_id": operation_id},
                    )
                return True

    def update_operation_status(self, operation_id: str, status: str) -> None:
        """تحديث حالة العملية مباشرة بأمان داخل الذاكرة."""
        with self._lock:
            if operation_id in self.operations:
                if self.operations[operation_id].get("execution_stop") or self.operations[operation_id].get("runtime_outcome"):
                    return
                self.operations[operation_id]["status"] = status
                self.operations[operation_id]["status_label"] = STATUS_LABELS_AR.get(status, status)
                self.operations[operation_id]["updated_at"] = datetime.now(timezone.utc).isoformat()
            else:
                self.operations[operation_id] = {
                    "operation_id": operation_id,
                    "status": status,
                    "status_label": STATUS_LABELS_AR.get(status, status),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }

    def get_operation(self, operation_id: str) -> Optional[Dict[str, Any]]:
        """استرجاع بيانات العملية وكافة أحداثها وخط سيرها."""
        with self._lock:
            op = self.operations.get(operation_id)
            if op:
                res = dict(op)
                if res.get("runtime_outcome"):
                    res["runtime_outcome"] = deepcopy(res["runtime_outcome"])
                res["events"] = [public_event(event) for event in self.operation_events.get(operation_id, [])]
                if not res.get("pending_action"):
                    if res.get("plan"):
                        res["pending_action"] = res["plan"]
                    elif res.get("plan_id"):
                        try:
                            from approval_plan_schema import ApprovalPlan
                            p = ApprovalPlan.load(res["plan_id"])
                            if p:
                                d = p.operation_details or {}
                                res["pending_action"] = {
                                    "type": p.plan_type,
                                    "action_type": p.plan_type,
                                    "action": d.get("action", p.plan_type),
                                    "plan_id": p.plan_id,
                                    "model": p.target_model,
                                    "name": d.get("name") or d.get("employee_name") or "موظف",
                                    "employee_name": d.get("employee_name") or d.get("name") or "موظف",
                                    "record_name": d.get("name") or d.get("employee_name") or "موظف",
                                    "employee_id": d.get("employee_id"),
                                    "record_id": d.get("record_id") or d.get("employee_id"),
                                    "field": d.get("field"),
                                    "field_label": d.get("field_label"),
                                    "old_value": d.get("old_value"),
                                    "new_value": d.get("new_value"),
                                    "values": d.get("values", {}),
                                }
                        except Exception:
                            pass
                res = public_event(res)
                res["operation_state"] = operation_state(res)
                return res
            
            # P3: البحث في القرص عند عدم وجود العملية في الذاكرة
            return self._search_operation_on_disk(operation_id)

    def get_operation_by_chat_id(self, chat_id: str) -> Optional[Dict[str, Any]]:
        """البحث عن عملية محادثة نشطة مرتبطة بجلسة معينة لمنع تكرار صفوف العمليات."""
        if not chat_id or chat_id == "default":
            return None
        with self._lock:
            for op in self.operations.values():
                if op.get("chat_id") == chat_id and op.get("operation_type") == "conversation":
                    return op
        return None
    
    def _search_operation_on_disk(self, operation_id: str) -> Optional[Dict[str, Any]]:
        """البحث عن عملية محددة في ملف السجل على القرص"""
        if not AGENT_OPS_LOG_FILE.exists():
            return None
        
        try:
            operation_events = []
            operation_data = None
            
            with open(AGENT_OPS_LOG_FILE, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        evt = json.loads(line)
                        if evt.get("operation_id") == operation_id:
                            seq = evt.get("sequence", 0)
                            if type(seq) is not int or seq < 0 or (operation_events and seq <= operation_events[-1]["sequence"]):
                                continue
                            evt["sequence"] = seq
                            operation_events.append(evt)
                            del operation_events[:-OPERATION_REPLAY_LIMIT]
                            # إنشاء بيانات العملية من أول حدث
                            if operation_data is None:
                                operation_data = {
                                    "operation_id": operation_id,
                                    "created_at": evt.get("timestamp"),
                                    "updated_at": evt.get("timestamp"),
                                    "user_query": evt.get("user_query", "عملية موثقة"),
                                    "operation_type": evt.get("operation_type", "operation"),
                                "session_owner": evt.get("session_owner"),
                                "session_target": evt.get("session_target"),
                                "chat_id": evt.get("chat_id"),
                                    "status": "unknown",
                                    "status_label": STATUS_LABELS_AR["unknown"],
                                    "active_agent": evt.get("agent", "sijil"),
                                    "company_id": evt.get("company_id"),
                                    "company_name": evt.get("company_name"),
                                    "connection_id": evt.get("connection_id", "default"),
                                    "requester": evt.get("requester", "المستخدم"),
                                    "plan_id": evt.get("plan_id"),
                                }
                            self._restore_status(operation_data, evt)
                    except Exception:
                        continue
            
            if operation_data and operation_events:
                operation_data["events"] = [public_event(event) for event in operation_events]
                operation_data = public_event(operation_data)
                operation_data["operation_state"] = operation_state(operation_data)
                return operation_data
            
            return None
            
        except Exception:
            return None

    def get_operation_events(self, operation_id: str, after_seq: int = 0) -> List[Dict[str, Any]]:
        """استرجاع الأحداث اللاحقة لتسلسل معين لدعم التحديث السريع."""
        with self._lock:
            events = self.operation_events.get(operation_id, [])
            return [e for e in events if e.get("sequence", 0) > after_seq]

    def get_recent_operations(self, limit: int = 20, offset: int = 0) -> List[Dict[str, Any]]:
        """استرجاع قائمة العمليات الأخيرة مرتبة من الأحدث للأقدم مع دعم الإزاحة (Pagination)."""
        with self._lock:
            ops = list(self.operations.values())
            ops.sort(key=lambda x: str(x.get("updated_at", "")), reverse=True)
            return ops[offset : offset + limit]

    def operations_page(self, limit: int, offset: int, query: str, group: str, *, visible=None):
        groups = {
            "completed": {"completed"}, "success": {"completed"},
            "pending": {"waiting_approval", "in_progress", "waiting_clarification", "running", "pending"},
            "critical": {"cancelled", "rejected", "failed"},
        }
        statuses = groups.get(group)
        needle = query.strip().casefold()
        with self._lock:
            rows = []
            for op in self.operations.values():
                if visible is not None and not visible(op):
                    continue
                if statuses and op.get("status") not in statuses:
                    continue
                if needle:
                    text = [str(op.get(key) or "") for key in (
                        "operation_id", "plan_id", "user_query", "operation_type", "company_id", "company_name",
                        "status", "status_label", "requester", "active_agent", "created_at",
                    )]
                    agent = AGENTS_REGISTRY.get(op.get("active_agent"), {})
                    if needle not in " ".join([*text, agent.get("name_ar", "")]).casefold():
                        continue
                rows.append(op)
            rows.sort(key=lambda op: str(op.get("updated_at", "")), reverse=True)
            return rows[offset:offset + limit], len(rows)

    def get_agents_overview(self, *, visible=None) -> List[Dict[str, Any]]:
        """استرجاع بطاقات وهوية كافة الوكلاء الـ 8 وحالاتهم الحالية."""
        with self._lock:
            events = self.operation_events
            if visible is not None:
                events = {key: value for key, value in events.items()
                          if key in self.operations and visible(self.operations[key])}
            result = []
            for a_id, meta in AGENTS_REGISTRY.items():
                st = self.agent_statuses.get(a_id, {})
                if visible is not None and st.get("active_operation_id") not in events:
                    st = {}
                item = dict(meta)
                item["status_code"] = st.get("status_code", "ready")
                item["status_label"] = st.get("status_label", "جاهز")
                item["active_operation_id"] = st.get("active_operation_id")
                item["last_active_at"] = st.get("last_active_at")
                item["last_task"] = st.get("last_task", "في انتظار المهام")
                # حساب عدد الأحداث والعمليات الفعلية المرتبطة بهذا الوكيل
                norm_a_id = normalize_agent_id(a_id)
                agent_event_count = sum(
                    1 for ev_list in events.values()
                    for ev in ev_list if normalize_agent_id(ev.get("agent")) == norm_a_id
                )
                agent_op_count = sum(
                    1 for ev_list in events.values()
                    if any(normalize_agent_id(ev.get("agent")) == norm_a_id for ev in ev_list)
                )
                item["operation_count"] = agent_op_count if visible is not None else max(st.get("operation_count", 0), agent_op_count)
                item["event_count"] = agent_event_count if visible is not None else max(st.get("event_count", 0), agent_event_count)

                # جمع آخر الأنشطة والمهام الفعلية للوكيل من سجل الأحداث
                recent_events = []
                for ev_list in events.values():
                    for ev in ev_list:
                        if normalize_agent_id(ev.get("agent")) == norm_a_id:
                            recent_events.append({
                                "timestamp": ev.get("timestamp"),
                                "description_ar": ev.get("description_ar") or ev.get("action") or "مهمة تشغيلية للوكيل",
                                "operation_id": ev.get("operation_id"),
                                "status": ev.get("status", "completed"),
                                "status_label": ev.get("status_label") or STATUS_LABELS_AR.get(ev.get("status", ""), "اكتمل"),
                                "action": ev.get("action"),
                            })
                recent_events.sort(key=lambda x: str(x.get("timestamp") or ""), reverse=True)
                item["recent_tasks"] = recent_events[:6]

                result.append(item)
            return result

    def get_active_operation(self) -> Optional[Dict[str, Any]]:
        """استرجاع العملية النشطة الحالية إن وجدت."""
        with self._lock:
            for op in reversed(list(self.operations.values())):
                if op.get("status") not in ("completed", "failed", "cancelled"):
                    res = dict(op)
                    res["events"] = list(self.operation_events.get(op["operation_id"], []))
                    return res
            # إذا لم توجد عملية نشطة، نرجع أحدث عملية
            if self.operations:
                latest = list(self.operations.values())[-1]
                res = dict(latest)
                res["events"] = list(self.operation_events.get(latest["operation_id"], []))
                return res
            return None

    def clear_memory(self) -> None:
        """مسح كافة العمليات والأحداث من الذاكرة لإعادة الضبط النظيف."""
        with self._lock:
            self.operations.clear()
            self._local_operations.clear()
            self.operation_events.clear()
            for st in self.agent_statuses.values():
                st["status_code"] = "ready"
                st["status_label"] = "جاهز"
                st["active_operation_id"] = None
                st["last_task"] = "في انتظار المهام"


def get_events_service() -> AgentEventsService:
    return AgentEventsService.get_instance()
