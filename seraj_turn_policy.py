"""Deterministic routing for destructive requests and well-defined Odoo counts."""

from dataclasses import dataclass, replace
import re


def normalized(text: str) -> str:
    return " ".join(re.sub(r"[\u064b-\u065f\u0670]", "", text.casefold()).strip(" \t\r\n.؟!?").split())


_EN_MUTATION = r"(?:creat|edit|modif|updat|delet|archiv|restor|writ|remov|mutat|chang)\w*"
_AR_MUTATION = (
    r"(?:ب?إنشاء|ب?انشاء|تنشئ|انشئ|ب?إضافة|اضافة|تضف|تضيف|ب?تعديل|تعدل|ب?تغيير|"
    r"تغير|ب?حذف|تحذف|احذف|ب?أرشفة|ارشفة|تؤرشف|تأرشف|ب?مسح|تمسح|"
    r"ب?إزالة|تزيل|ب?تنشيط|ب?تفعيل|ب?استرجاع|ب?استعادة|ب?تعطيل|ب?كتابة|تكتب)"
)
_CONSTRAINT = (
    r"\b(?:read[- ]only|للقراءة فقط|قراءة فقط)\b|"
    r"\b(?:leave|keep) (?:the )?(?:records|data) (?:unchanged|intact)\b"
)
_NEGATED = (
    rf"\b(?:without|do not|don['’]t|never|no)\s+(?:(?:want (?:you )?to|make|making|perform|performing)\s+)?(?:any\s+)?{_EN_MUTATION}\b"
    rf"|\b[وف]?(?:من دون|دون|بدون|من غير|عدم|ألا|أن لا|لا|لن)\s+"
    rf"(?:(?:أريد|أرغب)\s+(?:أن\s+)?)?"
    rf"(?:(?:تقم|تقوم)\s+بـ?\s*|(?:يتم|يجرى|إجراء|اجراء)\s+)?(?:أي\s+)?{_AR_MUTATION}\b"
)
_READ_ONLY = re.compile(rf"{_CONSTRAINT}|{_NEGATED}")
# Consume only the restriction's verbs and recognized objects. Residual
# language must still be evaluated as part of the task.
_RESTRICTION = re.compile(
    rf"(?:{_NEGATED})(?:\s*(?:[,،]|\band\b|\bor\b|أو)\s*(?:{_EN_MUTATION}|{_AR_MUTATION})\b)*"
    r"(?:\s+(?:(?:any|the|employee|odoo)\s+)*(?:records?|data|anything|changes?)\b"
    r"|\s+(?:أي\s+)?(?:السجلات|سجلات|سجل|البيانات|بيانات|شيئا|شيء)\b)?"
)
_REQUEST_WORDS = r"من فضلك|يرجى|[أا]ريد(?: منك)?(?: أن)?|الرجاء|please|i (?:want|would like) (?:you )?to"
_REQUEST = rf"(?:(?:{_REQUEST_WORDS})\s+)?"
_ACTIONS = {
    "unarchive": r"إلغاء الأرشفة|إلغاء أرشفة|الغ ارشفة|الغ أرشفة|إعادة تنشيط|اعد تنشيط|أعد تنشيط|استرجع|استرجاع|ارجع|أرجع|تنشيط|تفعيل|استعادة|unarchive|reactivate|restore",
    "archive": r"إيقاف تنشيط|أرشف|ارشف|أرشفة|ارشفة|تعطيل|archive|deactivate",
    "delete": r"حذف نهائي|حذف كلي|إزالة نهائية|ازالة نهائية|permanently delete|delete permanently",
    "clarify": r"احذف|أحذف|حذف|امسح|مسح|unlink|delete|remove",
}
_DESTRUCTIVE = re.compile(
    rf"^(?P<directive>{_REQUEST})(?:"
    + "|".join(f"(?P<{kind}>{words})" for kind, words in _ACTIONS.items())
    + r")\s+(?P<target>.+)$"
)
_TARGET_PREFIX = re.compile(
    r"^(?:(?:ل?لموظف(?:ة)?|الموظف(?:ة)?|القسم|الوظيفة|المتقدم|نوع الإجازة|المستخدم|الشركة|المنشأة|سجل|"
    r"(?:the )?(?:employee|department|job(?: position)?|applicant|leave type|user|company|record))\s+)"
)
_ID = re.compile(r"(?:(?:رقم|معرف|id)\s*[:#]?\s*)?(?P<id>[0-9٠-٩]+)")
_IMPERATIVE_ACTIONS = frozenset({
    "أرشف", "ارشف", "احذف", "أحذف", "امسح", "استرجع", "ارجع", "أرجع", "الغ ارشفة", "الغ أرشفة",
    "اعد تنشيط", "أعد تنشيط", "archive", "deactivate", "delete", "permanently delete",
    "delete permanently", "unlink", "remove", "unarchive", "reactivate", "restore",
})
_LABEL_WORD = r"[^\W\d_]+(?:[-’'][^\W\d_]+)*"
_LABEL = re.compile(rf"{_LABEL_WORD}(?: {_LABEL_WORD}){{0,2}}")
_QUOTED_LABEL = re.compile(r'(?:«[^»]+»|"[^"]+")')
CANONICAL_ACTION = {"archive": "أرشفة", "delete": "حذف نهائي", "unarchive": "استرجع"}


@dataclass(frozen=True)
class DestructiveRequest:
    kind: str
    subject: str
    target: str

    @property
    def record_id(self) -> int | None:
        matched = _ID.fullmatch(self.target)
        return int(matched["id"]) if matched else None


def has_read_only_constraint(text: str) -> bool:
    return bool(_READ_ONLY.search(normalized(text)))


def destructive_request(text: str) -> DestructiveRequest | None:
    if conflicting_operation(text) or has_read_only_constraint(text):
        return None
    match = _DESTRUCTIVE.fullmatch(normalized(text))
    if not match or re.search(r"[؟?؛;!.\n]", text.rstrip(" .!")):
        return None
    kind = next(kind for kind in _ACTIONS if match[kind])
    directive = bool(match["directive"]) or match[kind] in _IMPERATIVE_ACTIONS
    if kind == "clarify" and not directive:
        return None
    subject = match["target"]
    if re.search(
        r"\b(?:غير (?:مسموح|ممكن)|ممنوع|يتطلب|يحتاج|يعني|was|is (?:allowed|disabled|not)|requires|means)\b",
        subject,
    ):
        return None
    target = _TARGET_PREFIX.sub("", subject, count=1)
    if not target or re.match(r"^(?:كيف|هل|لماذا|إلى|الى|عن|سياسة|البيانات|عملية|معنى|ما|policy|how|why|what|whether|rules|procedure)\b", target):
        return None
    identifier = _ID.match(target)
    if identifier and identifier.end() != len(target):
        if target[identifier.end():].strip() not in {"نهائيا", "نهائيا من النظام", "permanently"}:
            return None
        target = target[:identifier.end()]
    if not directive and identifier is None:
        # A nominal heading needs a delimited target. Retain compact name-only
        # shorthand and qualified single-word labels used in the chat flow.
        if _QUOTED_LABEL.fullmatch(target):
            target = target[1:-1].strip()
        elif not _LABEL.fullmatch(target):
            return None
        elif subject != target and not subject.startswith("سجل ") and " " in target:
            return None
    if not target:
        return None
    return DestructiveRequest(kind, subject, target)


_CREATE_VERBS = r"أضف|اضف|أنشئ|انشئ|إنشاء|انشاء"
_WRITE_COMMAND = re.compile(
    rf"^(?P<directive>{_REQUEST})(?:(?P<update>عدل|تعديل|غير|تغيير|زيادة|رفع|انقل|نقل|تحديث)|"
    rf"(?P<create>{_CREATE_VERBS}))\s+(?P<parameters>.+)$"
)
_CREATE_HEAD = re.compile(rf"^{_REQUEST}(?:{_CREATE_VERBS})\s+")
_IMPERATIVE_WRITE = frozenset({"عدل", "غير", "انقل", "أضف", "اضف", "أنشئ", "انشئ"})
_ASSIGNMENT = re.compile(r"\S.*\s(?:إلى|الى|ليصبح|بمقدار)\s+\S.*")
_CLAUSE_BREAK = re.compile(r"\s*(?:[،,؛;]|\b(?:and|or|then|ثم|أو)\b)\s*|\s+[وف](?=\S)")


def write_preparation(text: str) -> str | None:
    if conflicting_operation(text) or has_read_only_constraint(text) or re.search(r"[?؟]", text):
        return None
    command = _WRITE_COMMAND.match(normalized(text))
    if command is None:
        return None
    kind = "update" if command["update"] else "create"
    if command["directive"] or command[kind] in _IMPERATIVE_WRITE:
        return kind
    if kind == "update" and _ASSIGNMENT.fullmatch(command["parameters"]):
        return kind
    return None


def creation_parameters(text: str) -> str:
    """Keep the user's spelling of values after a recognized creation directive."""
    query = text.strip()
    head = _CREATE_HEAD.match(query)
    return query[head.end():] if head else ""


def conflicting_operation(text: str) -> bool:
    query = normalized(text)
    if not (_DESTRUCTIVE.match(query) or _WRITE_COMMAND.match(query)):
        return False
    if _READ_ONLY.search(query):
        return True
    return any(_DESTRUCTIVE.match(part) or _WRITE_COMMAND.match(part)
               for part in _CLAUSE_BREAK.split(query)[1:])


@dataclass(frozen=True)
class CountMetric:
    model: str
    arabic_label: str
    english_label: str
    active_filter: bool | None = None

    @property
    def key(self) -> str:
        return f"{self.model}:inactive" if self.active_filter is False else self.model

    @property
    def domain(self) -> list:
        return [["active", "=", self.active_filter]] if self.active_filter is not None else []


@dataclass(frozen=True)
class CountRequest:
    metrics: tuple[CountMetric, ...]
    needs_company: bool
    unresolved: bool = False
    presentation: str | None = None


_COUNT_HEAD = re.compile(
    rf"^(?:(?:{_REQUEST_WORDS})\s+(?:عرض|حساب)\s+|"
    rf"{_REQUEST}(?:(?:(?:اعرض|أعرض|أعطني|أرني|اذكر|احسب|بين)(?:\s+لي)?|كم|ما(?: هو)?)\s+)?)"
    r"عدد\s+|^(?:how many|count(?: the number of)?|(?:show|give|list)(?: me)?(?: the)? (?:counts? (?:of|for)|number of))\s+"
)
_ACTIVE = r"(?:ال)?نشط(?:ون|ين)?|active"
_INACTIVE = r"غير (?:ال)?نشط(?:ون|ين)?|(?:ال)?(?:مؤرشف|معطل)(?:ون|ين)?|inactive|archived"
_EMPLOYEE = rf"(?:ال)?موظف(?:ون|ين)?(?:\s+(?:{_ACTIVE}|{_INACTIVE}))?|(?:(?:{_ACTIVE}|{_INACTIVE}) )?employees"
_METRICS = (
    (re.compile(_EMPLOYEE),
     CountMetric("hr.employee", "الموظفون النشطون", "Active employees")),
    (re.compile(r"(?:ال)?[أا]قسام(?:\s+الوظيفية)?|departments"),
     CountMetric("hr.department", "الأقسام", "Departments")),
    (re.compile(r"(?:ال)?(?:وظائف|مناصب(?: وظيفية)?|مسميات(?: وظيفية)?|مناصب الوظيفية|مسميات الوظيفية)|jobs|job (?:positions|titles)"),
     CountMetric("hr.job", "المناصب الوظيفية", "Job positions")),
)


def metric_from_count(model, domain, include_archived=False):
    """Match only the supported count shapes that can be rendered unambiguously."""
    metric = next((metric for _, metric in _METRICS if metric.model == model), None)
    if metric is None:
        return None
    if model == "hr.employee" and domain in ([["active", "=", True]], [["active", "=", False]]):
        active = domain[0][2]
        if type(active) is not bool:
            return None
        return (replace(metric, active_filter=True) if active else
                replace(metric, arabic_label="الموظفون غير النشطين", english_label="Inactive employees",
                        active_filter=False))
    return metric if not domain and not include_archived else None
_CURRENT_COMPANY = re.compile(
    r"\b(?:في|ضمن|لدى)\s+(?:المنشأة|الشركة)(?:\s+(?:الحالية|المحددة|المختارة))?\b|"
    r"\b(?:are\s+)?(?:in|for|within)\s+(?:the |this )?(?:(?:current|selected) )?company\b"
)
_TABLE_FORMAT = r"(?:في\s+جدول(?:\s+واضح)?|in a (?:clear )?table)"
_FORMAT_DIRECTIVE = (
    r"(?:(?:قدم|اعرض|لخص|رتب|نسق)(?:\s+(?:النتائج|ملخصا?(?:\s+للنتائج)?))?"
    r"|(?:present|summarize|show|put)(?:\s+(?:the results|them))?)"
)
_TABLE_CLAUSE = re.compile(rf"(?:{_FORMAT_DIRECTIVE}\s+)?{_TABLE_FORMAT}")
_INLINE_TABLE = re.compile(rf"\s+{_TABLE_FORMAT}$")


def _request_text(text: str) -> str:
    query = re.sub(_CONSTRAINT, " ", _RESTRICTION.sub(" , ", normalized(text))).strip(" ,،.;؛")
    return re.sub(r"^(?:then|and|ثم)\s+", "", query, count=1)


def count_intent(text: str) -> bool:
    query = _request_text(text)
    return _COUNT_HEAD.match(query) is not None and any(
        re.search(rf"\b(?:{pattern.pattern})\b", query) for pattern, _ in _METRICS
    )


def count_request(text: str) -> CountRequest | None:
    query = _request_text(text)
    head = _COUNT_HEAD.match(query)
    if not head:
        return None
    body = query[head.end():]
    needs_company = bool(_CURRENT_COMPANY.search(body))
    body = _CURRENT_COMPANY.sub("", body)
    body = re.sub(r"\b(?:الموجودة\s+)?في\s+(?:نظام\s+)?odoo\b|\bin odoo\b", "", body)
    parts = re.split(
        r"\s*(?:[،,.;؛]|\band\b|\bthen\b|\bثم\b)\s*|"
        r"\s+و(?=(?:عدد|ال|[أا]قسام|وظائف|مناصب|مسميات|اعرض|أحص|احسب))",
        body.strip(),
    )
    metrics = []
    unresolved = False
    presentation = None
    for part in parts:
        part = re.sub(r"^(?:also\s+|and\s+|و\s+|و(?=ال|عدد))+", "", part.strip())
        part = _COUNT_HEAD.sub("", part, count=1)
        if not part:
            continue
        if _TABLE_CLAUSE.fullmatch(part):
            presentation = "table"
            continue
        part, found = _INLINE_TABLE.subn("", part)
        if found:
            presentation = "table"
        metric_text = re.sub(r"^only\s+|\s+(?:only|فقط)$", "", part)
        metric = next((spec for pattern, spec in _METRICS if pattern.fullmatch(metric_text)), None)
        if metric is None:
            unresolved = True
            continue
        if metric.model == "hr.employee":
            if re.search(rf"\b(?:{_INACTIVE})\b", part):
                metric = replace(metric, arabic_label="الموظفون غير النشطين",
                                 english_label="Inactive employees", active_filter=False)
            elif re.search(rf"\b(?:{_ACTIVE})\b", part):
                metric = replace(metric, active_filter=True)
        prior = next((item for item in metrics if item.key == metric.key), None)
        if prior is None:
            metrics.append(metric)
        elif metric.active_filter is True and prior.active_filter is None:
            metrics[metrics.index(prior)] = metric
    return CountRequest(tuple(metrics), needs_company, unresolved, presentation) if metrics else None

