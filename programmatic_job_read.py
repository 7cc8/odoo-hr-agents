"""Versioned finite composition over the existing company-scoped bounded reader."""
from dataclasses import dataclass, field
from datetime import date
import re
from urllib.parse import urlsplit
from uuid import uuid4

from count_run import Outcome
from execution_control import ExecutionStopped, current_execution
from llm_config_manager import load_llm_config, programmatic_settings_boundary
from odoo_config_manager import current_odoo_scope

PROGRAM = "read_job_pages"
COMPOSE = "compose_hr_reads"
PROGRAMS = frozenset({PROGRAM, COMPOSE})
PAGE_RESOURCES = {"job_page": ("hr.job", "name"), "benefit_page": ("hr.end.service.benefit", "date")}
SUM = "sum_rows"
MAX_STEPS = 3
MAX_READS = 2
MAX_REFS = 2
READ = "read_bounded_records"
MAX_PROPOSAL_CHARS = 2048
MAX_RPC = 12

PROGRAM_SCHEMA = {"type": "function", "function": {
    "name": PROGRAM,
    "description": (
        "Optional company-scoped job list for up to two serial pages. Use only when the request needs a job list "
        "and another page may help. Set steps to [{\"after_id\":0},{\"after_id\":{\"step\":1,\"field\":\"next_after_id\"}}]. "
        "The second step is only read if the first has a verified continuation. Use ordinary tools for other objectives."
    ),
    "parameters": {"type": "object", "additionalProperties": False,
        "required": ["version", "page_size", "steps"],
        "properties": {
            "version": {"type": "integer", "enum": [1]},
            "page_size": {"type": "integer", "minimum": 1, "maximum": 10},
            "steps": {"type": "array", "minItems": 2, "maxItems": 2, "items": {
                "type": "object", "required": ["after_id"], "additionalProperties": False,
                "properties": {"after_id": {"anyOf": [
                    {"type": "integer", "enum": [0]},
                    {"type": "object", "required": ["step", "field"], "additionalProperties": False,
                     "properties": {"step": {"type": "integer", "enum": [1]},
                                    "field": {"type": "string", "enum": ["next_after_id"]}}},
                ]}},
            }},
        }},
}}


def closed(properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


_STEP_ID = {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,15}$"}
_REF = closed({"step": _STEP_ID, "field": {"enum": ["next_after_id", "row_count"]}})
_PAGE_ARGS = closed({"limit": {"type": "integer", "minimum": 1, "maximum": 10},
                     "after_id": {"anyOf": [{"type": "integer", "enum": [0]}, _REF]}})
_SUM_ARGS = closed({"left": _REF, "right": _REF})
COMPOSE_SCHEMA = {"type": "function", "function": {
    "name": COMPOSE,
    "description": (
        "Optional finite read composition for the selected company. Use job_page or benefit_page with limit and after_id. "
        "Start at zero or use an earlier same-capability next_after_id reference. Sum rows only from two complete, "
        "different resource first pages via row_count. Select outputs by step and field. Standard tools remain available."
    ),
    "parameters": closed({
        "version": {"type": "integer", "enum": [2]},
        "steps": {"type": "array", "minItems": 1, "maxItems": MAX_STEPS, "items": {
            "anyOf": [closed({"id": _STEP_ID, "capability": {"enum": list(PAGE_RESOURCES)}, "arguments": _PAGE_ARGS}),
                      closed({"id": _STEP_ID, "capability": {"enum": [SUM]}, "arguments": _SUM_ARGS})]}},
        "outputs": {"type": "array", "minItems": 1, "maxItems": MAX_STEPS, "items":
                    closed({"step": _STEP_ID, "field": {"enum": ["records", "row_count", "total"]}})}
    }),
}}


@dataclass(frozen=True)
class Ref:
    step: str
    field: str


@dataclass(frozen=True)
class Step:
    key: str
    capability: str
    arguments: tuple


def _reference(value, field, previous):
    if (type(value) is not dict or value.keys() != {"step", "field"}
            or type(value["step"]) is not str or value["field"] != field):
        raise ProgramRejected("invalid_reference")
    source = previous.get(value["step"])
    if source is None or source.capability not in PAGE_RESOURCES:
        raise ProgramRejected("invalid_reference")
    return Ref(source.key, field), source


def compose_plan(args):
    from agents.tool_registry import STRICT_TOOL_VALIDATOR

    if not STRICT_TOOL_VALIDATOR(COMPOSE_SCHEMA["function"]["parameters"]).is_valid(args):
        raise ProgramRejected("invalid_arguments")
    previous = {}
    references = reads = 0
    for entry in args["steps"]:
        key, capability, values = entry["id"], entry["capability"], entry["arguments"]
        if re.fullmatch(r"[a-z][a-z0-9_]{0,15}", key) is None:
            raise ProgramRejected("invalid_step")
        if key in previous:
            raise ProgramRejected("duplicate_step")
        if capability in PAGE_RESOURCES:
            reads += 1
            after = values["after_id"]
            if type(after) is dict:
                references += 1
                after, source = _reference(after, "next_after_id", previous)
                if source.capability != capability:
                    raise ProgramRejected("cursor_scope_mismatch")
            operands = (values["limit"], after)
        else:
            left, left_step = _reference(values["left"], "row_count", previous)
            right, right_step = _reference(values["right"], "row_count", previous)
            references += 2
            if left_step.capability == right_step.capability or any(step.arguments[1] != 0 for step in (left_step, right_step)):
                raise ProgramRejected("incompatible_operands")
            operands = (left, right)
        previous[key] = Step(key, capability, operands)
    if reads > MAX_READS or references > MAX_REFS:
        raise ProgramRejected("budget_exhausted")
    outputs = []
    for item in args["outputs"]:
        step = previous.get(item["step"])
        if step is None or item["field"] not in ({"total"} if step.capability == SUM else {"records", "row_count"}):
            raise ProgramRejected("invalid_projection")
        output = (step.key, item["field"])
        if output in outputs:
            raise ProgramRejected("duplicate_projection")
        outputs.append(output)
    if len({key for key, _ in outputs}) != len(outputs):
        raise ProgramRejected("duplicate_projection")
    required = {key for key, _ in outputs}
    for step in reversed(tuple(previous.values())):
        if step.key in required:
            required.update(arg.step for arg in step.arguments if isinstance(arg, Ref))
    if required != set(previous):
        raise ProgramRejected("unused_step")
    return tuple(previous.values()), tuple(outputs), reads


def job_listing(objective):
    """Admit only a standalone listing whose deliverable the broker can verify."""
    return re.fullmatch(
        r"(?:list|show) (?:the )?(?:selected company's |company )?job(?:s| records| titles)(?: (?:in|for) the selected company)?[.!]?"
        r"|(?:اعرض|أعرض|أظهر|اظهر) (?:قائمة )?(?:الوظائف|المسميات الوظيفية)(?: في المنشأة المحددة| للمنشأة المحددة)?[.؟!]?",
        " ".join(objective.strip().split()), re.IGNORECASE,
    ) is not None


def standalone_program_objective(objective):
    """Opt in only when the complete request describes a supported read deliverable."""
    if job_listing(objective):
        return True
    text = " ".join(objective.split())
    return re.fullmatch(
        r"(?:list|show|read) (?:the )?(?:selected company's |company )?end-of-service (?:dates|records)"
        r"(?: (?:in|for) the selected company)?[.!]?"
        r"|(?:compare|combine|total) (?:verified )?(?:job and end-of-service|end-of-service and job)"
        r" (?:records|record observations|record totals)(?: (?:in|for) the selected company)?[.!]?"
        r"|(?:اعرض|أعرض|أظهر|اظهر) (?:قائمة )?(?:تواريخ|سجلات) مكافآت نهاية الخدمة"
        r"(?: في المنشأة المحددة| للمنشأة المحددة)?[.؟!]?"
        r"|(?:قارن|اجمع) (?:سجلات )?الوظائف ومكافآت نهاية الخدمة(?: في المنشأة المحددة)?[.؟!]?",
        text, re.IGNORECASE,
    ) is not None


def profile(config):
    """Only the offline-qualified local transport shape is eligible."""
    if (config.get("programmatic_tools_enabled") is not True
            or config.get("mode") != "manual" or config.get("active_provider") != "local"):
        return None
    revision = config.get("programmatic_tools_revision")
    local = config.get("local")
    if (not isinstance(revision, str) or len(revision) != 32 or not isinstance(local, dict)
            or local.get("provider") != "ollama" or not isinstance(local.get("base_url"), str)
            or local.get("model") != "qwen3.5:9b"):
        return None
    try:
        target = urlsplit(local["base_url"])
        if (target.scheme != "http" or target.hostname not in {"127.0.0.1", "localhost", "::1"}
                or target.username or target.password or target.query or target.fragment
                or target.path.rstrip("/") != "/v1"):
            return None
        if not target.port:
            return None
    except (AttributeError, TypeError, ValueError):
        return None
    return revision, local["base_url"], local["model"]


def offer(operation_id, chat_id, connection, company, model_name):
    control = current_execution()
    run = control.count_run if control is not None else None
    scope = current_odoo_scope()
    if (run is None or run.programmatic_profile is None or run.required or control.programmatic_read is not None or run.run_id != operation_id
            or run.authority.session != chat_id or scope is None or scope.connection_id != connection
            or scope.company_id != company or control.collaboration is not None
            or control.fahas_inspection is not None or control.scoped_effect_finish is not None):
        return None
    run.validate(run.authority)
    chosen = profile(load_llm_config())
    return chosen if chosen and chosen == run.programmatic_profile and chosen[2] == model_name else None


class ProgramRejected(ValueError):
    """Fixed application-owned disposition for a declined program."""


def validate(args):
    if type(args) is not dict or args.keys() != {"version", "page_size", "steps"}:
        raise ProgramRejected("invalid_arguments")
    version, size, steps = args["version"], args["page_size"], args["steps"]
    if (type(version) is not int or version != 1 or type(size) is not int or not 1 <= size <= 10
            or type(steps) is not list or len(steps) != 2):
        raise ProgramRejected("invalid_arguments")
    first, second = steps
    if (type(first) is not dict or first.keys() != {"after_id"} or type(first["after_id"]) is not int
            or first["after_id"] != 0 or type(second) is not dict or second.keys() != {"after_id"}):
        raise ProgramRejected("invalid_cursor_reference")
    ref = second["after_id"]
    if (type(ref) is not dict or ref.keys() != {"step", "field"} or type(ref["step"]) is not int
            or ref["step"] != 1 or type(ref["field"]) is not str or ref["field"] != "next_after_id"):
        raise ProgramRejected("invalid_cursor_reference")
    return size


@dataclass(frozen=True)
class Page:
    evidence_ref: str
    step: int
    source_ref: str | None
    records: tuple[tuple[int, str | bool], ...] = field(repr=False)
    cursor: int | None
    truncated: bool
    capability: str = "job_page"
    evidence_inputs: tuple[str, ...] = ()
    total: int | None = None
    key: str = ""
    first_page: bool = True


@dataclass
class ProgramRun:
    root: object = field(repr=False)
    profile_ref: tuple = field(repr=False)
    invocation_id: str
    steps: tuple[Step, ...]
    outputs: tuple[tuple[str, str], ...]
    legacy: bool = False
    pages: list[Page] = field(default_factory=list, repr=False)
    status: str = "failed"
    reason: str = "unavailable"
    started_steps: int = 0
    sealed: Outcome | None = None

    def check(self):
        self.root.control.check()
        if self.sealed is not None:
            raise ProgramRejected("closed")
        self.root.validate(self.root.authority)
        current_profile = profile(load_llm_config())
        self.root.control.check()
        if current_profile != self.profile_ref:
            raise ProgramRejected("disabled_or_profile_changed")

    def before_rpc(self):
        self.check()
        if self.root.control.odoo_rpc_calls >= MAX_RPC:
            raise ProgramRejected("budget_exhausted")

    def page(self, raw, step, limit, after):
        model, label_field = PAGE_RESOURCES[step.capability]
        if type(raw) is not dict or raw.get("model") != model or type(raw.get("truncated_fields")) is not bool:
            raise ProgramRejected("unavailable_evidence")
        rows, cursor = raw.get("records"), raw.get("next_after_id")
        if type(rows) is not list or len(rows) > limit:
            raise ProgramRejected("unavailable_evidence")
        records = []
        previous = after
        for row in rows:
            if (type(row) is not dict or row.keys() != {"id", label_field} or type(row["id"]) is not int
                    or not previous < row["id"] <= 2**31 - 1):
                raise ProgramRejected("unavailable_evidence")
            label = row[label_field]
            if label is not False and (type(label) is not str or len(label) > 200):
                raise ProgramRejected("unavailable_evidence")
            if label is not False and label_field == "date":
                try:
                    canonical = date.fromisoformat(label).isoformat()
                except ValueError:
                    raise ProgramRejected("unavailable_evidence") from None
                if canonical != label:
                    raise ProgramRejected("unavailable_evidence")
            previous = row["id"]
            records.append((previous, label))
        if cursor is not None and (type(cursor) is not int or len(records) != limit or cursor != previous):
            raise ProgramRejected("unavailable_evidence")
        sources = (self.observation(step.arguments[1]).evidence_ref,) if isinstance(step.arguments[1], Ref) else ()
        return Page(uuid4().hex, len(self.pages)+1, sources[0] if sources else None, tuple(records), cursor,
                    raw["truncated_fields"], step.capability, sources, key=step.key, first_page=after == 0)

    def observation(self, ref):
        for page in self.pages:
            if page.key == ref.step:
                return page
        raise ProgramRejected("missing_reference")

    def resolve(self, arg):
        if not isinstance(arg, Ref):
            return arg
        result = self.observation(arg)
        if arg.field == "next_after_id":
            return result.cursor
        if not result.first_page or result.cursor is not None:
            raise ProgramRejected("incomplete_source")
        return len(result.records)

    def execute(self, event):
        from agents.tool_registry import ToolRegistry, tool_failure, tool_result_status
        from odoo_agent_tools import read_bounded_records

        try:
            registry = ToolRegistry.get_instance()
            for step in self.steps:
                self.check()
                args = tuple(self.resolve(arg) for arg in step.arguments)
                if step.capability == SUM:
                    if any(type(n) is not int or not 0 <= n <= 10 for n in args):
                        raise ProgramRejected("invalid_quantity")
                    self.check()
                    self.started_steps += 1
                    sources = tuple(self.observation(arg).evidence_ref for arg in step.arguments)
                    observation = Page(uuid4().hex, len(self.pages)+1, None, (), None, False,
                                       SUM, sources, sum(args), key=step.key)
                else:
                    limit, after = args
                    if after is None:
                        if self.legacy:
                            break
                        raise ProgramRejected("missing_cursor")
                    if type(after) is not int or not 0 <= after <= 2**31 - 1:
                        raise ProgramRejected("invalid_cursor")
                    tool = registry.get_tool(READ)
                    if tool is None or tool.function is not read_bounded_records or not tool.is_read_only or tool.requires_approval:
                        raise ProgramRejected("unsupported_tool")
                    model, field = PAGE_RESOURCES[step.capability]
                    before = self.root.control.odoo_rpc_calls
                    self.check()
                    self.started_steps += 1
                    raw = registry.execute_tool(READ, "seraj",
                        {"model":model,"fields":["id",field],"limit":limit,"after_id":after}, read_only=True)
                    self.check()
                    status = tool_result_status(READ, raw)
                    if status not in {"success", "empty_result"} or self.root.control.odoo_rpc_calls == before:
                        raise ProgramRejected(status if status not in {"success", "empty_result"} else "unavailable_evidence")
                    observation = self.page(raw, step, limit, after)

                with self.root.control.condition, programmatic_settings_boundary():
                    self.check()
                    self.pages.append(observation)
                event("programmatic_step", "in_progress", outcome="derived" if step.capability == SUM else "verified",
                      tool=SUM if step.capability == SUM else READ, task_id=step.key, attempt=self.started_steps,
                      evidence_refs=[observation.evidence_ref], retained_evidence_refs=list(observation.evidence_inputs))
            self.check()
            last_pages = {p.capability: p for p in self.pages if p.capability in PAGE_RESOURCES}
            partial = any(p.cursor is not None for p in last_pages.values())
            partial |= any(p.truncated and (self.legacy or (p.key, "records") in self.outputs) for p in self.pages)
            self.status, self.reason = ("partial", "bounded_scan") if partial else ("completed", "fulfilled_program")
        except ExecutionStopped:
            raise
        except (ProgramRejected, PermissionError) as exc:
            self.reason = str(exc) if isinstance(exc, ProgramRejected) else "permission_denied"
            self.status = "partial" if self.pages else ("denied" if self.reason == "permission_denied" else "failed")
        except Exception as exc:
            self.reason = tool_failure(exc)[0]
            self.status = "partial" if self.pages else ("denied" if self.reason == "permission_denied" else "failed")
        finally:
            event("programmatic_disposition", "in_progress", outcome=self.reason,
                  tool_call_count=self.started_steps, rpc_count=self.root.control.odoo_rpc_calls)

    def finish(self, stopped=None):
        with self.root.control.condition, programmatic_settings_boundary():
            if self.sealed is None:
                status = self.status
                if stopped is None and status == "completed" and profile(load_llm_config()) != self.profile_ref:
                    status = "partial" if self.pages else "failed"
                if not self.legacy and status == "completed":
                    # The program proves projections, not completeness of an arbitrary conversation objective.
                    status = "partial"
                if stopped is not None:
                    status = "timed_out" if stopped.reason == "timeout" else "cancelled"
                verified = len(self.pages)
                missing = int(status != "completed")
                if not self.legacy:
                    accepted = {p.key:p for p in self.pages}
                    verified = sum(key in accepted and (name != "records" or not accepted[key].truncated)
                                   for key, name in self.outputs)
                    missing += len(self.outputs) - verified
                self.sealed = Outcome(self.root.run_id, status, verified, missing,
                                      evidence_refs=tuple(p.evidence_ref for p in self.pages))
            return self.sealed

    def answer(self, arabic):
        try:
            self.check()
        except ProgramRejected:
            self.status = "partial" if self.pages else "failed"
            self.reason = "disabled_or_profile_changed"
        if not self.pages:
            return "تعذّر التحقق من قائمة الوظائف." if arabic else "The job list could not be verified."
        if not self.legacy:
            heading = "نتائج البرنامج المتحقق منها:" if arabic else "Verified program results:"
            lines = []
            projections = dict(self.outputs)
            for page in self.pages:
                field = projections.get(page.key)
                if field == "total":
                    lines.append(f"- {page.key}: {page.total}")
                elif field == "row_count":
                    label = "سجلات الصفحة" if arabic else "rows on the verified page"
                    lines.append(f"- {page.key}: {len(page.records)} ({label})")
                elif field == "records":
                    lines.extend(f"- {page.key} · {identifier} · {_label(name)}" for identifier,name in page.records)
                    if not page.records:
                        lines.append(f"- {page.key}: 0")
            notice = "لم يُؤكّد اكتمال الطلب بالكامل." if arabic else "The complete conversation objective was not verified."
            if not lines:
                return "لم تُتحقق النتائج المطلوبة للبرنامج." if arabic else "No requested program output was verified."
            return "\n".join([heading, *lines, notice])
        records = []
        for page in self.pages:
            for identifier, name in page.records:
                label = _label(name)
                records.append(f"- {identifier} · {label}")
        if not records and self.status == "completed":
            return "لا توجد وظائف في المنشأة المحددة." if arabic else "No jobs were found for the selected company."
        title = ("الوظائف المتحقّق منها:" if arabic else "Verified jobs:") if self.status == "completed" else (
            "قائمة جزئية بالوظائف المتحقّق منها:" if arabic else "Partial list of verified jobs:")
        return "\n".join([title, *records])


def _label(value):
    return re.sub(r'([\\<>\x60*_{}\[\]()#+!|])', r'\\\1', value) if value is not False else "—"


def admit(args, offered, name=PROGRAM):
    control = current_execution()
    if not offered or control is None or control.count_run is None:
        raise ProgramRejected("disabled_or_unsupported")
    legacy = name == PROGRAM
    if legacy:
        size = validate(args)
        steps = (Step("first", "job_page", (size, 0)),
                 Step("second", "job_page", (size, Ref("first", "next_after_id"))))
        outputs = ()
        reads = 2
    elif name == COMPOSE:
        steps, outputs, reads = compose_plan(args)
    else:
        raise ProgramRejected("unsupported_tool")
    root = control.count_run
    with control.condition, programmatic_settings_boundary():
        control.check()
        if control.programmatic_read is not None:
            raise ProgramRejected("duplicate_program")
        if (root.required or root.programmatic_profile != offered or READ not in root.authority.operations
                or control.collaboration is not None or control.fahas_inspection is not None
                or control.scoped_effect_finish is not None):
            raise ProgramRejected("permission_denied")
        root.validate(root.authority)
        if profile(load_llm_config()) != offered:
            raise ProgramRejected("disabled_or_profile_changed")
        if (control.odoo_rpc_calls >= MAX_RPC
                or (not legacy and control.odoo_rpc_calls + 6 * reads > MAX_RPC)):
            raise ProgramRejected("budget_exhausted")
        if legacy and not root.programmatic_legacy_listing:
            raise ProgramRejected("unsupported_objective")
        control.set_run_deadline(root.authority.expires_at)
        control.check()
        program = ProgramRun(root, offered, uuid4().hex, steps, outputs, legacy)
        control.programmatic_read = program
        return program

