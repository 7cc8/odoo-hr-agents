"""Targeted I6 owner-gate tests using the integrated synthetic Web and provider fixtures."""
import json
import linecache
import sys
from threading import Event, Thread
from time import monotonic
from uuid import uuid4

import pytest

import llm_config_manager as settings
from execution_control import ExecutionControl, current_execution
from programmatic_job_read import COMPOSE, ProgramRun
from tests.test_bounded_odoo_read import rpc
from tests.test_i6_dynamic_composition import EOS, JOB, OBJECTIVE, benefit, calc, plan, read, ref
from tests.test_i6_programmatic_jobs import call, config, enable, pages, row, run
from tests.test_seraj_runtime_reliability import chat, turn

READ = "read_bounded_records"


def composition():
    return plan(read("jobs", JOB), read("benefits", EOS))


def ordinary():
    return call(READ, {"model":"hr.end.service.benefit", "fields":["id","date"], "limit":2,"after_id":0})


def advertised(prompts):
    return any(x["function"]["name"] == COMPOSE for x in prompts[0]["tools"])


def test_standalone_program_stays_available(config, monkeypatch, rpc):
    enable()
    pages(rpc, [row(1, "Fixture job")], [benefit(2)])
    control, prompts, _, operation, _, _ = run(monkeypatch, [call(COMPOSE, composition())], objective=OBJECTIVE)
    assert advertised(prompts) and control.programmatic_read.status == "completed"
    assert operation["runtime_outcome"]["status"] == "partial"


@pytest.mark.parametrize("first", ["program", "standard"])
@pytest.mark.parametrize("mixed_objective", [False, True], ids=["standalone", "report"])
def test_standard_sibling_precedes_program_admission(config, monkeypatch, rpc, first, mixed_objective, record_property):
    enable()
    pages(rpc, [benefit(2)], [benefit(3)])
    calls = call(COMPOSE, composition())["tool_calls"] + ordinary()["tool_calls"]
    if first == "standard":
        calls.reverse()
    objective = OBJECTIVE + " Also prepare an employee report." if mixed_objective else OBJECTIVE
    control, prompts, answer, operation, _, _ = run(
        monkeypatch, [{"tool_calls":calls}, {"content":"The authorized date is 2025-01-02."}], objective=objective)
    reads = [x[0] for x in rpc.calls if x[1]=="search_read"]
    trace = dict(case=f"{first}-{mixed_objective}", advertised=advertised(prompts), program=control.programmatic_read is not None,
                 reads=reads, provider_requests=len(prompts), protected_outcome=operation.get("runtime_outcome"))
    record_property("compatibility",json.dumps(trace))
    assert advertised(prompts) is (not mixed_objective)
    assert control.programmatic_read is None and reads == ["hr.end.service.benefit"]
    assert len(prompts) == 2 and "2025-01-02" in answer


def test_invalid_program_leaves_later_standard_turn_available(config, monkeypatch, rpc, record_property):
    enable()
    pages(rpc,[benefit(2)])
    control, prompts, answer, _, _, _ = run(monkeypatch,[
        call(COMPOSE, {**composition(), "version":99}), ordinary(), {"content":"Verified date: 2025-01-02."}
    ],objective=OBJECTIVE)
    assert advertised(prompts) and control.programmatic_read is None and len(prompts)==3
    assert [x[0] for x in rpc.calls if x[1]=="search_read"]==["hr.end.service.benefit"]
    assert "2025-01-02" in answer
    record_property("compatibility",json.dumps(dict(case="rejected_then_standard",reads=1,provider_requests=3)))


def test_standard_only_uses_existing_dispatch_when_program_offered(config, monkeypatch, rpc, record_property):
    enable()
    pages(rpc,[benefit(2)])
    control,prompts,answer,_,_,_=run(monkeypatch,[ordinary(),{"content":"Verified date: 2025-01-02."}],objective=OBJECTIVE)
    assert advertised(prompts) and control.programmatic_read is None
    assert "2025-01-02" in answer and len(prompts)==2
    assert sum(x[1]=="search_read" for x in rpc.calls)==1
    record_property("compatibility",json.dumps(dict(case="standard_only",reads=1,provider_requests=2)))


def test_mixed_approval_keeps_the_existing_owned_preview(config, chat, monkeypatch, record_property):
    from tests.conftest import TEST_WRITE_TOKEN

    monkeypatch.setenv("WRITE_API_TOKEN",TEST_WRITE_TOKEN)
    enable()
    client, gateway, _, _, model = chat
    gateway.overrides["hr.employee","search_read"] = [
        {"id":147,"name":"Synthetic subject","company_id":[15,"Synthetic company"],"active":True},
    ]
    cid=uuid4().hex
    first=turn(client,"احذف الموظف رقم 147",cid).json()
    choice={"id":first["pending_clarification"]["clarification_id"],"action":"archive"}
    preview=turn(client,"أرشفة",cid,choice=choice).json()
    assert preview["operation"]["status"]=="waiting_approval"
    pending_id=preview["pending_action"]["plan_id"]
    model.return_value=call(COMPOSE, composition())
    mixed=turn(client,"List the jobs and approve the pending archive.",cid)
    assert mixed.status_code==200
    assert mixed.json()["pending_action"]["plan_id"]==pending_id
    specs=model.call_args.kwargs["tools"]
    names={t["function"]["name"] for t in specs}
    trace=dict(case="mixed_approval",program_exposed=COMPOSE in names,preview_preserved=True,mutations=len(gateway.writes))
    record_property("compatibility",json.dumps(trace))
    assert COMPOSE not in names
    owner=client.get("/api/agents/operations/"+preview["operation_id"]).json()["operation"]
    assert owner["status"]=="waiting_approval" and not gateway.writes


def _wait(event):
    assert event.wait(5), "fixture boundary not reached"


@pytest.mark.parametrize("boundary",["before_reservation","in_flight","reenable","cancel","timeout"])
def test_disable_at_rpc_boundaries(config,monkeypatch,rpc,boundary,record_property):
    import odoo_readonly_repository as repository

    enable()
    entered, released=Event(),Event()
    state=[]
    def block():
        state.append(current_execution())
        entered.set()
        _wait(released)
    original=repository.external_call
    if boundary=="before_reservation":
        def external(*args,**kwargs):
            if kwargs.get("odoo_read") and not entered.is_set():
                block()
            return original(*args,**kwargs)
        monkeypatch.setattr(repository,"external_call",external)
    else:
        def page():
            block()
            return [row(1,"Fixture job")]
        pages(rpc,page)
    def disable():
        _wait(entered)
        try:
            settings.save_llm_config({"programmatic_tools_enabled":False})
            if boundary=="reenable":
                enable()
            elif boundary=="cancel":
                state[0].stop()
            elif boundary=="timeout":
                state[0].set_run_deadline(monotonic())
        finally:
            released.set()
    worker=Thread(target=disable)
    worker.start()
    try:
        control,_,_,operation,stopped,_=run(monkeypatch,[call(COMPOSE,composition())],objective=OBJECTIVE)
    finally:
        released.set()
        worker.join(5)
    proof=operation["runtime_outcome"]
    record_property("stop",json.dumps(dict(case=boundary,rpc=len(rpc.calls),status=proof["status"],accepted=len(proof["evidence_refs"]))))
    assert not worker.is_alive()
    assert len(rpc.calls)==(0 if boundary=="before_reservation" else 5)
    assert control.odoo_rpc_calls==len(rpc.calls) and not proof["evidence_refs"]
    assert proof["status"]=={"cancel":"cancelled","timeout":"timed_out"}.get(boundary,"failed")
    assert bool(stopped)==(boundary in {"cancel","timeout"})


@pytest.mark.parametrize("boundary",["reservation","observation","derived"])
def test_revision_change_cannot_split_guarded_publication(config,monkeypatch,rpc,boundary,record_property):
    enable()
    pages(rpc,[row(1,"Fixture job")],[benefit(2)])
    entered,tested,done=Event(),Event(),Event()
    observed=[]
    original=ProgramRun.check
    def hook(self):
        original(self)
        caller=sys._getframe(1)
        adjacent=linecache.getline(caller.f_code.co_filename,caller.f_lineno+1)
        is_publish=caller.f_code.co_name=="execute" and "self.pages.append" in adjacent
        probe=(caller.f_code.co_name=="before_rpc" if boundary=="reservation" else
               is_publish and len(self.pages)==(0 if boundary=="observation" else 2))
        if probe and not entered.is_set():
            observed.append(self)
            entered.set()
            _wait(tested)
    monkeypatch.setattr(ProgramRun,"check",hook)
    ordered=[]
    def disable():
        _wait(entered)
        try:
            # A competing writer must be excluded during the check-to-commit interval.
            unlocked=settings._CONFIG_LOCK.acquire(blocking=False)
            ordered.append(not unlocked)
            if unlocked:
                try:
                    settings.save_llm_config({"programmatic_tools_enabled":False})
                finally:
                    settings._CONFIG_LOCK.release()
                tested.set()
            else:
                tested.set()
                settings.save_llm_config({"programmatic_tools_enabled":False})
        finally:
            done.set()
    worker=Thread(target=disable)
    worker.start()
    proposal=composition() if boundary!="derived" else plan(
        read("jobs",JOB),read("benefits",EOS),calc(),outputs=[ref("combined","total")])
    try:
        control,_,_,operation,_,_=run(monkeypatch,[call(COMPOSE,proposal)],objective=OBJECTIVE)
    finally:
        tested.set()
        worker.join(5)
    assert done.is_set() and settings.load_llm_config()["programmatic_tools_enabled"] is False
    proof=operation["runtime_outcome"]
    trace=dict(case=boundary,writer_excluded=ordered,accepted=len(proof["evidence_refs"]),
               rpc=control.odoo_rpc_calls,derived=sum(p.total is not None for p in observed[0].pages))
    record_property("stop",json.dumps(trace))
    assert ordered==[True], trace
    if boundary=="derived":
        assert trace["derived"]==1 and len(proof["evidence_refs"])==3



@pytest.mark.parametrize("target",["observation","derived"])
def test_disable_before_acceptance_discards_candidate_evidence(config,monkeypatch,rpc,target,record_property):
    import programmatic_job_read as programs

    enable()
    entered, revoked=Event(),Event()
    def pause():
        entered.set()
        _wait(revoked)
    if target=="observation":
        project=ProgramRun.page
        def page(self,*args):
            result=project(self,*args)
            pause()
            return result
        monkeypatch.setattr(ProgramRun,"page",page)
    else:
        def sum_operands(values):
            result=sum(values)
            if type(values) is tuple:
                pause()
            return result
        monkeypatch.setattr(programs,"sum",sum_operands,raising=False)

    def disable():
        _wait(entered)
        try:
            settings.save_llm_config({"programmatic_tools_enabled":False})
        finally:
            revoked.set()
    worker=Thread(target=disable)
    worker.start()
    pages(rpc,[row(1,"Fixture job")],[benefit(2)])
    proposal=composition() if target=="observation" else plan(
        read("jobs",JOB),read("benefits",EOS),calc(),outputs=[ref("combined","total")])
    try:
        control,_,answer,operation,_,_=run(monkeypatch,[call(COMPOSE,proposal)],objective=OBJECTIVE)
    finally:
        revoked.set()
        worker.join(5)
    proof=operation["runtime_outcome"]
    trace=dict(case=f"revocation_before_{target}_commit",accepted=len(proof["evidence_refs"]),
               status=proof["status"],derived=sum(p.total is not None for p in control.programmatic_read.pages),
               rpc=control.odoo_rpc_calls)
    record_property("stop",json.dumps(trace))
    assert not worker.is_alive()
    assert trace["accepted"]==(0 if target=="observation" else 2)
    assert trace["derived"]==0 and "combined:" not in answer
    assert trace["rpc"]==(5 if target=="observation" else 10)


def test_disable_before_terminal_settlement_preserves_accepted_v1_page(config,monkeypatch,rpc,record_property):
    from tests.test_i6_programmatic_jobs import ARGS

    enable()
    original=ExecutionControl.finish
    def finish(self):
        if self.programmatic_read is not None:
            settings.save_llm_config({"programmatic_tools_enabled":False})
        return original(self)
    monkeypatch.setattr(ExecutionControl,"finish",finish)
    pages(rpc,[row(1,"Fixture job")])
    _,_,_,operation,_,_=run(monkeypatch,[call("read_job_pages",ARGS)])
    proof=operation["runtime_outcome"]
    record_property("stop",json.dumps(dict(case="before_terminal_settlement",status=proof["status"],
                                          accepted=len(proof["evidence_refs"]))))
    assert proof["status"]=="partial"
    assert len(proof["evidence_refs"])==1

