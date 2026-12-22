"""One admitted synthetic job rename via the existing Katib and Odoo gates."""
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import replace
import json
from threading import Barrier, Event
from time import monotonic, perf_counter
from uuid import uuid4
from xmlrpc.client import Fault

import pytest

from agent_events_service import get_events_service
from execution_control import current_execution, execution_scope, ExecutionStopped
from odoo_config_manager import use_odoo_scope
from seraj_llm_service import SerajLLMService
from seraj_session_manager import SerajSessionManager, use_session_owner
from tests.test_schema_pinned_approvals import approvals_dir, scope
from contextvars import Context, copy_context


@pytest.fixture
def effects(schema_rpc, approvals_dir, monkeypatch):
    rpc=schema_rpc
    rpc.models["hr.job"]=dict(rpc.models["hr.employee"])
    execute=rpc.execute_kw
    store={"name":"Synthetic original","writes":0}
    def boundary(db,uid,password,model,method,args,options):
        if model=="hr.job" and method=="search_read" and "name" in options.get("fields",[]):
            rpc.calls.append((db,method,model,uid,options))
            assert args==[[["id","=",41],["company_id","=",7]]]
            assert options["fields"]==["id","company_id","name"]
            if store.get("deny_readback") and store["writes"]:
                raise Fault(1,"AccessError")
            if store.get("wrong_receipt") and store["writes"]:
                ref=42
            else:
                ref=41
            return [{"id":ref,"company_id":[7,"synthetic"],"name":store["name"]}]
        if model=="hr.job" and method=="write":
            assert args==[[41],{"name":"Synthetic revised"}]
            assert options["context"]["allowed_company_ids"]==[7]
            rpc.calls.append((db,method,model,uid,options))
            store["writes"]+=1
            if not store.get("ignore"):
                store["name"]=args[-1]["name"]
            if callback:=store.get("dispatch"):
                return callback()
            return store.get("ack",True)
        return execute(db,uid,password,model,method,args,options)
    monkeypatch.setattr(rpc,"execute_kw",boundary)
    return rpc,store


@contextmanager
def owned(run=None,chat=None,target=None,principal="web:synthetic",*,initialize=True):
    target=target or scope()
    run=run or "op_"+uuid4().hex
    chat=chat or "web_"+uuid4().hex
    with execution_scope(run) as control,use_odoo_scope(target),use_session_owner(principal):
        control.set_run_deadline(monotonic()+30)
        if initialize:
            SerajSessionManager.get_instance().get_session(chat)
        events=get_events_service()
        if not events.get_operation(run):
            events.start_operation("Synthetic scoped job update",company_id=target.company_id,
                 connection_id=target.connection_id,chat_id=chat,operation_id=run)
        yield run,chat,control


def preview(lane,chat):
    return SerajLLMService().preview_scoped_job_rename(lane,chat,41,"Synthetic revised")


def approve(lane,p,chat):
    return lane.decide(p["plan_ref"],chat,p["preview_digest"],accept=True)


def invoke(lane,p,chat):
    return lane.execute(p["plan_ref"],chat,p["preview_digest"])


def test_exact_approval_executes_once_and_produces_independent_receipt(tmp_path,effects,record_property):
    from scoped_job_effect import ScopedJobEffect
    rpc,store=effects
    lane=ScopedJobEffect(tmp_path/"effect.sqlite")
    with owned() as (run,chat,control):
        p=preview(lane,chat)
        assert get_events_service().get_operation(run)["status"]=="waiting_approval" and not store["writes"]
        approve(lane,p,chat)
        start=perf_counter()
        outcome=invoke(lane,p,chat)
        elapsed_ms=round((perf_counter()-start)*1000,2)
        assert outcome.status=="completed" and outcome.receipt["status"]=="verified"
        assert outcome.receipt["action_digest"]==p["action_digest"]
        assert outcome.receipt["run_id"]==run and control.is_finished
        assert store["writes"]==1 and store["name"]=="Synthetic revised"
        protected=get_events_service().get_operation(run)["runtime_outcome"]
        assert protected["status"]=="completed" and "Synthetic revised" not in str(protected)
        record_property("i4_trace",json.dumps(dict(case="happy",protected=protected,rpc_count=len(rpc.calls),
             methods=dict(Counter(call[1] for call in rpc.calls)),execution_ms=elapsed_ms,writes=store["writes"])))


@pytest.mark.parametrize("fault,expected",[
    ("missing_ack","inconclusive"),("denied_readback","inconclusive"),("wrong_receipt","inconclusive"),
    ("ignore","inconclusive"),("bad_ack","inconclusive"),("false_ack","inconclusive"),
])
def test_acknowledgement_does_not_establish_effect(tmp_path,effects,fault,expected,record_property):
    from scoped_job_effect import ScopedJobEffect
    rpc,store=effects
    lane=ScopedJobEffect(tmp_path/"effect.sqlite")
    if fault=="missing_ack":
        def fail():
            raise OSError("synthetic transport error")
        store["dispatch"]=fail
    elif fault=="denied_readback":
        store["deny_readback"]=True
    elif fault=="bad_ack":
        store["ack"]="truthy"
    elif fault=="false_ack":
        store["ack"]=False
    else:
        store[fault]=True
    with owned() as (run,chat,_):
        p=preview(lane,chat)
        approve(lane,p,chat)
        outcome=invoke(lane,p,chat)
        assert store["writes"]==1 and outcome.status==expected and not outcome.receipt
        protected=get_events_service().get_operation(run)["runtime_outcome"]
        assert protected["status"]==expected
        record_property("i4_trace",json.dumps(dict(case=fault,protected=protected,rpc_count=len(rpc.calls),writes=store["writes"])))
    if fault=="missing_ack":
        with owned(chat=chat):
            recovered=lane.reconcile(p["plan_ref"],chat)
            assert recovered["disposition"]=="desired_state_observed_unattributed" and store["writes"]==1
            assert get_events_service().get_operation(run)["runtime_outcome"]==protected


@pytest.mark.parametrize("kind",["wrong_digest","wrong_company","wrong_connection","wrong_account","changed_credential",
 "wrong_session","wrong_owner","rejected","revoked","metadata_field","metadata_relation","record_company","same_name"])
def test_invalid_scope_approval_or_drift_never_dispatches(tmp_path,effects,kind,record_property):
    from approval_plan_schema import ApprovalPlanError
    from scoped_job_effect import ScopedJobEffect
    rpc,store=effects
    lane=ScopedJobEffect(tmp_path/"effect.sqlite")
    target=scope()
    with owned(target=target) as (run,chat,_):
        if kind=="same_name":
            store["name"]="Synthetic revised"
            with pytest.raises(ApprovalPlanError):
                preview(lane,chat)
            assert not store["writes"]
            return
        p=preview(lane,chat)
        if kind!="rejected":
            approve(lane,p,chat)
        if kind in ("rejected","revoked"):
            lane.decide(p["plan_ref"],chat,p["preview_digest"],accept=False)
    if kind=="metadata_field":
        rpc.models["hr.job"].pop("name")
    elif kind=="metadata_relation":
        rpc.models["hr.job"]["company_id"]=dict(rpc.models["hr.job"]["company_id"],relation="res.partner")
    elif kind=="record_company":
        rpc.record_companies[("hr.job",41)]=11
    changes={"wrong_company":scope(company=11),"wrong_connection":scope(connection="b"),
             "wrong_account":scope(username="writer-b"),"changed_credential":scope(key="rotated")}
    with owned(run, "different" if kind=="wrong_session" else chat,changes.get(kind,target),
               "web:other" if kind=="wrong_owner" else "web:synthetic",initialize=False) as (_,actual,_):
        with pytest.raises(ApprovalPlanError):
            lane.execute(p["plan_ref"],actual,"wrong" if kind=="wrong_digest" else p["preview_digest"])
    assert not store["writes"]
    record_property("i4_trace",json.dumps(dict(case=kind,writes=0)))


def test_concurrent_callbacks_use_one_claim_and_one_dispatch(tmp_path,effects,record_property):
    from approval_plan_schema import ApprovalPlanError
    from scoped_job_effect import ScopedJobEffect
    _,store=effects
    path=tmp_path/"effect.sqlite"
    lane=ScopedJobEffect(path)
    barrier=Barrier(2)
    with owned() as (run,chat,_):
        p=preview(lane,chat)
        approve(lane,p,chat)
        def callback():
            local=ScopedJobEffect(path)
            barrier.wait(timeout=5)
            try:
                return invoke(local,p,chat).status
            except (ApprovalPlanError, ExecutionStopped):
                return "denied"
        with ThreadPoolExecutor(2) as threads:
            results=[threads.submit(copy_context().run,callback) for _ in range(2)]
            dispositions=sorted(f.result(timeout=10) for f in results)
    assert dispositions==["completed","denied"] and store["writes"]==1
    record_property("i4_trace",json.dumps(dict(case="concurrent",dispositions=dispositions,writes=store["writes"])))

@pytest.mark.parametrize("stage",["before_claim","after_claim","in_flight","deadline","readback"])
def test_stop_cannot_admit_new_effect_or_erase_uncertainty(tmp_path,effects,monkeypatch,stage,record_property):
    import execution_control
    from scoped_job_effect import ScopedJobEffect
    rpc,store=effects
    lane=ScopedJobEffect(tmp_path/"effect.sqlite")
    reached,released,returned=Event(),Event(),Event()

    def hold():
        reached.set()
        assert released.wait(8)
        returned.set()

    def worker():
        with owned() as (run,chat,control):
            p=preview(lane,chat)
            approve(lane,p,chat)
            state.update(run=run,chat=chat,control=control,preview=p)
            if stage=="before_claim":
                hold()
            if stage=="after_claim" or stage=="readback":
                execute=rpc.execute_kw
                def pause(db,uid,key,model,method,args,kw):
                    if model=="hr.job" and method=="search_read" and "name" in kw.get("fields",[]):
                        phase=lane._load(p["plan_ref"])["phase"]
                        if stage=="after_claim" and phase=="claimed" or stage=="readback" and phase=="acknowledged":
                            hold()
                    return execute(db,uid,key,model,method,args,kw)
                monkeypatch.setattr(rpc,"execute_kw",pause)
            try:
                return invoke(lane,p,chat)
            except ExecutionStopped:
                return None

    state={}
    if stage in ("in_flight","deadline"):
        def dispatch():
            hold()
            return True
        store["dispatch"]=dispatch
    with ThreadPoolExecutor(1) as pool:
        f=pool.submit(worker)
        try:
            assert reached.wait(6)
            service=get_events_service()
            if stage=="deadline":
                control=state["control"]
                monkeypatch.setattr(execution_control,"monotonic",lambda:control.run_deadline+1)
                with pytest.raises(ExecutionStopped):
                    control.check()
            else:
                assert service.request_execution_cancel(state["run"],state["control"])
            if stage=="before_claim":
                released.set()
            f.result(timeout=5)
            original=service.get_operation(state["run"])
            effect_possible=stage in ("in_flight","deadline","readback")
            assert original["runtime_outcome"]["status"]==("inconclusive" if effect_possible else "cancelled")
            assert store["writes"]==int(effect_possible)
            assert original["runtime_outcome"]["verified_deliverables"]==0
        finally:
            released.set()
        assert returned.wait(5)
        assert service.get_operation(state["run"])["runtime_outcome"]==original["runtime_outcome"]
    assert sum(e["event_type"] in ("runtime_outcome","execution_stopped") for e in original["events"])==1
    record_property("i4_trace",json.dumps(dict(case=stage,writes=store["writes"],
        protected=original["runtime_outcome"],remote_returned=True)))


def test_failed_durable_marker_stops_before_dispatch(tmp_path,effects,record_property):
    import sqlite3
    from scoped_job_effect import ScopedJobEffect
    _,store=effects
    path=tmp_path/"effect.sqlite"
    lane=ScopedJobEffect(path)
    with owned() as (_,chat,_):
        p=preview(lane,chat)
        approve(lane,p,chat)
        with sqlite3.connect(path) as db:
            db.execute("""CREATE TRIGGER reject_marker BEFORE UPDATE ON effects
                WHEN NEW.phase='possible_dispatch' BEGIN SELECT RAISE(ABORT,'fixture persistence failure'); END""")
        outcome=invoke(lane,p,chat)
        assert outcome.status=="failed" and outcome.phase=="claimed" and not store["writes"]
        assert json.loads(lane._load(p["plan_ref"])["plan"])["is_consumed"]
    record_property("i4_trace",json.dumps(dict(case="persistence_failure",phase=outcome.phase,writes=0)))


def install_disk_odoo(monkeypatch,store_path,journal_path,stage,ref):
    """External synthetic Odoo transport with a separate persistent business record."""
    import os
    import sqlite3
    import execution_control
    import odoo_readonly_repository
    from tests.test_schema_pinned_approvals import ApprovalRpc

    with sqlite3.connect(store_path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS job (name TEXT, successful_mutations INTEGER)")
        db.execute("INSERT INTO job SELECT 'Synthetic original',0 WHERE NOT EXISTS (SELECT * FROM job)")
    rpc=ApprovalRpc()
    rpc.models["hr.job"]=dict(rpc.models["hr.employee"])
    execute=rpc.execute_kw

    def phase():
        with sqlite3.connect(journal_path) as db:
            return db.execute("SELECT phase FROM effects WHERE plan_ref=?",(ref,)).fetchone()[0]

    def wire(db,uid,credential,model,method,args,options):
        if model=="hr.job" and method=="search_read" and "name" in options.get("fields",[]):
            if stage=="before_claim" or stage=="after_claim" and phase()=="claimed":
                os._exit(73)
            if stage=="acknowledged" and phase()=="acknowledged" or stage=="reconciliation":
                os._exit(73)
            with sqlite3.connect(store_path) as data:
                value=data.execute("SELECT name FROM job").fetchone()[0]
            return [{"id":41,"company_id":[7,"synthetic"],"name":value}]
        if model=="hr.job" and method=="write":
            assert phase()=="possible_dispatch"
            if stage=="possible":
                os._exit(73)
            with sqlite3.connect(store_path) as data:
                data.execute("UPDATE job SET name=?,successful_mutations=successful_mutations+1",
                             (args[1]["name"],))
            if stage=="mutation":
                os._exit(73)
            return True
        return execute(db,uid,credential,model,method,args,options)
    monkeypatch.setattr(rpc,"execute_kw",wire)
    for module in (execution_control,odoo_readonly_repository):
        monkeypatch.setattr(module,"controlled_rpc_proxy",lambda *a,**kw:rpc)


def recovery_child(arguments):
    import os
    from pathlib import Path
    from scoped_job_effect import ScopedJobEffect

    store_path,journal_path,stage,run,chat,ref,digest=arguments
    lane=ScopedJobEffect(Path(journal_path))
    with pytest.MonkeyPatch.context() as monkeypatch:
        install_disk_odoo(monkeypatch,store_path,journal_path,stage,ref)
        with owned(run if stage!="reconciliation" else None,chat):
            if stage=="reconciliation":
                lane.reconcile(ref,chat)
            else:
                result=lane.execute(ref,chat,digest)
                assert stage=="verified" and result.status=="completed"
    os._exit(73)


@pytest.mark.parametrize(("stage","persisted","writes","recovered"),[
    ("before_claim","not_dispatched",0,"not_dispatched"),
    ("after_claim","claimed",0,"not_dispatched"),
    ("possible","possible_dispatch",0,"inconclusive"),
    ("mutation","possible_dispatch",1,"desired_state_observed_unattributed"),
    ("acknowledged","acknowledged",1,"verified"),
    ("verified","acknowledged",1,"verified"),
    ("reconciliation","possible_dispatch",1,"desired_state_observed_unattributed"),
])
def test_process_restart_never_replays_mutation(tmp_path,monkeypatch,stage,persisted,writes,recovered,record_property):
    import sqlite3
    import subprocess
    import sys
    from scoped_job_effect import ScopedJobEffect

    business=tmp_path/"synthetic-odoo.sqlite"
    journal=tmp_path/"attempts.sqlite"
    lane=ScopedJobEffect(journal)
    install_disk_odoo(monkeypatch,business,journal,"prepare","")
    with owned() as (run,chat,_):
        p=preview(lane,chat)
        approve(lane,p,chat)
    def interrupted(at):
        # The offline runner allows this existing isolated test-child entry convention.
        cmd=[sys.executable,"-c","from tests.test_i4_scoped_effect import recovery_child; import sys; "
             "recovery_child(sys.argv[1:]) # P03_SUBPROCESS_OK",
             str(business),str(journal),at,run,chat,p["plan_ref"],p["preview_digest"]]
        result=subprocess.run(cmd,check=False,timeout=20,capture_output=True)
        assert result.returncode==73,result.stderr.decode(errors="replace")
    interrupted("mutation" if stage=="reconciliation" else stage)
    if stage=="reconciliation":
        interrupted("reconciliation")
        with sqlite3.connect(journal) as db:
            assert db.execute("SELECT COUNT(*) FROM reconciliations").fetchone()[0]==0
    reopened=ScopedJobEffect(journal)
    stored=reopened._load(p["plan_ref"])
    assert stored["phase"]==persisted
    assert json.loads(stored["plan"])["is_consumed"]==(stage!="before_claim")
    assert bool(stored["terminal"])==(stage=="verified")
    with owned(chat=chat) as (new_run,_,_):
        result=reopened.reconcile(p["plan_ref"],chat)
        event=get_events_service().get_operation(new_run)["runtime_outcome"]
        assert event["prior_run"]==run and event["disposition"]==recovered
    with sqlite3.connect(business) as db:
        assert db.execute("SELECT successful_mutations FROM job").fetchone()[0]==writes
    assert result["disposition"]==recovered
    assert reopened._load(p["plan_ref"])["terminal"]==stored["terminal"]
    record_property("i4_trace",json.dumps(dict(case="process_"+stage,phase=persisted,
       consumed=stage!="before_claim",recovered=result,synthetic_mutations=writes,exit_code=73)))

@pytest.mark.parametrize("change",["expired","record","value","permissions"])
def test_claim_checks_expiry_exact_action_and_permission(tmp_path,effects,monkeypatch,change,record_property):
    import sqlite3
    from datetime import datetime,timedelta,timezone
    import approval_plan_schema
    from approval_plan_schema import ApprovalPlanError
    from scoped_job_effect import ScopedJobEffect
    rpc,store=effects
    path=tmp_path/"effect.sqlite"
    lane=ScopedJobEffect(path)
    with owned() as (_,chat,_):
        p=preview(lane,chat)
        approve(lane,p,chat)
        ref=p["plan_ref"]
        if change=="expired":
            now=datetime.fromisoformat(p["body"]["expires_at"])+timedelta(microseconds=1)
            class Clock(datetime):
                @classmethod
                def now(cls,tz=None):
                    return now if tz==timezone.utc else now.replace(tzinfo=None)
            monkeypatch.setattr(approval_plan_schema,"datetime",Clock)
        elif change=="permissions":
            rpc.overrides["check_access_rights"]=False
        else:
            row=json.loads(lane._load(ref)["plan"])
            if change=="record":
                row["target_records"]=[42]
            else:
                row["operation_details"]["values"]["name"]="Unapproved synthetic value"
            with sqlite3.connect(path) as db:
                db.execute("UPDATE effects SET plan=? WHERE plan_ref=?",(json.dumps(row),ref))
        with pytest.raises(ApprovalPlanError):
            invoke(lane,p,chat)
        assert lane._load(ref)["attempt"] is None and not store["writes"]
    record_property("i4_trace",json.dumps(dict(case="claim_"+change,writes=0,claim_exists=False)))


def test_bound_operation_is_protected_across_disconnect_and_reattachment(tmp_path,effects,monkeypatch,record_property):
    import asyncio
    from fastapi.testclient import TestClient
    from starlette.requests import Request
    from starlette.responses import Response
    from api.common import browser_session_owner
    from api.routers.audit import stream_agent_operation_events
    import odoo_config_manager
    from scoped_job_effect import ScopedJobEffect
    from tests.conftest import TEST_WRITE_TOKEN
    from web_service import app
    _,store=effects
    lane=ScopedJobEffect(tmp_path/"effect.sqlite")
    target=scope()
    monkeypatch.setattr(odoo_config_manager,"resolve_odoo_connection",lambda connection=None:target)

    async def already_disconnected():
        return {"type":"http.disconnect"}
    request_scope={"type":"http","method":"GET","scheme":"http","path":"/","query_string":b"",
                   "headers":[(b"x-api-key",TEST_WRITE_TOKEN.encode())],"server":("testserver",80)}
    response=Response()
    principal=browser_session_owner(Request(request_scope),response)
    cookie=response.headers["set-cookie"].split(";",1)[0]
    headers={"X-API-Key":TEST_WRITE_TOKEN,"Cookie":cookie}

    async def detach(run):
        request=Request(request_scope|{"headers":[*request_scope["headers"],(b"cookie",cookie.encode())]},
                        receive=already_disconnected)
        stream=await stream_agent_operation_events(run,request)
        assert [item async for item in stream.body_iterator]==[]

    with owned(target=target,principal=principal) as (run,chat,_):
        p=preview(lane,chat)
        with closing(TestClient(app,headers=headers)) as client, closing(TestClient(app,headers={"X-API-Key":TEST_WRITE_TOKEN})) as stranger:
            path=f"/api/agents/operations/{run}"
            assert stranger.get(path).status_code==404
            before=client.get(path).json()["operation"]
            assert before["status"]=="waiting_approval" and not store["writes"]
            asyncio.run(detach(run))
            approve(lane,p,chat)
            store["ack"]=None
            assert invoke(lane,p,chat).status=="inconclusive"
            after=client.get(path).json()["operation"]
            assert after["runtime_outcome"]["status"]=="inconclusive"
            stream=client.get(path+"/stream")
            assert stream.status_code==200 and "event: operation_ended" in stream.text
            assert "inconclusive" in stream.text and "Synthetic revised" not in stream.text
            assert client.get(path).json()["operation"]["runtime_outcome"]==after["runtime_outcome"]
            assert store["writes"]==1
    record_property("i4_trace",json.dumps(dict(case="sse_reattach",before=before["status"],
        protected=after["runtime_outcome"],other_owner_http=404,writes=store["writes"])))


def test_authenticated_cancellation_projects_durable_stop(tmp_path,effects,monkeypatch,record_property):
    from fastapi.testclient import TestClient
    from starlette.requests import Request
    from starlette.responses import Response
    from api.common import browser_session_owner
    import odoo_config_manager
    from scoped_job_effect import ScopedJobEffect
    from tests.conftest import TEST_WRITE_TOKEN
    from web_service import app
    _,store=effects
    lane=ScopedJobEffect(tmp_path/"effect.sqlite")
    target=scope()
    monkeypatch.setattr(odoo_config_manager,"resolve_odoo_connection",lambda connection=None:target)
    response=Response()
    request=Request({"type":"http","scheme":"http","path":"/","headers":[(b"x-api-key",TEST_WRITE_TOKEN.encode())]})
    principal=browser_session_owner(request,response)
    cookie=response.headers["set-cookie"].split(";",1)[0]
    with owned(target=target,principal=principal) as (run,chat,_):
        p=preview(lane,chat)
        with closing(TestClient(app,headers={"X-API-Key":TEST_WRITE_TOKEN,"Cookie":cookie})) as client:
            result=Context().run(client.post,f"/api/seraj/cancel/{run}")
            assert result.status_code==200
            response=Context().run(client.get,f"/api/agents/operations/{run}")
            assert response.status_code==200,response.text
            op=response.json()["operation"]
            assert op["runtime_outcome"]["status"]=="cancelled"
        assert json.loads(lane._load(p["plan_ref"])["terminal"])["status"]=="cancelled"
        assert not store["writes"]
    record_property("i4_trace",json.dumps(dict(case="authenticated_stop",protected=op["runtime_outcome"],writes=0)))

def test_post_claim_schema_drift_prevents_gateway_dispatch(tmp_path,effects,monkeypatch,record_property):
    from scoped_job_effect import ScopedJobEffect
    rpc,store=effects
    lane=ScopedJobEffect(tmp_path/"effect.sqlite")
    with owned() as (_,chat,_):
        p=preview(lane,chat)
        approve(lane,p,chat)
        original=rpc.version
        def drift_after_gateway_authentication():
            rpc.models["hr.job"]["name"]=dict(rpc.models["hr.job"]["name"],readonly=True)
            return original()
        monkeypatch.setattr(rpc,"version",drift_after_gateway_authentication)
        result=invoke(lane,p,chat)
        assert result.status=="failed" and result.phase=="claimed"
        assert not store["writes"]
    record_property("i4_trace",json.dumps(dict(case="schema_drift_after_claim",phase=result.phase,writes=0)))

def test_deadline_after_durable_marker_before_call_is_conservative(tmp_path,effects,monkeypatch,record_property):
    import execution_control
    from scoped_job_effect import ScopedJobEffect
    _,store=effects
    lane=ScopedJobEffect(tmp_path/"effect.sqlite")
    with owned() as (_,chat,control):
        p=preview(lane,chat)
        approve(lane,p,chat)
        move=lane._advance
        def marker_and_expire(ref,attempt,before,after):
            move(ref,attempt,before,after)
            if after=="possible_dispatch":
                monkeypatch.setattr(execution_control,"monotonic",lambda:control.run_deadline+1)
        monkeypatch.setattr(lane,"_advance",marker_and_expire)
        result=invoke(lane,p,chat)
        assert result.status=="inconclusive" and result.phase=="possible_dispatch"
        assert not store["writes"] and not control.write_dispatched
    record_property("i4_trace",json.dumps(dict(case="deadline_between_marker_and_wire",
        protected=result.event_fields(),writes=0)))


def test_scoped_katib_rejects_callback_outside_claim(tmp_path,effects):
    from katib_service import KatibSecurityError, KatibService
    from scoped_job_effect import ScopedJobEffect
    _,store=effects
    lane=ScopedJobEffect(tmp_path/"effect.sqlite")
    with owned() as (_,chat,_):
        p=preview(lane,chat)
        approve(lane,p,chat)
        with pytest.raises(KatibSecurityError):
            KatibService().execute_scoped_job_rename(p["body"]["action"],p["body"]["schema"],lambda:None,lambda *a:None)
    assert not store["writes"]


def _competing_preview(lane, chat, name="Another synthetic revision"):
    from approval_plan_schema import ApprovalPlanError
    try:
        return SerajLLMService().preview_scoped_job_rename(lane, chat, 41, name)
    except ApprovalPlanError:
        return None


@pytest.mark.parametrize("reopen", [False, True])
def test_root_repeated_preview_keeps_first_plan(tmp_path, effects, reopen, record_property):
    from scoped_job_effect import ScopedJobEffect
    _, store = effects
    lane = ScopedJobEffect(tmp_path / "effect.sqlite")
    with owned() as (run, chat, _):
        first = preview(lane, chat)
        if not reopen:
            duplicate = _competing_preview(lane, chat, "Synthetic revised")
    with owned(run, chat, initialize=False):
        lane = ScopedJobEffect(lane.path)
        if reopen:
            duplicate = _competing_preview(lane, chat)
        approve(lane, first, chat)
        outcome = invoke(lane, first, chat)
        record_property("i4_trace", json.dumps(dict(case="repeat_reopened" if reopen else "repeat_active",
            duplicate_admitted=bool(duplicate), writes=store["writes"], protected=outcome.event_fields())))
        assert duplicate is None
        with lane._transaction() as db:
            assert db.execute("SELECT COUNT(*) FROM effects").fetchone()[0] == 1
        assert outcome.plan_ref == first["plan_ref"] and outcome.status == "completed"
        assert store["writes"] == 1


def test_root_concurrent_previews_have_one_owner(tmp_path, effects, record_property):
    from scoped_job_effect import ScopedJobEffect
    _, store = effects
    lane = ScopedJobEffect(tmp_path / "effect.sqlite")
    barrier = Barrier(2)
    with owned() as (run, chat, control):
        def prepare(name):
            other = ScopedJobEffect(lane.path)
            barrier.wait(timeout=5)
            return _competing_preview(other, chat, name)

        with ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(copy_context().run, prepare, name) for name in ("First option", "Second option")]
            admitted = [p for job in jobs if (p := job.result(timeout=10))]
        with lane._transaction() as db:
            refs = sorted(row[0] for row in db.execute("SELECT plan_ref FROM effects"))
        op = get_events_service().request_execution_cancel(run, control)
        record_property("i4_trace", json.dumps(dict(case="competing_previews", persisted=refs,
            protected=op["runtime_outcome"], writes=store["writes"])))
        assert len(admitted) == 1 and refs == [admitted[0]["plan_ref"]]
        assert op["runtime_outcome"]["plan_ref"] == refs[0] and not store["writes"]


@pytest.mark.parametrize("phase", ["claimed", "possible_dispatch"])
def test_root_competing_preview_cannot_redirect_stop(tmp_path, effects, monkeypatch, phase, record_property):
    from scoped_job_effect import ScopedJobEffect
    rpc, store = effects
    lane = ScopedJobEffect(tmp_path / "effect.sqlite")
    reached, release, returned = Event(), Event(), Event()

    def hold():
        reached.set()
        assert release.wait(10)
        returned.set()
        return True

    with owned() as (run, chat, control):
        p = preview(lane, chat)
        approve(lane, p, chat)
        if phase == "possible_dispatch":
            store["dispatch"] = hold
        else:
            execute = rpc.execute_kw

            def pause(db, uid, key, model, method, args, kw):
                if (method == "search_read" and "name" in kw.get("fields", []) and not reached.is_set()
                        and lane._load(p["plan_ref"])["phase"] == "claimed"):
                    hold()
                return execute(db, uid, key, model, method, args, kw)

            monkeypatch.setattr(rpc, "execute_kw", pause)

        events = get_events_service()
        with ThreadPoolExecutor(1) as pool:
            worker = pool.submit(copy_context().run, invoke, lane, p, chat)
            try:
                assert reached.wait(6)
                assert lane._load(p["plan_ref"])["phase"] == phase
                other = _competing_preview(ScopedJobEffect(lane.path), chat)
                stopped = Context().run(events.request_execution_cancel, run, control)
                protected = stopped["runtime_outcome"]
                result = worker.result(timeout=5)
            finally:
                release.set()
            assert returned.wait(5)
        current = events.get_operation(run)
        row = lane._load(p["plan_ref"])
        record_property("i4_trace", json.dumps(dict(case="owner_" + phase, duplicate_admitted=bool(other),
            protected=protected, worker=result.event_fields(), writes=store["writes"],
            durable=json.loads(row["terminal"])["status"], late_return=returned.is_set())))
        assert protected == current["runtime_outcome"] == result.event_fields()
        assert json.loads(row["terminal"])["plan_ref"] == protected["plan_ref"] == p["plan_ref"]
        assert protected["status"] == ("inconclusive" if phase == "possible_dispatch" else "cancelled")
        assert sum(e["event_type"] in ("runtime_outcome", "execution_stopped") for e in current["events"]) == 1
        assert other is None and store["writes"] == int(phase == "possible_dispatch")
        assert json.loads(row["plan"])["is_consumed"] and control.scoped_effect_writer is None


def test_root_continuation_rejects_other_plan_and_replay(tmp_path, effects, record_property):
    from approval_plan_schema import ApprovalPlanError
    from scoped_job_effect import ScopedJobEffect
    _, store = effects
    lane = ScopedJobEffect(tmp_path / "effect.sqlite")
    with owned() as (run, chat, _):
        first = preview(lane, chat)
    with owned(chat=chat):
        other = preview(lane, chat)
        approve(lane, other, chat)
    with owned(run, chat, initialize=False):
        lane = ScopedJobEffect(lane.path)
        with pytest.raises(ApprovalPlanError):
            approve(lane, other, chat)
        with pytest.raises(ApprovalPlanError):
            invoke(lane, other, chat)
        assert not store["writes"]
        approve(lane, first, chat)
        result = invoke(lane, first, chat)
        assert result.status == "completed" and result.plan_ref == first["plan_ref"]
    with owned(run, chat, initialize=False):
        with pytest.raises(ApprovalPlanError):
            invoke(lane, first, chat)
        assert lane._load(other["plan_ref"])["attempt"] is None
        assert store["writes"] == 1
        record_property("i4_trace", json.dumps(dict(case="continuation", foreign_claimed=False,
            protected=result.event_fields(), writes=store["writes"])))


def test_root_journal_reserves_preview_without_active_projection(tmp_path, effects, monkeypatch, record_property):
    import agent_events_service as audit
    from scoped_job_effect import ScopedJobEffect
    _, store = effects
    lane = ScopedJobEffect(tmp_path / "effect.sqlite")
    with owned() as (run, chat, _):
        first = preview(lane, chat)
    # Reconstruct the owned operation with a fresh synthetic audit sink and the original journal.
    monkeypatch.setattr(audit, "AGENT_OPS_LOG_FILE", tmp_path / "fresh.jsonl")
    monkeypatch.setattr(audit.AgentEventsService, "_instance", None)
    with owned(run, chat, initialize=False) as (_, _, control):
        reopened = ScopedJobEffect(lane.path)
        duplicate = _competing_preview(reopened, chat)
        approve(reopened, first, chat)
        op = Context().run(get_events_service().request_execution_cancel, run, control)
        row = reopened._load(first["plan_ref"])
        record_property("i4_trace", json.dumps(dict(case="journal_reopen", duplicate_admitted=bool(duplicate),
            protected=op.get("runtime_outcome"), durable_terminal=bool(row["terminal"]), writes=store["writes"])))
        assert duplicate is None and not store["writes"]
        assert op["runtime_outcome"]["plan_ref"] == first["plan_ref"]
        assert json.loads(row["terminal"])["status"] == "cancelled"


def test_root_owned_effect_excludes_reconciliation_and_second_store(tmp_path, effects, record_property):
    from approval_plan_schema import ApprovalPlanError
    from scoped_job_effect import ScopedJobEffect
    _, store = effects
    lane = ScopedJobEffect(tmp_path / "effect.sqlite")
    with owned() as (_, chat, _):
        prior = preview(lane, chat)
    with owned(chat=chat) as (run, _, control):
        first = preview(lane, chat)
        duplicate = _competing_preview(ScopedJobEffect(tmp_path / "other.sqlite"), chat)
        with pytest.raises(ApprovalPlanError):
            lane.reconcile(prior["plan_ref"], chat)
        record_property("i4_trace", json.dumps(dict(case="exclusive_root", duplicate_admitted=bool(duplicate),
            root_finished=control.is_finished, writes=store["writes"])))
        assert duplicate is None and not control.is_finished
        assert not get_events_service().get_operation(run).get("runtime_outcome")
        approve(lane, first, chat)
        assert invoke(lane, first, chat).status == "completed" and store["writes"] == 1


def test_root_cancel_does_not_finish_calling_operation(tmp_path, effects, record_property):
    from scoped_job_effect import ScopedJobEffect
    _, store = effects
    lane = ScopedJobEffect(tmp_path / "effect.sqlite")
    with owned() as (run, chat, control):
        first = preview(lane, chat)

        def cancel():
            with owned() as (_, _, caller):
                op = get_events_service().request_execution_cancel(run, control)
                return caller.is_finished, op["runtime_outcome"]

        finished, outcome = Context().run(cancel)
        record_property("i4_trace", json.dumps(dict(case="cancel_caller", caller_finished=finished,
            protected=outcome, writes=store["writes"])))
        assert not finished and outcome["plan_ref"] == first["plan_ref"]
        assert outcome["status"] == "cancelled" and not store["writes"]
