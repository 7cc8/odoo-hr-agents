"""
Chat & Multi-Agent Assistant Routes Router
==========================================
Handles unified conversational endpoints for Seraj and agent interaction,
thread management, and assistant discovery.
"""

import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from api.common import audit_log_access, browser_session_owner, verified_odoo_scope
from execution_control import ExecutionStopped, active_execution, await_execution, execution_scope
from odoo_config_manager import use_odoo_scope
from seraj_session_manager import SerajSessionManager, SessionAccessError, use_session_owner

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Chat & Assistants"])


async def owned_http_scope(request: Request, response: Response, connection_id: str = "default", company_id: Optional[int] = None):
    import asyncio

    owner = browser_session_owner(request, response)
    scope = await asyncio.to_thread(verified_odoo_scope, connection_id, company_id)
    with use_session_owner(owner), use_odoo_scope(scope):
        yield


def _owned_session(chat_id: str):
    session = SerajSessionManager.get_instance().find_session(chat_id)
    if session is None:
        raise HTTPException(404, "الجلسة غير متاحة.")
    return session


# ==================== SCHEMAS ====================

class DestructiveClarificationChoice(BaseModel):
    id: str
    action: Literal["archive", "delete"]


class SerajChatApiRequest(BaseModel):
    message: str
    chat_id: str = "web_default"
    operation_id: Optional[str] = None
    company_id: Optional[int] = None
    company_name: Optional[str] = None
    connection_id: Optional[str] = "default"
    user_name: Optional[str] = "المستخدم"
    clarification_choice: Optional[DestructiveClarificationChoice] = None


class ChatMessage(BaseModel):
    message: str
    thread_id: Optional[str] = None
    file_path: Optional[str] = None


# ==================== CONVERSATIONAL CHAT (SERAJ) ====================

@router.post("/api/seraj/chat")
async def post_seraj_chat_endpoint(payload: SerajChatApiRequest, request: Request, response: Response) -> Dict[str, Any]:
    """Run a Seraj turn in a verified browser and Odoo scope."""
    import asyncio
    from odoo_agent_tools import _get_repository
    from seraj_hr_context import contract_reference, policy_save_request

    owner = browser_session_owner(request, response)
    if not payload.chat_id or payload.chat_id == "web_default":
        payload = payload.model_copy(update={"chat_id": f"web_{uuid4().hex}"})
    manager = SerajSessionManager.get_instance()
    private_contract = bool(contract_reference(payload.message))
    policy_save = policy_save_request(payload.message) is not None
    scope = await asyncio.to_thread(verified_odoo_scope, payload.connection_id, payload.company_id)
    with use_session_owner(owner):
        existing = manager.find_session(payload.chat_id, check_target=False)

    if existing is not None and existing.connection_identity != scope.identity:
        raise HTTPException(404, "الجلسة غير متاحة.")
    if existing is not None and payload.company_id is None and existing.company_id is not None:
        scope = await asyncio.to_thread(verified_odoo_scope, scope.connection_id, existing.company_id)

    session_changed = False
    if scope.company_id is None and (private_contract or policy_save):
        with use_odoo_scope(scope):
            try:
                company = await asyncio.to_thread(lambda: _get_repository().get_default_company())
            except Exception as exc:
                raise HTTPException(403, "تعذر تحديد منشأة مصرّح بها لهذه العملية.") from exc
        scope = await asyncio.to_thread(verified_odoo_scope, scope.connection_id, company["id"])
        if existing is not None:
            # The previous transcript, memory and pending plan belong to the general session.
            payload = payload.model_copy(update={"chat_id": f"web_{uuid4().hex}"})
            session_changed = True
        payload = payload.model_copy(update={"company_name": company["name"]})
    payload = payload.model_copy(update={"company_id": scope.company_id, "connection_id": scope.connection_id})
    with use_session_owner(owner), use_odoo_scope(scope):
        try:
            manager.get_session(payload.chat_id)
        except SessionAccessError as exc:
            raise HTTPException(404, "الجلسة غير متاحة.") from exc
        result = await _scoped_seraj_chat(payload, request, private_contract)
        return {**result, "company_id": scope.company_id, "session_changed": session_changed}


async def _scoped_seraj_chat(
    payload: SerajChatApiRequest, request: Request, private_contract: bool,
) -> Dict[str, Any]:
    audit_log_access("/api/seraj/chat", request, {"chat_id": payload.chat_id, "op_id": payload.operation_id})
    import asyncio
    from agent_events_service import get_events_service
    from seraj_llm_service import SerajLLMService
    from seraj_session_manager import SerajSessionManager

    srv = get_events_service()
    import time, uuid

    # فصل خطوات كل رسالة عن الرسائل السابقة برقم عملية / دورة فريد ومستقل
    op_id = payload.operation_id
    if not op_id or srv.get_operation(op_id):
        op_id = f"op_{int(time.time())}_{uuid.uuid4().hex[:6]}"

    c_id = payload.company_id
    c_name = payload.company_name
    from api.common import _safe_operation_id
    from count_run import admit_web_run

    _safe_operation_id(op_id)
    run = None
    try:
        with execution_scope(op_id) as control:
            op_id = srv.start_operation(
                user_query=payload.message,
                operation_type="conversation",
                company_id=c_id,
                company_name=c_name,
                connection_id=payload.connection_id or "default",
                requester=payload.user_name or "المستخدم",
                chat_id=payload.chat_id,
                operation_id=op_id,
            )

            if c_id is not None and control.operation_id == op_id:
                run = admit_web_run(control, op_id, payload.chat_id, payload.message)
            seraj = SerajLLMService()
            try:
                reply = await await_execution(
                    control, seraj.chat_turn,
                    candidate_deadline=run.authority.expires_at if run is not None else None,
                    user_query=payload.message,
                    chat_id=payload.chat_id,
                    user_name=payload.user_name or "المستخدم",
                    connection_id=payload.connection_id,
                    company_id=c_id,
                    operation_id=op_id,
                    **({"allow_contract_pay": True} if private_contract else {}),
                    **({"clarification_choice": payload.clarification_choice.model_dump()}
                       if payload.clarification_choice is not None else {}),
                )
                session = SerajSessionManager.get_instance().get_session(payload.chat_id)
                if run is not None and run.required:
                    snapshot = run.finish()
                    control.check()
                    srv.record_count_outcome(snapshot)
                elif control.programmatic_read is not None:
                    control.finish()
                    srv.record_runtime_outcome(control.programmatic_read.finish())
                else:
                    control.finish()
                    approval_status = getattr(seraj, "last_approval_execution_status", None)
                    if approval_status in {"completed", "failed", "cancelled", "inconclusive"}:
                        srv.update_operation_status(op_id, approval_status)
                    elif getattr(seraj, "last_task_status", None):
                        srv.update_operation_status(op_id, seraj.last_task_status)
                    elif not session.pending_action and not session.pending_clarification:
                        srv.update_operation_status(op_id, "completed")
            except asyncio.CancelledError:
                stopped = control.stop("waiter_disconnected")
                if stopped is not None:
                    srv.stop_execution(op_id, stopped, count_run=run, program=control.programmatic_read)
                raise
            except ExecutionStopped as stopped:
                srv.stop_execution(op_id, stopped, count_run=run, program=control.programmatic_read)
                raise
    except ExecutionStopped as stopped:
        operation = srv.get_operation(op_id)
        status = operation["status"] if operation and operation.get("runtime_outcome") else stopped.status
        return {"status": status, "operation_id": op_id, "chat_id": payload.chat_id,
                "response": str(stopped), "operation": operation}
    except SessionAccessError as exc:
        raise HTTPException(404, "الجلسة غير متاحة.") from exc
    except Exception as exc:
        if run is not None and run.required:
            srv.record_count_outcome(run.finish(failed=True))
            raise HTTPException(status_code=500, detail="تعذر إكمال الاستعلام المحدد النطاق.") from None
        srv.emit_event(
            operation_id=op_id,
            agent="seraj",
            event_type="error",
            status="failed",
            description_ar=f"واجه سراج خطأ أثناء المعالجة: {exc}",
            error=str(exc),
        )
        raise HTTPException(status_code=500, detail=f"تعذر معالجة الطلب: {exc}")

    op = srv.get_operation(op_id)

    from llm_config_manager import load_llm_config
    cfg = load_llm_config()
    prov_used = getattr(seraj, "last_provider_used", None)
    model_used = getattr(seraj, "last_model_used", None)
    prov_name = cfg.get("cloud", {}).get("provider", "Cloud") if prov_used == "cloud" else "Ollama"

    llm_meta = {
        "provider": prov_used,
        "model": model_used,
        "provider_name": prov_name,
        "mode": cfg.get("mode", "auto"),
        "fallback_reason": getattr(seraj, "last_cloud_error", None) if cfg["active_provider"] == "cloud" and prov_used != "cloud" else None,
    }

    if op:
        if session.pending_action:
            op["pending_action"] = session.pending_action
            op["plan"] = session.pending_action

    return {
        "status": "success",
        "operation_id": op_id,
        "chat_id": session.chat_id,
        "response": reply,
        "operation": op,
        "pending_action": session.pending_action,
        "pending_clarification": session.pending_clarification,
        "llm_meta": llm_meta,
        "reasoning_steps": getattr(seraj, "last_turn_reasoning_steps", []),
        "thinking_duration_sec": getattr(seraj, "last_turn_duration_sec", None),
        "timestamp": getattr(seraj, "last_turn_timestamp", None),
        "user_timestamp": getattr(seraj, "last_turn_user_timestamp", None),
    }


@router.post("/api/seraj/cancel/{operation_id}")
async def cancel_seraj_operation(operation_id: str, request: Request) -> Dict[str, Any]:
    """إلغاء عملية جارية بناءً على طلب المستخدم وإيقاف البث."""
    import asyncio

    audit_log_access(f"/api/seraj/cancel/{operation_id}", request, {"op_id": operation_id})
    from agent_events_service import get_events_service
    srv = get_events_service()
    op = srv.get_operation(operation_id)
    from api.common import require_operation_owner
    await asyncio.to_thread(require_operation_owner, request, op)

    return stop_conversation_execution(srv, op)


def stop_conversation_execution(events, operation):
    operation_id = operation["operation_id"]
    with active_execution(operation_id) as control:
        accepted = events.request_execution_cancel(operation_id, control)
    if accepted is None:
        raise HTTPException(409, "لا يوجد تنفيذ محلي قابل للإلغاء أو معاينة معلّقة لهذه العملية.")
    if accepted["status"] == "cancelled":
        with use_session_owner(operation.get("session_owner")):
            session = SerajSessionManager.get_instance().find_session(operation.get("chat_id"), check_target=False)
            if session and session.target_identity == operation.get("session_target") and session.turn_lock.acquire(blocking=False):
                try:
                    if (session.pending_action or {}).get("source_operation_id") == operation_id:
                        pending = session.pending_action
                        if pending and str(pending.get("plan_id", "")).startswith("plan_"):
                            from approval_plan_schema import ApprovalPlan, ApprovalPlanError
                            try:
                                stored = ApprovalPlan.load(pending["plan_id"])
                                stored.reject()
                                stored.save()
                            except ApprovalPlanError:
                                pass
                        session.clear_pending_action()
                finally:
                    session.turn_lock.release()
    return {"status": "success", "execution_status": accepted["status"],
            "operation_id": operation_id, "operation": events.get_operation(operation_id)}


# ==================== SESSIONS MANAGEMENT ====================

@router.get("/api/seraj/sessions", dependencies=[Depends(owned_http_scope)])
def get_seraj_sessions_endpoint(request: Request) -> Dict[str, Any]:
    """Returns the list of active chat sessions with titles and timestamps."""
    from seraj_session_manager import SerajSessionManager
    sessions = SerajSessionManager.get_instance().list_sessions()
    return {"status": "success", "sessions": sessions}


@router.get("/api/seraj/session/{chat_id}", dependencies=[Depends(owned_http_scope)])
def get_seraj_session_detail_endpoint(chat_id: str, request: Request) -> Dict[str, Any]:
    """Returns the full message history and metadata for a specific chat session."""
    from seraj_session_manager import SerajSessionManager
    s = _owned_session(chat_id)
    history = s.history
    return {
        "status": "success",
        "session": {
            "chat_id": s.chat_id,
            "title": s.title or (f"جلسة {s.chat_id[:8]}" if s.chat_id.startswith("web_") else s.chat_id),
            "created_at": s.created_at,
            "updated_at": s.updated_at,
            "history": history,
            "pending_action": s.pending_action,
            "pending_clarification": s.pending_clarification,
            "company_id": s.company_id,
            "company_name": s.company_name,
            "handoffs": getattr(s, "handoffs", []),
            "checkpoints": getattr(s, "checkpoints", []),
        }
    }


@router.delete("/api/seraj/session/{chat_id}", dependencies=[Depends(owned_http_scope)])
def delete_seraj_session_endpoint(chat_id: str, request: Request) -> Dict[str, Any]:
    """Deletes or resets a specific chat session."""
    from seraj_session_manager import SerajSessionManager
    if not SerajSessionManager.get_instance().reset_session(chat_id):
        raise HTTPException(404, "الجلسة غير متاحة.")
    from memory.manager import MemoryManager

    MemoryManager.get_instance().clear_working_memory(chat_id)
    return {"status": "success", "message": f"تم تصفير الجلسة {chat_id} بنجاح."}


@router.delete("/api/seraj/sessions", dependencies=[Depends(owned_http_scope)])
def clear_all_seraj_sessions_endpoint(request: Request) -> Dict[str, Any]:
    """Clears and deletes all stored chat sessions."""
    from seraj_session_manager import SerajSessionManager
    from memory.manager import MemoryManager

    sessions = SerajSessionManager.get_instance()
    memory = MemoryManager.get_instance()
    for session in sessions.list_sessions():
        sessions.reset_session(session["chat_id"])
        memory.clear_working_memory(session["chat_id"])
    return {"status": "success", "message": "تم حذف وتصفير كافة جلسات المحادثة بنجاح."}


# ==================== ASSISTANTS & DISCOVERY ====================

@router.post("/assistants/search")
@router.get("/assistants/search")
async def search_assistants_endpoint(request: Request) -> List[Dict[str, Any]]:
    """Returns the list of available assistants for UI clients."""
    return [
        {
            "assistant_id": "seraj",
            "graph_id": "seraj",
            "name": "سراج - منسق الموارد البشرية Odoo",
            "description": "منسق ومنظومة وكلاء إدارة الموارد البشرية Odoo (8 وكلاء معتمدين)",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "metadata": {
                "agents": ["seraj", "fahas", "mudaqqiq", "katib", "mowafaq", "hares", "musleh", "sijil"]
            }
        }
    ]


@router.get("/assistants/{assistant_id}")
async def get_assistant_detail_endpoint(assistant_id: str, request: Request) -> Dict[str, Any]:
    """Returns details for a specific assistant."""
    return {
        "assistant_id": assistant_id,
        "graph_id": "seraj",
        "name": "سراج - منسق الموارد البشرية Odoo",
        "description": "منسق ومنظومة وكلاء إدارة الموارد البشرية Odoo",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "metadata": {}
    }


@router.post("/threads/search", dependencies=[Depends(owned_http_scope)])
@router.get("/threads/search", dependencies=[Depends(owned_http_scope)])
async def search_threads_endpoint(request: Request) -> List[Dict[str, Any]]:
    """Returns list of threads for conversational clients."""
    from seraj_session_manager import SerajSessionManager
    sessions = SerajSessionManager.get_instance().list_sessions()
    return [
        {
            "thread_id": s["chat_id"],
            "title": s["title"],
            "created_at": s["created_at"],
            "updated_at": s["updated_at"],
            "metadata": {"message_count": s["message_count"]},
        }
        for s in sessions
    ]


# ==================== STANDALONE CHAT ENDPOINT ====================

@router.post("/api/chat", dependencies=[Depends(owned_http_scope)])
async def chat_endpoint(req: ChatMessage, request: Request) -> Dict[str, Any]:
    """
    نقطة نهاية المحادثة الموحدة مع دورة حياة تنفيذ الأدوات المنضبطة (Bounded Tool Execution Loop).
    تستعلم أدوات Odoo الحية وتسجل العمليات في سجل الأدوات مع مسار تراجعي ذكي (Fallback).
    """
    audit_log_access("/api/chat", request, {"message_length": len(req.message)})

    try:
        from agent_events_service import operation_state
        from agents.llm_provider import get_llm_provider
        from agents.tool_registry import ToolRegistry
        from memory.manager import MemoryManager
        from seraj_hr_context import tool_result_text

        from uuid import uuid4
        from odoo_config_manager import current_odoo_scope
        scope = current_odoo_scope()
        if scope is None or scope.connection_id != "default":
            raise HTTPException(403, "هذا المسار يستخدم اتصال Odoo الأساسي فقط.")
        thread_id = req.thread_id or f"thread_{uuid4().hex}"
        try:
            SerajSessionManager.get_instance().get_session(thread_id)
        except SessionAccessError as exc:
            raise HTTPException(404, "الجلسة غير متاحة.") from exc
        working_mem = MemoryManager.get_instance().get_working_memory(thread_id)

        provider = get_llm_provider()
        tools_schema = ToolRegistry.get_instance().get_tools_schema("seraj")

        messages = [
            {
                "role": "system",
                "content": "أنت سراج، المساعد والمنسق الذكي لإدارة الموارد البشرية في Odoo. "
                           "ساعد المستخدم في الاستفسارات والعمليات حول الموظفين، الأقسام، الشركات، واللوائح بدقة وموثوقية."
            }
        ]

        # تحميل الرسائل السابقة من الذاكرة العاملة المرتبطة بـ thread_id
        for prev_msg in working_mem.recent_messages:
            role = prev_msg.get("role")
            content = prev_msg.get("content")
            if role in ("user", "assistant") and content:
                messages.append({"role": role, "content": content})

        # إضافة رسالة المستخدم الحالية للجلسة وللذاكرة العاملة
        messages.append({
            "role": "user",
            "content": req.message
        })
        working_mem.add_message("user", req.message)

        import asyncio
        from agent_runtime import AgentSpec, ToolOutcome, run_agent
        from seraj_hr_context import guard_user_answer

        last_result = None
        actual_provider = provider.provider

        def call_model(history, schemas):
            nonlocal actual_provider
            reply = provider.call(messages=history, tools=schemas or None, temperature=0.7)
            if isinstance(reply, dict):
                actual_provider = reply.get("provider", actual_provider)
            return reply

        def run_tool(name, args):
            nonlocal last_result
            from agents.tool_registry import TOOL_ERROR_MESSAGES, tool_failure, tool_result_status

            try:
                value = ToolRegistry.get_instance().execute_tool(
                    name, "seraj", args, read_only=True, trusted_scope={"connection_id": "default"},
                )
                status = tool_result_status(name, value)
            except ExecutionStopped:
                raise
            except Exception as exc:
                status, message = tool_failure(exc)
                return ToolOutcome(tool_result_text({"status": status, "message": message}), error=message)
            if status in {"success", "empty_result"}:
                last_result = value
                return ToolOutcome(tool_result_text({"status": status, "result": value}))
            message = TOOL_ERROR_MESSAGES[status]
            return ToolOutcome(tool_result_text({"status": status, "message": message}), error=message)

        with execution_scope() as control:
            try:
                run = await await_execution(
                    control, run_agent, spec=AgentSpec("seraj", tools_schema, max_turns=4),
                    messages=messages, call_llm=call_model, execute_tool=run_tool,
                    final_guard=lambda content, error: guard_user_answer(content, req.message, last_result, error),
                )
                control.finish()
            except asyncio.CancelledError:
                control.stop("waiter_disconnected")
                raise
        final_content = run.answer

        if not final_content:
            raise HTTPException(status_code=503, detail="تعذّر الحصول على رد من النموذج لهذه الرسالة.")

        # حفظ رد المساعد النهائي في الذاكرة العاملة المرتبطة بـ thread_id
        if final_content:
            working_mem.add_message("assistant", final_content)

        return {
            "status": "success",
            "thread_id": thread_id,
            "response": {
                "content": final_content,
                "provider": actual_provider
            },
            "current_agent": "seraj",
            "operation_state": operation_state({}),
        }

    except ExecutionStopped as stopped:
        raise HTTPException(status_code=503, detail=str(stopped)) from stopped
    except HTTPException:
        raise
    except Exception:
        logger.exception("Legacy chat failed")
        raise HTTPException(status_code=500, detail="تعذّر إكمال المحادثة.") from None


# Alias للتوافق الخلفي مع أي مستدعٍ قديم لـ chat_endpoint (يعمل عبر Vanilla Agentic AI دون LangGraph)
chat_with_langgraph = chat_endpoint


@router.get("/api/chat/threads", dependencies=[Depends(owned_http_scope)])
async def list_chat_threads(request: Request) -> List[Dict[str, Any]]:
    """List all active chat threads."""
    audit_log_access("/api/chat/threads", request)
    return []


@router.get("/api/chat/threads/{thread_id}/history", dependencies=[Depends(owned_http_scope)])
async def get_thread_history(thread_id: str, request: Request) -> Dict[str, Any]:
    """Get message history for a specific thread."""
    audit_log_access(f"/api/chat/threads/{thread_id}/history", request)
    try:
        from memory.manager import MemoryManager
        _owned_session(thread_id)
        working_mem = MemoryManager.get_instance().get_working_memory(thread_id)
        return {"thread_id": thread_id, "messages": working_mem.recent_messages}
    except HTTPException:
        raise
    except Exception:
        return {"thread_id": thread_id, "messages": []}


# ==================== MEMORY MANAGEMENT ====================

class MemoryItemRequest(BaseModel):
    content: str
    key: Optional[str] = ""
    category: Optional[str] = "general"
    importance: Optional[int] = 3


class MemoryItemUpdateRequest(BaseModel):
    content: Optional[str] = None
    key: Optional[str] = None
    category: Optional[str] = None
    importance: Optional[int] = None


@router.get("/api/memory/items", dependencies=[Depends(owned_http_scope)])
def get_memory_items(category: Optional[str] = None, request: Request = None) -> Dict[str, Any]:
    """استرجاع كافة عناصر الذاكرة طويلة المدى والكيانات النشطة للجلسات."""
    if request:
        audit_log_access("/api/memory/items", request)
    from memory.manager import MemoryManager
    from seraj_session_manager import SerajSessionManager
    mgr = MemoryManager.get_instance()
    facts = mgr.get_long_term_facts(category=category)
    from odoo_config_manager import current_odoo_scope
    from seraj_hr_context import recall_company_policies

    scope = current_odoo_scope()
    if scope is not None and scope.company_id is not None:
        for policy in recall_company_policies(connection_id=scope.connection_id, company_id=scope.company_id):
            if category is None or policy.get("category") == category:
                facts.append({**policy, "key": policy["key"].split(":", 2)[-1], "read_only": True})
    stats = mgr.get_memory_stats()

    active_sessions = SerajSessionManager.get_instance().list_sessions()
    recent_active_entities = {}
    for s_info in active_sessions[:5]:
        s = SerajSessionManager.get_instance().find_session(s_info["chat_id"])
        if s and s.active_entities:
            recent_active_entities[s_info["chat_id"]] = {
                "title": s_info["title"],
                "entities": s.active_entities,
                "summary": s.get_context_summary(),
            }

    return {
        "status": "success",
        "facts": facts,
        "active_entities_by_session": recent_active_entities,
        "stats": {key: value for key, value in stats.items() if key != "storage_dir"},
    }


@router.get("/api/memory/episodes", dependencies=[Depends(owned_http_scope)])
def get_memory_episodes(
    limit: int = 50,
    offset: int = 0,
    q: Optional[str] = None,
    request: Request = None,
) -> Dict[str, Any]:
    """استرجاع سجل حلقات الذاكرة من SQLite مع دعم البحث والتصفح."""
    if request:
        audit_log_access("/api/memory/episodes", request)
    from memory.manager import MemoryManager
    mgr = MemoryManager.get_instance()
    res = mgr.get_episodes_list(limit=limit, offset=offset, q=q)
    return {
        "status": "success",
        "items": res.get("items", []),
        "total": res.get("total", 0),
        "limit": limit,
        "offset": offset,
    }


@router.post("/api/memory/items", dependencies=[Depends(owned_http_scope)])
def create_memory_item(payload: MemoryItemRequest, request: Request) -> Dict[str, Any]:
    """إضافة حقيقة جديدة إلى الذاكرة طويلة المدى لسراج والوكلاء."""
    audit_log_access("/api/memory/items", request, {"action": "create", "key": payload.key})
    from memory.manager import MemoryManager
    mgr = MemoryManager.get_instance()
    item = mgr.save_long_term_fact(
        content=payload.content,
        key=payload.key or "",
        category=payload.category or "general",
        importance=payload.importance or 3,
    )
    return {"status": "success", "item": item}


@router.put("/api/memory/items/{item_id}", dependencies=[Depends(owned_http_scope)])
def update_memory_item(item_id: str, payload: MemoryItemUpdateRequest, request: Request) -> Dict[str, Any]:
    """تعديل حقيقة في الذاكرة طويلة المدى."""
    audit_log_access(f"/api/memory/items/{item_id}", request, {"action": "update", "id": item_id})
    from memory.manager import MemoryManager
    mgr = MemoryManager.get_instance()
    updated = mgr.update_long_term_fact(
        fact_id=item_id,
        updates=payload.model_dump(exclude_unset=True),
    )
    if not updated:
        raise HTTPException(status_code=404, detail="عنصر الذاكرة غير موجود")
    return {"status": "success", "item": updated}


@router.delete("/api/memory/items/{item_id}", dependencies=[Depends(owned_http_scope)])
def delete_memory_item(item_id: str, request: Request) -> Dict[str, Any]:
    """حذف حقيقة محددة من الذاكرة طويلة المدى."""
    audit_log_access(f"/api/memory/items/{item_id}", request, {"action": "delete", "id": item_id})
    from memory.manager import MemoryManager
    mgr = MemoryManager.get_instance()
    ok = mgr.delete_long_term_fact(item_id)
    if not ok:
        raise HTTPException(status_code=404, detail="عنصر الذاكرة غير موجود")
    return {"status": "success", "deleted_id": item_id}


@router.delete("/api/memory/clear", dependencies=[Depends(owned_http_scope)])
def clear_memory_items(request: Request) -> Dict[str, Any]:
    """مسح كافة الحقائق المحفوظة في الذاكرة طويلة المدى."""
    audit_log_access("/api/memory/clear", request, {"action": "clear"})
    from memory.manager import MemoryManager
    mgr = MemoryManager.get_instance()
    count = mgr.clear_long_term_facts()
    return {"status": "success", "cleared_count": count}


@router.get("/api/telemetry/cost")
def get_cost_telemetry_endpoint(request: Request) -> Dict[str, Any]:
    """استرجاع إحصائيات استهلاك وتكاليف نماذج الذكاء الاصطناعي."""
    audit_log_access("/api/telemetry/cost", request, {"action": "read"})
    from agents.cost_auditor import CostAuditor
    return CostAuditor.get_instance().get_cost_summary()
