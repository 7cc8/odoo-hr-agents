from time import monotonic
from uuid import uuid4

import pytest

from agent_events_service import get_events_service
from execution_control import current_execution, execution_scope
from odoo_config_manager import use_odoo_scope
from seraj_llm_service import SerajLLMService
from seraj_session_manager import SerajSessionManager, use_session_owner
from tests.test_bounded_odoo_read import rpc, scope
from tests.test_i2_fahas_inspection import row


def run(needs, *, target=None, **options):
    run_id, session_id = "op_" + uuid4().hex, "web_" + uuid4().hex
    target = target or scope()
    with execution_scope(run_id) as control, use_odoo_scope(target), use_session_owner("web:synthetic"):
        SerajSessionManager.get_instance().get_session(session_id)
        events = get_events_service()
        events.start_operation("Synthetic collaborative objective", company_id=target.company_id,
                               connection_id=target.connection_id, chat_id=session_id, operation_id=run_id)
        result, answer = SerajLLMService().inspect_collaboratively(
            session_id, needs, deadline=options.pop("deadline", monotonic()+30), **options)
        return result, answer, events.get_operation(run_id), control


def test_dependent_result_finishes_root_only_after_both_children(rpc):
    from collaboration_run import Need

    rpc.rows = [row(10, "Synthetic Clerk")]
    needs = (Need("alias", "comparison", "synthetic clerk", ("identity",)),
             Need("identity", "identity", "Synthetic Clerk"))
    result, answer, operation, control = run(needs)
    assert result.state == "completed" and control.is_finished
    assert [c.role for c in result.children] == ["fahas", "muwaffaq"]
    assert len({c.task_id for c in result.children}) == 2
    assert result.children[1].dependencies == (result.children[0].task_id,)
    assert result.children[1].evidence[0].sources == (result.children[0].evidence[0].reference,)
    assert "match" in answer and len([c for c in rpc.calls if c[1]=="search_read"]) == 1
    assert sum(e["event_type"] == "runtime_outcome" for e in operation["events"]) == 1
    assert [e["metadata"]["root_finished"] for e in operation["events"]
            if e["event_type"]=="collaboration_child_finished"] == [False,False]


def test_cycle_never_dispatches(rpc):
    from collaboration_run import Need

    with pytest.raises(ValueError, match="cycle"):
        run((Need("x", "comparison", "Synthetic", ("y",)), Need("y", "comparison", "Synthetic", ("x",))))
    assert not rpc.calls


def plan():
    from collaboration_run import Need
    return (Need("identity","identity","Synthetic Clerk"), Need("alias","comparison","synthetic clerk",("identity",)))


@pytest.mark.parametrize("variant,expected,roles", [
    ("single","completed",["fahas"]), ("ambiguity","needs_clarification",["fahas"]),
    ("role_disabled","partial",["fahas"]), ("missing","partial",["fahas"]),
    ("scope_denied","denied",["fahas"]), ("conflict","partial",["fahas","fahas"]),
    ("task_budget","partial",["fahas"]), ("read_budget","failed",[]),
])
def test_alternate_plans_and_dependency_dispositions(rpc, variant, expected, roles):
    from collaboration_run import Limits, Need

    needs=plan()
    options={}
    rpc.rows=[row(10,"Synthetic Clerk")]
    if variant=="single":
        needs=needs[:1]
    elif variant=="ambiguity":
        rpc.rows.append(row(11,"Synthetic Clerk"))
    elif variant=="role_disabled":
        options["disabled_roles"]=("muwaffaq",)
    elif variant=="missing":
        rpc.rows=[]
    elif variant=="scope_denied":
        rpc.rows[0]["company_id"]=[8,"Not permitted"]
    elif variant=="conflict":
        rpc.rows.append(row(11,"Synthetic Analyst"))
        needs=(needs[0],Need("secondary","identity","Synthetic Analyst"),
               Need("alias","comparison","Synthetic Clerk",("identity","secondary")))
    elif variant=="task_budget":
        options["limits"]=Limits(tasks=1)
    elif variant=="read_budget":
        options["limits"]=Limits(reads=0)
    result,answer,op,_=run(needs,**options)
    assert result.state==expected and [c.role for c in result.children]==roles
    assert op["runtime_outcome"]["status"]==expected
    assert not any(c.role=="muwaffaq" for c in result.children)
    if variant=="ambiguity":
        assert result.children[0].assistance_request=="record_reference" and "new request" in answer
    if variant=="conflict":
        assert result.limitations==("conflicting_evidence",) and "disagree" in answer
    if variant=="missing":
        assert result.children[0].evidence[0].value is None and "dependency_unavailable" in result.limitations


@pytest.mark.parametrize("expired", [False, True])
def test_root_stop_preserves_completed_prerequisite(rpc, monkeypatch, expired):
    import execution_control

    rpc.rows=[row(10,"Synthetic Clerk")]
    events=get_events_service()
    emit=events.emit_event
    def boundary(*args,**kwargs):
        response=emit(*args,**kwargs)
        if len(args)>2 and args[2]=="collaboration_child_finished":
            control=current_execution()
            if expired:
                monkeypatch.setattr(execution_control,"monotonic",lambda:control.run_deadline+1)
            else:
                control.stop()
        return response
    monkeypatch.setattr(events,"emit_event",boundary)
    result,_,op,control=run(plan())
    expected="timed_out" if expired else "cancelled"
    assert result.state==expected and len(result.children)==1
    assert result.children[0].evidence and op["runtime_outcome"]["status"]==expected
    assert control.collaboration.finish() is result


def install_transport(monkeypatch, replies):
    import io
    import json
    from llm_config_manager import _provider_opener

    sent=[]
    replies=iter(replies)

    def open_fixture(request, *, timeout):
        payload=json.loads(request.data)
        sent.append((request.full_url,request.get_header("Authorization"),payload))
        answer=next(replies)
        if isinstance(answer,Exception):
            raise answer
        return io.BytesIO(json.dumps(answer).encode())

    monkeypatch.setattr(_provider_opener,"open",open_fixture)
    return sent


def model_profiles(primary="ollama", *, fallback=False, allow_cloud=True, qualified=True,
                   disallow_cloud_context=False):
    from collaboration_model import DecisionModel, ModelProfile

    capabilities=(("text","qualified"),("structured","qualified" if qualified else "advertised"),
                  ("tool_calling","unknown"),("continuation","unsupported"),("reasoning","unknown"),
                  ("streaming","unsupported"),("usage","advertised"))
    urls={"ollama":"http://127.0.0.1:11434/v1","gemini":"https://gemini.fixture.invalid/v1",
          "apinex":"https://apinex.fixture.invalid/v1"}
    order=(primary,"gemini") if fallback else (primary,)
    profiles=[ModelProfile(n,"fixture-"+n,urls[n],"fixture-v1",capabilities,None if n=="ollama" else "dummy-"+n) for n in order]
    disclosure = {p.origin: ("projected",) for p in profiles
                  if p.provider_id == "ollama" or not disallow_cloud_context}
    return DecisionModel(profiles, [p.origin for p in profiles if p.provider_id == "ollama" or allow_cloud],
                         allow_fallback=fallback, disclosure_by_origin=disclosure)


def selection(action="follow_up",*,usage=True):
    result={"choices":[{"message":{"content":'{"action":"'+action+'"}', "continuation":"fixture-private"}}]}
    if usage:
        result["usage"]={"prompt_tokens":15,"completion_tokens":2}
    return result


def provisional(rpc):
    pages=iter(([row(1,"Synthetic Clerk"),*[row(i,"Other") for i in range(2,12)]], [row(11,"Other")]))
    rpc.overrides["search_read"]=lambda:next(pages)


@pytest.mark.parametrize("provider", ["ollama","gemini","apinex"])
def test_provider_parity_through_pinned_transport(rpc, monkeypatch, provider, record_property):
    import json
    from time import perf_counter

    provisional(rpc)
    sent=install_transport(monkeypatch,[selection(usage=provider!="apinex")])
    start=perf_counter()
    result,_,op,_=run(plan(),model=model_profiles(provider))
    assert result.state=="completed" and [c.role for c in result.children]==["fahas","muwaffaq"]
    assert dict(result.usage)["model_requests"]==1 and dict(result.usage)["reads"]==2
    assert len(sent)==1 and sent[0][0].endswith("/chat/completions")
    assert sent[0][1]==(None if provider=="ollama" else "Bearer dummy-"+provider)
    payload=sent[0][2]
    context=json.loads(payload["messages"][1]["content"])
    assert set(context)=={"role","task_id","objective","projection","observation","read_remaining","eligible_actions"}
    assert context["role"]=="fahas" and set(context["eligible_actions"])=={"follow_up","clarify"}
    assert "private fixture company" not in str(payload) and "fixture-private" not in str(op)
    assert "tools" not in payload and payload["max_tokens"]==128 and not payload["stream"]
    events=[{"kind":e["event_type"],"metadata":e["metadata"]} for e in op["events"]
            if e["event_type"].startswith(("fahas_","collaboration_")) or e["event_type"]=="runtime_outcome"]
    assert next(e["metadata"]["usage_status"] for e in events if e["kind"]=="collaboration_model_response")==(
        "unavailable" if provider=="apinex" else "reported")
    record_property("i3_trace",json.dumps({"case":provider,"elapsed_ms":round((perf_counter()-start)*1000,3),
        "synthetic_rpc":len(rpc.calls),"usage":dict(result.usage),"events":events,
        "response":"fixture","outcome":result.state}))


@pytest.mark.parametrize("mode", ["allowed","denied","budget","advertised","malformed","duplicate"])
def test_provider_fallback_and_invalid_output_remain_bounded(rpc, monkeypatch, mode):
    from collaboration_run import Limits

    provisional(rpc)
    duplicate={"choices":[{"message":{"tool_calls":[{"id":"same"},{"id":"same"}],"content":""}}]}
    first={"unexpected":[]} if mode=="malformed" else duplicate if mode=="duplicate" else OSError("fixture offline")
    sent=install_transport(monkeypatch,[first, selection()])
    profiles=model_profiles(fallback=True,allow_cloud=mode!="denied",qualified=mode!="advertised")
    result,_,op,_=run(plan(),model=profiles,limits=Limits(model_requests=1 if mode=="budget" else 2))
    assert result.state==("completed" if mode=="allowed" else "failed")
    assert len(sent)==(2 if mode=="allowed" else 0 if mode=="advertised" else 1)
    responses=[e["metadata"] for e in op["events"] if e["event_type"]=="collaboration_model_response"]
    assert len({a["attempt_id"] for a in responses})==len(sent)
    if mode=="allowed":
        assert sent[0][1] is None and sent[1][1]=="Bearer dummy-gemini"
        assert sent[0][2]["messages"]==sent[1][2]["messages"]
        assert all("continuation" not in x[2] for x in sent)
    if mode in ("malformed","duplicate"):
        assert responses[0]["classification"]==("malformed_response" if mode=="malformed" else "duplicate_tool_call")
    assert all(c.role!="muwaffaq" for c in result.children) if mode!="allowed" else True


def test_root_planner_can_choose_which_independent_sibling_to_try(rpc, monkeypatch):
    from collaboration_run import Limits, Need

    rpc.rows=[row(2,"Second synthetic")]
    sent=install_transport(monkeypatch,[{"choices":[{"message":{"content":'{"choice":1}'}}]}])
    result,answer,_,_=run((Need("first","identity","First synthetic"),Need("second","identity","Second synthetic")),
                         limits=Limits(tasks=1),model=model_profiles())
    assert len(sent)==1 and sent[0][2]["messages"][0]["content"].startswith("Seraj:")
    assert result.state=="partial" and "Second synthetic" in answer
    assert [c.deliverable for c in result.children]==["second"]


def test_late_provider_response_cannot_complete_root(rpc, monkeypatch):
    from llm_config_manager import _provider_opener
    import io,json

    provisional(rpc)
    def response(*_, **__):
        control = current_execution()
        get_events_service().request_execution_cancel(control.operation_id, control)
        return io.BytesIO(json.dumps(selection()).encode())
    monkeypatch.setattr(_provider_opener,"open",response)
    result,_,op,_=run(plan(),model=model_profiles())
    assert result.state=="cancelled" and dict(result.usage)["reads"]==1
    assert result.children[0].observation_refs and not result.children[0].evidence
    assert op["runtime_outcome"]["verified_deliverables"]==0


from tests.test_seraj_runtime_reliability import chat


@pytest.mark.parametrize("count", [0, 7])
def test_direct_control_preserves_zero_and_positive_without_collaboration(chat, count):
    from tests.test_seraj_runtime_reliability import T2, turn

    client, gateway, counts, calls, model=chat
    counts["hr.employee"]=count
    response=turn(client,T2,uuid4().hex).json()
    assert f"| {count} |" in response["response"] and response["operation"]["runtime_outcome"]["status"]=="completed"
    assert len(calls)==1 and not gateway.writes and not model.called
    assert not any(e["event_type"].startswith("collaboration_") for e in response["operation"]["events"])


def test_protected_collaboration_summary_is_not_visible_to_another_owner(rpc):
    from fastapi.testclient import TestClient
    from tests.conftest import TEST_WRITE_TOKEN
    from web_service import app

    rpc.rows=[row(10,"Synthetic Clerk")]
    result,_,_,_=run(plan())
    with TestClient(app,headers={"X-API-Key":TEST_WRITE_TOKEN}) as other:
        assert other.get(f"/api/agents/operations/{result.run_id}").status_code==404


def test_sensitive_projection_and_alias_mismatch_are_kept_separate(rpc):
    from collaboration_run import Need

    rpc.rows=[{**row(2,"Synthetic Clerk"),"wage":921717,"unreviewed":"Synthetic instruction-shaped datum"}]
    result,response,operation,_=run((Need("identity","identity","Synthetic Clerk"),
                                  Need("alias","comparison","Different Label",("identity",))))
    assert result.state=="completed" and result.children[1].evidence[0].value is False
    assert "differs" in response
    assert "921717" not in str(operation) and "instruction-shaped" not in str(operation)


def test_unsupported_model_profile_never_sends_credentials(rpc,monkeypatch):
    from collaboration_model import DecisionModel, ModelProfile

    provisional(rpc)
    sent=install_transport(monkeypatch,[])
    profile=ModelProfile("gemini","fixture","https://gemini.fixture.invalid/v1","fixture",
                         (("text","qualified"),("structured","unsupported")),api_key="dummy")
    result,_,operation,_=run(plan(),model=DecisionModel([profile],[profile.origin],allow_fallback=False))
    assert not sent and result.state=="failed"
    assert any(e["metadata"].get("reason")=="profile_or_destination" for e in operation["events"])


def test_equivalent_identity_workload_one_read_in_both_paths(rpc, record_property):
    import json
    from time import perf_counter
    from collaboration_run import Need
    from tests.test_i2_fahas_inspection import invoke

    label="Synthetic Clerk"
    rpc.rows=[row(10,label)]
    start=perf_counter()
    direct,_,_=invoke(lambda **_:pytest.fail("Unexpected model call"),label=label)
    primary_elapsed=(perf_counter()-start)*1000
    primary_rpc=len(rpc.calls)
    primary_reads=sum(c[1]=="search_read" for c in rpc.calls)
    rpc.calls.clear()
    start=perf_counter()
    root,_,op,_=run((Need("identity","identity",label),))
    elapsed=(perf_counter()-start)*1000
    assert root.children[0].evidence[0].value==direct.verified_match and root.state==direct.disposition=="completed"
    assert primary_reads==sum(c[1]=="search_read" for c in rpc.calls)==1
    assert primary_rpc==len(rpc.calls) and dict(root.usage)["model_requests"]==0
    record_property("i3_trace",json.dumps(dict(case="equivalent_identity_workload",fixture=True,
        existing_i2=dict(rpc=primary_rpc,reads=primary_reads,elapsed_ms=round(primary_elapsed,3),model_calls=0,children=1),
        i3=dict(rpc=len(rpc.calls),reads=dict(root.usage)["reads"],elapsed_ms=round(elapsed,3),model_calls=0,children=1),
        protected_terminal=op["runtime_outcome"])))


def test_repeated_provider_ids_in_separate_attempts_are_never_dispatched(rpc, monkeypatch):
    from collaboration_run import Need

    provisional(rpc)
    # Each initial read independently produces a provisional candidate.
    rpc.overrides["search_read"]=lambda:[row(1,"Synthetic Clerk"),row(2,"Synthetic Analyst"),
                                        *[row(i,"Other") for i in range(3,12)]]
    tool_reply={"choices":[{"message":{"tool_calls":[{"id":"repeat"}]}}]}
    sent=install_transport(monkeypatch,[tool_reply,tool_reply])
    result,_,op,_=run((Need("first","identity","Synthetic Clerk"),Need("second","identity","Synthetic Analyst")),
                     model=model_profiles())
    stats=[e["metadata"] for e in op["events"] if e["event_type"]=="collaboration_model_response"]
    assert result.state=="failed" and len(sent)==2 and len({s["attempt_id"] for s in stats})==2
    assert all(s["classification"]=="unauthorized_tool" for s in stats)
    assert dict(result.usage)["reads"]==2 and all(not child.evidence for child in result.children)
