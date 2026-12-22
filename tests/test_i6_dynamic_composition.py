"""Refined C17 contract through the normalized Seraj and real bounded-reader paths."""
import json
from copy import deepcopy
from threading import Event, Thread
from time import monotonic

import pytest

from execution_control import current_execution
from programmatic_job_read import COMPOSE, ProgramRejected, compose_plan
from tests.test_bounded_odoo_read import rpc
from tests.test_i6_programmatic_jobs import call, config, enable, pages, row, run

JOB = "job_page"
EOS = "benefit_page"
SUM = "sum_rows"
OBJECTIVE = "Compare verified job and end-of-service record observations."
VERIFIED = {"actual_inference":0,"synthetic_transport":True}


def read(key, capability, limit=2, after=0):
    return {"id":key,"capability":capability,"arguments":{"limit":limit,"after_id":after}}


def ref(key, field):
    return {"step":key,"field":field}


def calc(left="jobs", right="benefits"):
    return {"id":"combined","capability":SUM,"arguments":{"left":ref(left,"row_count"),"right":ref(right,"row_count")}}


def plan(*steps, outputs=None):
    return {"version":2,"steps":list(steps),
            "outputs":outputs if outputs is not None else [ref(step["id"],"records") for step in steps]}


def benefit(identifier, day="2025-01-02"):
    return {"id":identifier,"date":day,"company_id":[7,"private fixture company"]}


@pytest.mark.parametrize("reverse",[False,True])
def test_two_resources_in_either_independent_order(config,monkeypatch,rpc,reverse,record_property):
    enable()
    example=[(read("jobs",JOB),[row(1,"Job example")]),(read("benefits",EOS),[benefit(21)])]
    if reverse:
        example.reverse()
    pages(rpc,*(x[1] for x in example))
    program=plan(*(x[0] for x in example))
    control,prompts,answer,operation,_,_=run(monkeypatch,[call(COMPOSE,program)],objective=OBJECTIVE)
    details=control.programmatic_read
    assert details.status=="completed" and [p.capability for p in details.pages]==[x[0]["capability"] for x in example]
    assert len(prompts)==1 and "Job example" in answer and "2025-01-02" in answer
    assert len(operation["runtime_outcome"]["evidence_refs"])==2
    assert operation["runtime_outcome"]["status"]=="partial"
    assert [x[0] for x in rpc.calls if x[1]=="search_read"]==[
        "hr.job" if pair[0]["capability"]==JOB else "hr.end.service.benefit" for pair in example]
    record_property("composition",json.dumps({**VERIFIED,"steps":[x.key for x in details.steps],"accepted":len(details.pages)}))


def test_minimal_read_and_selected_projection(config,monkeypatch,rpc):
    enable()
    pages(rpc,[row(3,"Private fixture label")])
    proposal=plan(read("jobs",JOB),outputs=[ref("jobs","row_count")])
    control,_,answer,_,_,_=run(monkeypatch,[call(COMPOSE,proposal)],objective=OBJECTIVE)
    assert control.programmatic_read.started_steps==1 and "jobs: 1" in answer
    assert "Private fixture label" not in answer


@pytest.mark.parametrize("empty",[False,True])
def test_two_source_calculation_is_derived_with_receipts(config,monkeypatch,rpc,empty,record_property):
    enable()
    pages(rpc,[] if empty else [row(1,"Fixture job")],[] if empty else [benefit(20),benefit(21)])
    proposal=plan(read("jobs",JOB),read("benefits",EOS),calc(),outputs=[ref("combined","total")])
    control,prompts,answer,operation,_,_=run(monkeypatch,[call(COMPOSE,proposal)],objective=OBJECTIVE)
    source_a,source_b,derived=control.programmatic_read.pages
    assert derived.evidence_inputs==(source_a.evidence_ref,source_b.evidence_ref)
    assert derived.total==(0 if empty else 3) and f"combined: {derived.total}" in answer
    assert "Fixture job" not in answer and "2025-01-02" not in answer
    assert len(prompts)==1 and control.programmatic_read.started_steps==3
    assert [x["metadata"]["outcome"] for x in operation["events"] if x["event_type"]=="programmatic_step"]==["verified","verified","derived"]
    record_property("derived",json.dumps({**VERIFIED,"total":derived.total,"source_refs":derived.evidence_inputs,"status":operation["runtime_outcome"]["status"]}))


@pytest.mark.parametrize("invalid",[
    plan(read("jobs",JOB),read("later","unqualified_capability")),
    plan(read("jobs",JOB),read("jobs",EOS)),
    plan(read("jobs",JOB),read("too_many",EOS,11)),
    plan(read("first",JOB,after=ref("later","next_after_id")),read("later",JOB)),
    plan(read("first",JOB,after=ref("first","next_after_id"))),
    plan(read("first",JOB),read("later",EOS,after=ref("first","next_after_id"))),
    plan(read("first",JOB),read("later",JOB,after=ref("first","row_count"))),
    plan(read("one",JOB),read("two",JOB),read("three",EOS)),
    plan(read("one",JOB),read("two",EOS),outputs=[ref("one","records")]),
    plan(read("one",JOB),outputs=[ref("one","next_after_id")]),
    plan(read("one",JOB),outputs=[ref("one","records"),ref("one","row_count")]),
    plan(read("one",JOB),{**read("two",EOS),"company_id":8}),
    plan(read("one",JOB),{**read("two",EOS),"arguments":{"limit":1,"after_id":0,"connection_id":"other"}}),
    plan(read("one",JOB),{**read("two",EOS),"arguments":{"limit":1,"after_id":0,"account":"other"}}),
    plan(read("one",JOB),{**read("two",EOS),"arguments":{"limit":1,"after_id":0,"session":"other"}}),
    plan(read("one",JOB),read("two",COMPOSE)),
    {**plan(read("one",JOB)),"version":1},
],ids=["unknown","duplicate","bound","forward","self","cross_resource","type","many_reads","unused",
       "projection","duplicate_projection","company","connection","account","session","nested","version"])
def test_invalid_later_static_program_has_no_dispatch(config,monkeypatch,rpc,invalid):
    enable()
    with pytest.raises(ProgramRejected):
        compose_plan(invalid)
    control,_,_,operation,_,_=run(monkeypatch,[call(COMPOSE,invalid),{"content":"Unavailable."}],objective=OBJECTIVE)
    assert control.programmatic_read is None and not rpc.calls and operation.get("runtime_outcome") is None


def test_missing_dynamic_cursor_preserves_first_receipt(config,monkeypatch,rpc):
    enable()
    pages(rpc,[row(1,"Fixture job")])
    proposal=plan(read("first",JOB),read("later",JOB,after=ref("first","next_after_id")))
    control,_,_,operation,_,_=run(monkeypatch,[call(COMPOSE,proposal)],objective=OBJECTIVE)
    assert control.programmatic_read.reason=="missing_cursor"
    assert control.programmatic_read.started_steps==1
    assert len(operation["runtime_outcome"]["evidence_refs"])==1


def test_incomplete_quantity_does_not_reach_transformation(config,monkeypatch,rpc):
    enable()
    pages(rpc,[row(1,"Fixture job"),row(2,"Lookahead job")],[benefit(20)])
    proposal=plan(read("jobs",JOB,1),read("benefits",EOS),calc(),
                  outputs=[ref("jobs","row_count"),ref("combined","total")])
    control,_,answer,operation,_,_=run(monkeypatch,[call(COMPOSE,proposal)],objective=OBJECTIVE)
    assert control.programmatic_read.started_steps==2
    assert control.programmatic_read.reason=="incomplete_source"
    assert "jobs: 1" in answer and "combined:" not in answer
    assert len(operation["runtime_outcome"]["evidence_refs"])==2


def test_denial_does_not_become_zero_or_derived_result(config,monkeypatch,rpc):
    from xmlrpc.client import Fault
    enable()
    pages(rpc,[],Fault(4,"Access Denied"))
    proposal=plan(read("jobs",JOB),read("benefits",EOS),calc(),outputs=[ref("combined","total")])
    control,_,answer,operation,_,_=run(monkeypatch,[call(COMPOSE,proposal)],objective=OBJECTIVE)
    assert control.programmatic_read.reason=="permission_denied"
    assert len(operation["runtime_outcome"]["evidence_refs"])==1
    assert "combined:" not in answer
    assert operation["runtime_outcome"]["verified_deliverables"] == 0


@pytest.mark.parametrize("reason",["cancel","timeout","disable","reenable"])
def test_interruption_in_second_resource_cannot_publish_late_or_derive(config,monkeypatch,rpc,reason,record_property):
    enable()
    barrier=Event()
    released=Event()
    seen=[]
    def interrupt():
        assert barrier.wait(2)
        control=seen[0]
        if reason=="cancel":
            control.stop()
        elif reason=="timeout":
            control.set_run_deadline(monotonic())
        else:
            from llm_config_manager import save_llm_config
            save_llm_config({"programmatic_tools_enabled":False})
            if reason=="reenable":
                enable()
        released.set()
    worker=Thread(target=interrupt)
    worker.start()
    def blocked_page():
        seen.append(current_execution())
        barrier.set()
        assert released.wait(2)
        return [benefit(21)]
    pages(rpc,[row(1,"Fixture job")],blocked_page)
    proposal=plan(read("jobs",JOB),read("benefits",EOS),calc(),outputs=[ref("combined","total")])
    try:
        control,_,answer,operation,stopped,_=run(monkeypatch,[call(COMPOSE,proposal)],objective=OBJECTIVE)
    finally:
        barrier.set()
        worker.join(2)
    assert len(control.programmatic_read.pages)==1 and control.programmatic_read.started_steps==2
    assert operation["runtime_outcome"]["status"]=={"cancel":"cancelled","timeout":"timed_out"}.get(reason,"partial")
    assert "combined:" not in answer
    record_property("refined_stop",json.dumps({reason:{"evidence":1,"calls":len(rpc.calls),"derived":0}}))


def test_existing_root_rpc_usage_blocks_impossible_two_read_plan(config,monkeypatch,rpc):
    enable()
    proposal=plan(read("jobs",JOB),read("benefits",EOS))
    control,_,_,_,_,_=run(monkeypatch,[call(COMPOSE,proposal),{"content":"Unavailable."}],objective=OBJECTIVE,
                          after_admission=lambda root:setattr(root,"odoo_rpc_calls",1))
    assert control.programmatic_read is None and not rpc.calls


@pytest.mark.parametrize("scenario",["reads","derived","zero","partial"])
def test_matched_refined_and_best_standard_multi_tool_turn(config,monkeypatch,rpc,scenario,record_property):
    from xmlrpc.client import Fault
    enable()
    dataset=([],[]) if scenario=="zero" else ([row(1,"Example job")],[benefit(21)])
    if scenario=="partial":
        dataset=(dataset[0],Fault(4,"Access Denied"))
    use_sum=scenario in {"derived","zero","partial"}
    steps=[read("jobs",JOB),read("benefits",EOS)]+([calc()] if use_sum else [])
    proposal=plan(*steps,outputs=[ref("combined","total")] if use_sum else None)
    results={}
    for lane in ("refined","standard"):
        rpc.calls.clear()
        pages(rpc,*dataset)
        if lane=="refined":
            response=[call(COMPOSE,proposal)]
        else:
            from programmatic_job_read import PAGE_RESOURCES, READ
            calls=[]
            for step in steps[:2]:
                model,label=PAGE_RESOURCES[step["capability"]]
                calls.extend(call(READ,{"model":model,"fields":["id",label],"limit":2,"after_id":0})["tool_calls"])
            answer={"reads":"Example job and 2025-01-02.","derived":"Combined verified rows: 2.",
                    "zero":"Combined verified rows: 0.","partial":"The second observation was not verified."}[scenario]
            response=[{"tool_calls":calls},{"content":answer}]
        control,prompts,answer,operation,_,elapsed=run(monkeypatch,response,objective=OBJECTIVE)
        provisional=control.programmatic_read
        if scenario=="reads":
            assert "Example job" in answer and "2025-01-02" in answer
        elif scenario in {"derived","zero"}:
            assert ("2" if scenario=="derived" else "0") in answer
        else:
            assert provisional is None or provisional.status=="partial"
        results[lane]=dict(fixture_requests=len(prompts),rpc=len(rpc.calls),wire_input_bytes=sum(len(json.dumps(p).encode()) for p in prompts),
            output_bytes=len(answer.encode()),ms=elapsed,actual_inference=0,page_dispatches=sum(x[1]=="search_read" for x in rpc.calls),
            derived_dispatches=int(provisional is not None and any(p.total is not None for p in provisional.pages)),
            program_status=provisional.status if provisional else None,
            retained_bytes=sum(len(json.dumps(p.records).encode()) for p in provisional.pages) if provisional else None)
    assert results["refined"]["rpc"]==results["standard"]["rpc"]
    assert results["standard"]["fixture_requests"]==2 and results["refined"]["fixture_requests"]==1
    record_property("refined_q19",json.dumps({scenario:results}))



def test_frozen_holdout_benefit_continuation_with_two_outputs(config,monkeypatch,rpc,record_property):
    enable()
    dataset=([benefit(41,"2025-02-01"),benefit(42,"2025-02-02")],[benefit(42,"2025-02-02")])
    program=plan(read("opening",EOS,1),read("continuation",EOS,1,ref("opening","next_after_id")),
                 outputs=[ref("opening","row_count"),ref("continuation","records")])
    observations={}
    for lane in ("refined","standard"):
        rpc.calls.clear()
        pages(rpc,*dataset)
        def standard(cursor):
            return call("read_bounded_records",{"model":"hr.end.service.benefit","fields":["id","date"],"limit":1,"after_id":cursor})
        replies = ([call(COMPOSE,program)] if lane=="refined"
                   else [standard(0),standard(41),{"content":"Opening page: 1. Continuation: 2025-02-02."}])
        control,prompts,answer,operation,_,elapsed=run(monkeypatch,replies,objective="Read the selected company's end-of-service dates.")
        assert "2025-02-02" in answer
        assert [x[2][0][1][2] for x in rpc.calls if x[1]=="search_read"]==[0,41]
        if control.programmatic_read:
            first,second=control.programmatic_read.pages
            assert first.capability==second.capability==EOS
            assert second.evidence_inputs==(first.evidence_ref,)
            assert "opening: 1" in answer and "2025-02-01" not in answer
            assert len(operation["runtime_outcome"]["evidence_refs"])==2
        observations[lane]=dict(fixture_requests=len(prompts),rpc=len(rpc.calls),actual_inference=0,
                                output_bytes=len(answer.encode()),ms=elapsed)
    assert observations["refined"]["rpc"]==observations["standard"]["rpc"]
    record_property("refined_q19",json.dumps({"holdout":observations}))


def test_cancel_between_accepted_reads_and_calculation(config,monkeypatch,rpc):
    from seraj_llm_service import SerajLLMService
    enable()
    pages(rpc,[row(1,"Job fixture")],[benefit(20)])
    original=SerajLLMService._record_turn_evidence
    def stop_after_receipt(self, operation_id, event_type, status, **data):
        original(self,operation_id,event_type,status,**data)
        if event_type=="programmatic_step" and data["attempt"]==2:
            current_execution().stop()
    monkeypatch.setattr(SerajLLMService,"_record_turn_evidence",stop_after_receipt)
    proposal=plan(read("jobs",JOB),read("benefits",EOS),calc(),outputs=[ref("combined","total")])
    control,_,_,operation,stopped,_=run(monkeypatch,[call(COMPOSE,proposal)],objective=OBJECTIVE)
    assert stopped is not None and operation["runtime_outcome"]["status"]=="cancelled"
    assert control.programmatic_read.started_steps==2
    assert len(operation["runtime_outcome"]["evidence_refs"])==2

