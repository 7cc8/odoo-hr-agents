"""Turn-local count receipts from the authorized Fahas RPC boundary."""

from contextvars import ContextVar
from dataclasses import dataclass
import json

from execution_control import check_execution, current_execution
from odoo_config_manager import current_odoo_scope
from seraj_session_manager import current_session_owner


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


@dataclass(frozen=True)
class CountTask:
    operation_id: str | None
    task_id: str
    chat_id: str
    model: str
    company_id: int | None
    domain: str
    context: str
    operation: str = "search_count"
    aggregation: str = "count"


@dataclass(frozen=True)
class CountReceipt:
    task: CountTask
    execution: object
    owner: str | None
    target: str | None
    company_id: int | None
    model: str
    operation: str
    aggregation: str
    domain: str
    context: str
    value: int


_collect: ContextVar[tuple[CountTask, list[CountReceipt]] | None] = ContextVar("count_receipts", default=None)


def _binding():
    scope = current_odoo_scope()
    return current_execution(), current_session_owner(), scope.target_identity if scope else None


def record_count(model, operation, company_id, domain, context, value):
    active = _collect.get()
    if active is not None:
        task, receipts = active
        receipts.append(CountReceipt(task, *_binding(), company_id, model, operation, "count",
                                     _encoded(domain), _encoded(context), value))


def count_task(operation_id, task_id, chat_id, model, company_id, domain, context):
    return CountTask(operation_id, task_id, chat_id, model, company_id, _encoded(domain), _encoded(context))


def validate_count(task, binding, receipts, result):
    """Return only the value attested for this invocation and its effective query."""
    if len(receipts) != 1 or not isinstance(result, dict):
        return None
    receipt = receipts[0]
    if not isinstance(receipt, CountReceipt) or receipt.task is not task:
        return None
    if (receipt.execution, receipt.owner, receipt.target) != binding:
        return None
    if (receipt.model, receipt.company_id, receipt.operation, receipt.aggregation, receipt.domain, receipt.context) != (
        task.model, task.company_id, task.operation, task.aggregation, task.domain, task.context
    ):
        return None
    value = result.get("count")
    try:
        if (type(value) is not int or value < 0 or type(receipt.value) is not int or value != receipt.value
                or result.get("model") != task.model or _encoded(result.get("company_id")) != _encoded(task.company_id)
                or _encoded(result.get("domain")) != task.domain or _encoded(result.get("context")) != task.context):
            return None
    except (TypeError, ValueError):
        return None
    return receipt.value


def invoke_count(task, invoke):
    check_execution()
    binding = _binding()
    receipts: list[CountReceipt] = []
    token = _collect.set((task, receipts))
    try:
        result = invoke()
        check_execution()
        return result, validate_count(task, binding, receipts, result)
    finally:
        _collect.reset(token)
