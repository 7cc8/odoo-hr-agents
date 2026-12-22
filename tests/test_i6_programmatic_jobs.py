"""Offline I6 checks through the live-in-code Web authority, Seraj loop and Fahas reader."""

import io
import json
from time import monotonic, perf_counter
from uuid import uuid4
from xmlrpc.client import Fault

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import llm_config_manager as settings
from agent_events_service import get_events_service
from agents.tool_registry import ToolNotFound, ToolRegistry
from api.routers.audit import router as settings_router
from count_run import admit_web_run
from execution_control import ExecutionStopped, execution_scope
from odoo_config_manager import use_odoo_scope
from programmatic_job_read import PROGRAM, ProgramRejected, admit, job_listing, profile, validate
from seraj_llm_service import SerajLLMService
from seraj_session_manager import ConversationSession, use_session_owner
from tests.test_bounded_odoo_read import rpc, scope

OBJECTIVE = "List the selected company's job records."
OWNER = "web:synthetic-i6"
ARGS = {"version": 1, "page_size": 1, "steps": [{"after_id": 0}, {"after_id": {"step": 1, "field": "next_after_id"}}]}
READ = "read_bounded_records"


@pytest.fixture
def config(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setenv("LLM_MODEL", "qwen3.5:9b")
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("WRITE_API_TOKEN", "synthetic-i6-settings-token")
    return settings.CONFIG_PATH


def enable():
    return settings.save_llm_config({"mode": "manual", "active_provider": "local", "programmatic_tools_enabled": True})


def call(name, args):
    return {"tool_calls": [{"id": uuid4().hex, "function": {"name": name, "arguments": json.dumps(args)}}]}


def pages(rpc, *values):
    answers = iter(values)
    def read():
        result = next(answers)
        if isinstance(result, Exception):
            raise result
        if callable(result):
            return result()
        return result
    rpc.overrides["search_read"] = read


def row(identifier, label):
    return {"id": identifier, "name": label, "company_id": [7, "private company label"]}


def run(monkeypatch, replies, *, with_grant=True, after_admission=None, objective=OBJECTIVE):
    prompts = []
    responses = iter(replies)
    def fake_transport(request, timeout):
        assert request.full_url == "http://localhost:11434/v1/chat/completions"
        prompts.append(json.loads(request.data))
        reply = next(responses)
        return io.BytesIO(json.dumps({"choices": [{"message": reply}]}).encode())
    monkeypatch.setattr("urllib.request.urlopen", fake_transport)
    target = scope()
    run_id, session_id = "op_" + uuid4().hex, "web_" + uuid4().hex
    events = get_events_service()
    with execution_scope(run_id) as control, use_odoo_scope(target), use_session_owner(OWNER):
        session = ConversationSession(session_id, connection_id=target.connection_id, company_id=target.company_id)
        events.start_operation(objective, company_id=target.company_id, connection_id=target.connection_id,
                               chat_id=session_id, operation_id=run_id)
        if with_grant:
            admit_web_run(control, run_id, session_id, objective)
        if after_admission:
            after_admission(control)
        started = perf_counter()
        stopped = None
        try:
            answer = SerajLLMService()._run_tool_calling_loop("qwen3.5:9b", [{"role":"user","content":objective}],
                                                            session, objective, operation_id=run_id)
            control.finish()
            if control.programmatic_read:
                events.record_runtime_outcome(control.programmatic_read.finish())
        except ExecutionStopped as exc:
            answer = ""
            stopped = exc
            events.stop_execution(run_id, exc, program=control.programmatic_read)
        elapsed = (perf_counter() - started) * 1000
        operation = events.get_operation(run_id)
    return control, prompts, answer, operation, stopped, elapsed


def test_setting_auth_default_persistence_and_generation(config, monkeypatch, record_property):
    monkeypatch.setattr(settings, "check_local_health", lambda *a, **k: {"status": "fixture"})
    app = FastAPI()
    app.include_router(settings_router)
    client = TestClient(app)
    path = "/api/settings/llm"
    headers = {"X-API-Key": "synthetic-i6-settings-token"}
    assert client.get(path).json()["config"]["programmatic_tools_enabled"] is False
    enable_request = {"mode": "manual", "active_provider": "local", "programmatic_tools_enabled": True}
    assert client.post(path, json=enable_request).status_code == 401
    assert client.post(path, headers=headers, json={**enable_request, "programmatic_tools_enabled": "true"}).status_code == 422
    enabled = client.post(path, headers=headers, json=enable_request)
    assert enabled.json()["config"]["programmatic_tools_enabled"] is True
    revision = settings.load_llm_config()["programmatic_tools_revision"]
    assert revision and "programmatic_tools_revision" not in enabled.json()["config"]
    assert client.get(path).json()["config"]["programmatic_tools_enabled"] is True
    client.post(path, headers=headers, json={"mode": "manual", "active_provider": "local"})
    assert settings.load_llm_config()["programmatic_tools_revision"] == revision
    disabled = client.post(path, headers=headers, json={**enable_request, "programmatic_tools_enabled": False})
    assert disabled.json()["config"]["programmatic_tools_enabled"] is False
    assert profile(settings.load_llm_config()) is None
    record_property("settings_contract", json.dumps({"enabled": enabled.json(), "disabled": disabled.json()}))


@pytest.mark.parametrize("saved", [None, {}, {"mode":"manual","programmatic_tools_enabled":"true"},
                                  {"mode":"manual","programmatic_tools_enabled":True}, {"mode":"manual","programmatic_tools_enabled":1}])
def test_invalid_or_missing_settings_fail_closed(config, saved):
    if saved is not None:
        config.write_text(json.dumps(saved), encoding="utf-8")
    assert profile(settings.load_llm_config()) is None
    assert settings.get_masked_llm_config()["programmatic_tools_enabled"] is False


def test_existing_configuration_producer_can_omit_new_fields():
    assert profile({"mode": "manual", "active_provider": "local"}) is None
    assert job_listing("اعرض الوظائف في المنشأة المحددة")


@pytest.mark.parametrize("change", [{}, {"mode":"auto"}, {"local":{"model":"other-model"}}])
def test_unknown_profile_and_disabled_hide_program_and_reject_stale(config, monkeypatch, rpc, change):
    if change:
        enable()
        settings.save_llm_config(change)
    control, prompts, *_ = run(monkeypatch, [call(PROGRAM, ARGS), {"content":"No verified job results."}])
    assert all(t["function"]["name"] != PROGRAM for t in prompts[0]["tools"])
    assert control.programmatic_read is None and not rpc.calls
    with pytest.raises(ToolNotFound):
        ToolRegistry.get_instance().execute_tool(PROGRAM, "seraj", ARGS, read_only=True, legacy_reader=lambda *_: pytest.fail())


@pytest.mark.parametrize("change", [{"page_size":True}, {"page_size":11}, {"company_id":8}, {"steps":[]},
    {"steps":[{"after_id":0},{"after_id":{"step":2,"field":"next_after_id"}}]},
    {"steps":[{"after_id":0},{"after_id":{"step":True,"field":"next_after_id"}}]},
    {"steps":[{"after_id":0},{"after_id":{"step":1,"field":"other_field"}}]},
    {"steps":[{"after_id":0},{"after_id":{"step":1,"field":"next_after_id"},"operation":"other"}]},
])
def test_closed_plan_contract(change):
    with pytest.raises(ProgramRejected):
        validate({**ARGS,**change})


def test_provider_cannot_force_program_without_web_grant(config, monkeypatch, rpc):
    enable()
    control, prompts, *_ = run(monkeypatch, [call(PROGRAM, ARGS), {"content":"No data."}], with_grant=False)
    assert all(t["function"]["name"] != PROGRAM for t in prompts[0]["tools"])
    assert control.programmatic_read is None and not rpc.calls


def test_rejection_leaves_standard_tool_available(config, monkeypatch, rpc):
    enable()
    pages(rpc, [row(1,"Fixture role")])
    control, prompts, answer, *_ = run(monkeypatch, [
        call(PROGRAM,{**ARGS,"page_size":11}),
        call(READ,{"model":"hr.job","fields":["id","name"],"limit":1,"after_id":0}),
        {"content":"Verified job is Fixture role."},
    ])
    assert len(prompts)==3 and control.programmatic_read is None
    assert "Fixture role" in answer and sum(c[1]=="search_read" for c in rpc.calls)==1


@pytest.mark.parametrize("scenario", ["two_pages", "empty", "partial"])
def test_matched_standard_and_program_workloads(config, monkeypatch, rpc, scenario, record_property):
    outcomes={}
    for mode in ("program","standard"):
        rpc.calls.clear()
        enable()
        if scenario=="empty":
            fixture=[[]]
            expected=[]
        else:
            fixture=[[row(1,"Fixture A"),row(2,"Fixture B")],
                     [row(2,"Fixture B")] if scenario=="two_pages" else Fault(4,"Access Denied")]
            expected=["Fixture A","Fixture B"] if scenario=="two_pages" else ["Fixture A"]
        pages(rpc,*fixture)
        if mode=="program":
            replies=[call(PROGRAM,ARGS)]
        else:
            def ordinary(cursor):
                return call(READ,{"model":"hr.job","fields":["id","name"],"limit":1,"after_id":cursor})
            replies=[ordinary(0)]
            if scenario!="empty":
                replies.append(ordinary(1))
            replies.append({"content":"Verified jobs: "+", ".join(expected) if expected else "No jobs were found."})
        control,prompts,answer,operation,stopped,elapsed=run(monkeypatch,replies)
        assert stopped is None
        reads=[c for c in rpc.calls if c[1]=="search_read" and c[0]=="hr.job"]
        assert [x[2][0][1][2] for x in reads]==([0] if scenario=="empty" else [0,1])
        assert all(x[3]["context"]=={"allowed_company_ids":[7]} for x in reads)
        assert all(name in answer for name in expected)
        failures=[e for e in operation["events"] if e["event_type"]=="tool_execution" and e["status"]=="failed"]
        if mode=="program":
            assert len(prompts)==1 and control.programmatic_read is not None
            proof=operation["runtime_outcome"]
            assert proof["status"]==("partial" if scenario=="partial" else "completed")
            assert len(proof["evidence_refs"])==(2 if scenario=="two_pages" else 1)
            if scenario=="two_pages":
                one,two=control.programmatic_read.pages
                assert two.source_ref==one.evidence_ref and one.cursor==1
            assert not any("private company label" in json.dumps(event) for event in operation["events"])
        else:
            assert control.programmatic_read is None
            assert len(prompts)==(2 if scenario=="empty" else 3)
            assert bool(failures)==(scenario=="partial")
        outcomes[mode]=dict(actual_inference_calls=0,fixture_model_requests=len(prompts),page_calls=len(reads),
            all_odoo_rpc_calls=len(rpc.calls),root_rpc_counter=control.odoo_rpc_calls,
            input_bytes=sum(len(json.dumps(req).encode()) for req in prompts),answer_bytes=len(answer.encode()),
            latency_ms=elapsed,verified_labels=expected,
            outcome=operation.get("runtime_outcome") or {"standard_tool_failure_observed":bool(failures)},
            delegation=0)
        assert len(rpc.calls)==control.odoo_rpc_calls
    assert outcomes["program"]["all_odoo_rpc_calls"]==outcomes["standard"]["all_odoo_rpc_calls"]
    record_property("q19_match",json.dumps({scenario:outcomes}))


@pytest.mark.parametrize("stop", ["disable","disable_reenable","cancel","timeout"])
def test_stop_prevents_later_dispatch_and_late_evidence(config, monkeypatch, rpc, stop, record_property):
    enable()
    from execution_control import current_execution
    def first_page():
        if stop.startswith("disable"):
            settings.save_llm_config({"programmatic_tools_enabled":False})
            if stop=="disable_reenable":
                enable()
        elif stop=="cancel":
            current_execution().stop()
        else:
            current_execution().set_run_deadline(monotonic())
        return [row(1,"Late label"),row(2,"Other label")]
    pages(rpc,first_page)
    control,_,_,operation,stopped,_=run(monkeypatch,[call(PROGRAM,ARGS)])
    assert sum(x[1]=="search_read" for x in rpc.calls)==1
    assert control.programmatic_read is not None and not control.programmatic_read.pages
    assert operation["runtime_outcome"]["status"]==({"cancel":"cancelled","timeout":"timed_out"}.get(stop,"failed"))
    assert (stopped is not None)==(not stop.startswith("disable"))
    record_property("stop_trace",json.dumps({stop:{"calls":len(rpc.calls),"outcome":operation["runtime_outcome"]}}))


def test_duplicate_program_and_sibling_tool_do_not_dispatch_again(config, monkeypatch, rpc):
    enable()
    pages(rpc,[row(1,"Only fixture")])
    reply=call(PROGRAM,ARGS)
    reply["tool_calls"].extend(call(PROGRAM,ARGS)["tool_calls"])
    reply["tool_calls"].extend(call(READ,{"model":"hr.job","fields":["id"],"limit":1})["tool_calls"])
    control,prompts,answer,operation,*_=run(monkeypatch,[reply])
    assert control.programmatic_read is not None and operation["runtime_outcome"]["status"]=="completed"
    assert len(prompts)==1 and "Only fixture" in answer
    assert sum(c[1]=="search_read" for c in rpc.calls)==1


def test_budget_before_dispatch_counts_existing_reservations(config, monkeypatch, rpc):
    enable()
    control,_,_,_,_,_=run(monkeypatch,[call(PROGRAM,ARGS),{"content":"Unavailable."}],
                          after_admission=lambda root:setattr(root,"odoo_rpc_calls",12))
    assert control.programmatic_read is None and not rpc.calls


def test_mixed_objective_uses_standard_tools_without_claiming_program_completion(config, monkeypatch, rpc):
    enable()
    control,prompts,_,operation,_,_=run(monkeypatch,[call(PROGRAM,ARGS),{"content":"Need more information."}],
        objective="List the selected company's job records and prepare an employee report.")
    assert control.programmatic_read is None and not rpc.calls
    assert PROGRAM not in {tool["function"]["name"] for tool in prompts[0]["tools"]}
    assert operation.get("runtime_outcome") is None


def test_direct_admission_rejects_without_root_authority(config):
    offered=profile(enable())
    with pytest.raises(ProgramRejected,match="disabled_or_unsupported"):
        admit(ARGS,offered)



def test_cancel_after_first_receipt_preserves_it(config, monkeypatch, rpc):
    enable()
    from execution_control import current_execution
    def interrupted_page():
        current_execution().stop()
        return [row(2,"Late fixture")]
    pages(rpc,[row(1,"Accepted fixture"),row(2,"Lookahead")],interrupted_page)
    control,_,_,op,stopped,_=run(monkeypatch,[call(PROGRAM,ARGS)])
    assert stopped is not None
    assert control.programmatic_read.pages[0].records == ((1,"Accepted fixture"),)
    assert len(control.programmatic_read.pages)==1
    assert op["runtime_outcome"]["status"]=="cancelled"
    assert op["runtime_outcome"]["evidence_refs"]==[control.programmatic_read.pages[0].evidence_ref]


def test_program_cannot_take_scope_from_proposal(config, monkeypatch, rpc):
    enable()
    control,_,_,_,_,_=run(monkeypatch,[call(PROGRAM,{**ARGS,"company_id":8}),{"content":"Unavailable."}])
    assert control.programmatic_read is None and not rpc.calls


def test_asgi_route_terminal_outcome_and_owner_scope(config, monkeypatch, rpc):
    from api.routers.chat import router as chat_router
    enable()
    pages(rpc,[row(1,"Fixture first"),row(2,"Lookahead")],[row(2,"Fixture second")])
    monkeypatch.setattr("api.routers.chat.verified_odoo_scope",lambda *_:scope())
    monkeypatch.setattr(settings, "check_local_health", lambda *a, **k: {"available": True})
    prompts=[]
    def fixture(request, timeout):
        prompts.append(json.loads(request.data))
        return io.BytesIO(json.dumps({"choices":[{"message":call(PROGRAM,ARGS)}]}).encode())
    monkeypatch.setattr("urllib.request.urlopen",fixture)
    app=FastAPI()
    app.include_router(chat_router)
    app.include_router(settings_router)
    headers = {"X-API-Key": "synthetic-i6-settings-token"}
    first=TestClient(app,headers=headers)
    result=first.post("/api/seraj/chat",json={"message":OBJECTIVE,"company_id":7,"connection_id":"synthetic-a",
                      "chat_id":"web_"+uuid4().hex})
    assert result.status_code==200, result.text
    body=result.json()
    assert body["operation"]["runtime_outcome"]["status"]=="completed"
    assert len(body["operation"]["runtime_outcome"]["evidence_refs"])==2
    assert "Fixture second" in body["response"]
    assert len(prompts)==1 and any(t["function"]["name"]==PROGRAM for t in prompts[0]["tools"])
    second=TestClient(app,headers=headers)
    op=second.get("/api/agents/operations/"+body["operation_id"])
    assert op.status_code==404


@pytest.mark.parametrize("raw", ['{"padding":' + json.dumps("fixture-marker-"*170) + "}", '{"label":"\ud800"}'])
def test_oversized_program_is_rejected_before_rpc_or_model_echo(config, monkeypatch, rpc, raw):
    enable()
    reply={"tool_calls":[{"id":"overflow","function":{"name":PROGRAM,"arguments":raw}}],
           "reasoning_content":"private fixture continuation"}
    control,prompts,_,_,_,_=run(monkeypatch,[reply,{"content":"Unavailable."}])
    assert control.programmatic_read is None and not rpc.calls
    serialized=json.dumps(prompts[1])
    assert "fixture-marker-" not in serialized and "private fixture continuation" not in serialized

