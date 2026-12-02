from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import odoo_config_manager as config
from approval_plan_schema import ApprovalPlan, ApprovalPlanError


@pytest.fixture
def profiles(monkeypatch):
    first = {"url": "https://a.example.invalid", "db": "db-a", "username": "agent-a", "api_key": "fixture-a"}
    second = {"url": "https://b.example.invalid", "db": "db-b", "username": "agent-b", "api_key": "fixture-b"}
    active = {"config": first}
    monkeypatch.setattr(config, "get_active_odoo_config", lambda: active["config"])
    return first, second, active


@pytest.fixture
def telegram(profiles, monkeypatch):
    from bot import callbacks, domain_wizards

    drafts = domain_wizards.ACTIVE_CONTRACT_WIZARDS
    monkeypatch.delitem(drafts, "10", raising=False)
    monkeypatch.setattr(callbacks, "get_tb_symbol", lambda *_: None)
    reads, previews = [], []
    names = {"db-a": "موظف في أ", "db-b": "موظف في ب"}

    class Repository:
        def search_employee_candidates(self, _query, limit):
            db = config.current_odoo_scope().config["db"]
            reads.append(db)
            return [{"id": 15, "name": names[db]}, {"id": 42, "name": "نتيجة ثانية"}]

    def dry_run(**values):
        previews.append((config.current_odoo_scope().config["db"], values["employee_id"]))
        return SimpleNamespace(is_valid=True, approval_token="fixture-approval", employee_name=names["db-a"],
                               employee_id=15, nationality_text_ar="سعودي", contract_type_name="دائم",
                               basic_wage=8000, housing_allowance=2000, transportation_allowance=800,
                               total_package=10800, gosi_contributory_wage=10000, gosi_employee_deduction=950,
                               net_estimated_salary=9850, statutory_article="مثال", warnings=[])

    monkeypatch.setattr(domain_wizards, "OdooReadonlyRepository", Repository)
    monkeypatch.setattr(domain_wizards, "get_contract_service_for_bot", lambda: SimpleNamespace(dry_run_contract=dry_run))
    bot = Mock()

    def callback(data, user=7):
        callbacks.handle_callback_dispatch(bot, 10, user, "المشغّل", 81, "test-callback", data)

    def message(text, user=7):
        return domain_wizards.handle_contract_wizard_step(bot, 10, user, "المشغّل", text, 82)

    def choose_employee():
        callback("contract:prompt")
        assert message("موظف")
        return bot.send_message.call_args.kwargs["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

    yield SimpleNamespace(callback=callback, message=message, choose=choose_employee, drafts=drafts,
                          previews=previews, reads=reads, bot=bot)
    drafts.pop("10", None)


@pytest.mark.parametrize("after_click", [False, True])
def test_telegram_same_numeric_id_cannot_cross_database(telegram, profiles, after_click):
    choice = telegram.choose()
    assert telegram.reads == ["db-a"]
    if after_click:
        telegram.callback(choice)
        assert telegram.drafts["10"]["employee_id"] == 15
    _, second, active = profiles
    active["config"] = second
    if not after_click:
        telegram.callback(choice)
        assert "employee_id" not in telegram.drafts["10"]
    assert telegram.message("8000 2000 800")
    assert not telegram.previews and telegram.reads == ["db-a"]
    assert "10" not in telegram.drafts


def test_telegram_company_and_legacy_drafts_are_rejected(telegram):
    initial = config.resolve_odoo_connection()
    with config.use_odoo_scope(replace(initial, company_id=11)):
        telegram.callback(telegram.choose())
    with config.use_odoo_scope(replace(initial, company_id=22)):
        telegram.message("8000 2000 800")
    assert not telegram.previews
    telegram.drafts["10"] = {"mode": "contract_details", "employee_id": 15, "user_id": "7"}
    assert telegram.message("8000 2000 800")
    assert not telegram.previews and "10" not in telegram.drafts


def test_telegram_legitimate_draft_continues_with_its_owner(telegram):
    choice = telegram.choose()
    telegram.callback(choice, user=8)
    assert "employee_id" not in telegram.drafts["10"]
    telegram.callback(choice)
    assert telegram.drafts["10"]["employee_id"] == 15
    telegram.message("8000 2000 800", user=8)
    assert not telegram.previews
    assert telegram.message("8000 2000 800")
    assert telegram.previews == [("db-a", 15)]


@pytest.mark.parametrize("company", [None, 11])
def test_katib_pins_every_step_after_validation(profiles, monkeypatch, schema_rpc, company):
    from agents import katib_agent

    _, second, active = profiles
    calls = []

    class Gateway:
        def __init__(self, *, db, url, login, password):
            self.db = db
            self.url = url
            self.login = login
            self._password = password
            self.uid = 21

        def write_employee(self, record_id, _values, context=None):
            scope = config.current_odoo_scope()
            calls.append((self.db, scope.company_id, record_id))
            active["config"] = second
            return True

        def read_record(self, model, record_id, fields):
            assert config.current_odoo_scope().config["db"] == self.db == "db-a"
            assert config.current_odoo_scope().company_id == (company or 7)
            return {"id": record_id, "name": "مثال", "company_id": [company or 7, "Fixture"]}

    monkeypatch.setattr(katib_agent, "OdooWriteGateway", Gateway)
    monkeypatch.setattr(katib_agent, "ALLOWED_TEST_DBS", {"db-a", "db-b"})
    agent = katib_agent.KatibAgent()
    scope = replace(config.resolve_odoo_connection(), company_id=company)
    with config.use_odoo_scope(scope) if company is not None else nullcontext():
        plan = agent.plan(agent.perceive({"action_type": "update", "record_id": 15, "values": {"name": "مثال"}}))
        approved = ApprovalPlan.create("update", "hr.employee", [15], {"values": {"name": "مثال"}}, "operator")
        approved.approve("operator")
        approved.save()
        plan["approval_plan_id"] = approved.plan_id
        plan["steps"].append(plan["steps"][-1].copy())
        assert not agent.execute(plan)["success"]
        assert not calls
        plan["steps"].pop()
        result = agent.execute(plan)
    assert result["success"]
    assert calls == [("db-a", company or 7, 15)]
    assert config.current_odoo_scope() is None
    assert config.resolve_odoo_connection().config["db"] == "db-b"


@pytest.mark.parametrize("direction", ["old", "changed"])
def test_katib_rejects_unbound_or_stale_action_before_gateway(profiles, monkeypatch, direction):
    from agents.katib_agent import KatibAgent

    _, second, active = profiles
    agent = KatibAgent()
    gateway = Mock()
    monkeypatch.setattr(agent, "_get_gateway", gateway)
    action = {"action_type": "update", "record_id": 15, "values": {"name": "مثال"}}
    plan = agent.plan(agent.perceive(action))
    gateway.reset_mock(side_effect=True)
    gateway.side_effect = AssertionError("gateway must never be reached during invalid execution")
    if direction == "changed":
        action["connection_identity"] = plan["connection_identity"]
        active["config"] = second
    else:
        plan.pop("connection_identity")

    assert not agent.execute(plan)["success"]
    assert not agent.execute_approved_action(action)["ok"]
    gateway.assert_not_called()


def test_persisted_approval_refuses_wrong_destination_without_consuming(profiles, monkeypatch, schema_rpc):
    import katib_service

    first, second, active = profiles
    plan = ApprovalPlan.create("update", "hr.employee", [15], {"values": {"name": "مثال"}}, "operator")
    plan.save()
    active["config"] = second
    with pytest.raises(ApprovalPlanError):
        ApprovalPlan.load(plan.plan_id).approve("operator")
    active["config"] = first
    plan.approve("operator")
    plan.save()

    service = katib_service.KatibService()
    execute = Mock(return_value={"ok": True})
    monkeypatch.setattr(service, "_execute_bound_action", execute)
    active["config"] = second
    action = {"plan_id": plan.plan_id, "action_type": "update", "record_id": 15}
    with pytest.raises(katib_service.KatibSecurityError):
        service.execute_approved_action(action)
    execute.assert_not_called()
    assert not ApprovalPlan.load(plan.plan_id).is_consumed

    active["config"] = first
    assert service.execute_approved_action(action)["ok"]
    execute.assert_called_once()
    assert ApprovalPlan.load(plan.plan_id).is_consumed


def test_seraj_readback_uses_same_scope_as_approved_katib_call(profiles, schema_rpc):
    from seraj_llm_service import SerajLLMService
    from seraj_session_manager import SerajSessionManager

    _, second, active = profiles
    chat_id = "synthetic-a02-readback"
    manager = SerajSessionManager.get_instance()
    manager.reset_session(chat_id)
    targets = []
    writer, reader = Mock(), Mock()
    def execute(action):
        targets.append(("write", config.current_odoo_scope().config["db"], action["record_id"]))
        active["config"] = second
        return {"ok": True}
    def verify(**kwargs):
        targets.append(("read", config.current_odoo_scope().config["db"], kwargs["record_id"]))
        return {"verified": True, "state": "archived"}
    writer.execute_approved_action.side_effect = execute
    reader.verify_record_status.side_effect = verify
    service = SerajLLMService(api_key="fixture-llm", fahas_agent=reader, katib_agent=writer)
    approved = ApprovalPlan.create("archive", "hr.employee", [15], {}, chat_id)
    approved.save()
    manager.get_session(chat_id).pending_action = {
        "plan_id": approved.plan_id, "action_type": "archive", "record_id": 15, "model": "hr.employee",
        "connection_identity": config.resolve_odoo_connection().target_identity,
    }
    try:
        assert "تمت الأرشفة" in service.chat_turn("تأكيد", chat_id=chat_id)
        assert targets == [("write", "db-a", 15), ("read", "db-a", 15)]
    finally:
        manager.reset_session(chat_id)

def test_katib_gateways_pass_the_bound_company_to_odoo(profiles, monkeypatch):
    import odoo_delete_gateway
    import odoo_write_gateway

    first, _, _ = profiles
    scope = replace(config.resolve_odoo_connection(), company_id=31)
    common = Mock()
    common.version.return_value = {}
    common.authenticate.return_value = 1
    write_models, delete_models = Mock(), Mock()
    write_models.execute_kw.return_value = True
    delete_models.execute_kw.return_value = True
    monkeypatch.setattr(odoo_write_gateway, "ALLOWED_WRITE_DBS", {"db-a"})
    monkeypatch.setattr(odoo_delete_gateway, "ALLOWED_TEST_DBS", {"db-a"})
    kwargs = {"url": first["url"], "db": first["db"], "login": first["username"], "password": first["api_key"], "common": common}
    write_gateway = odoo_write_gateway.OdooWriteGateway(**kwargs, models=write_models)
    delete_gateway = odoo_delete_gateway.OdooDeleteGateway(**kwargs, models=delete_models)
    with config.use_odoo_scope(scope):
        write_gateway.write_employee(15, {"active": False}, context={"allowed_company_ids": [99], "lang": "ar"})
        delete_gateway.delete_single_record("hr.employee", 15)
    assert write_models.execute_kw.call_args.args[-1]["context"] == {"allowed_company_ids": [31], "lang": "ar"}
    assert delete_models.execute_kw.call_args.args[-1]["context"] == {"allowed_company_ids": [31]}


def test_seraj_does_not_write_or_readback_an_unbound_old_plan(profiles):
    from seraj_llm_service import SerajLLMService
    from seraj_session_manager import SerajSessionManager

    chat_id = "synthetic-a02-old-plan"
    manager = SerajSessionManager.get_instance()
    manager.reset_session(chat_id)
    writer, reader = Mock(), Mock()
    service = SerajLLMService(api_key="fixture-llm", fahas_agent=reader, katib_agent=writer)
    session = manager.get_session(chat_id)
    session.pending_action = {"plan_id": "old-target", "action_type": "archive", "record_id": 15}
    try:
        assert "أعد إنشاء المعاينة" in service.chat_turn("تأكيد", chat_id=chat_id)
        assert session.pending_action is None
        writer.execute_approved_action.assert_not_called()
        reader.verify_record_status.assert_not_called()
    finally:
        manager.reset_session(chat_id)
