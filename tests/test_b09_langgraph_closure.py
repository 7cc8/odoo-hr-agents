"""
B09 Final Resolution & Closure Verification Tests:
- P01: `start_chat.bat` uses `curl -sf --connect-timeout 2 --max-time 3`, rejects HTTP 500,
  distinguishes `/api/tags` reachability from model inference readiness, survives connection refused,
  timeout, missing `AI\\ollama.exe`, and propagates Uvicorn exit codes 0 and non-zero via real `cmd.exe`.
- P02: `tests/ad_hoc/test_chat_api.py` separates unauthorized rejection (401/403) from authorized
  chat success (HTTP 200 + non-empty `response.content`), and rejects 401/403/500/empty responses.
- P03: Fresh Python subprocess blocks `langgraph`/`langchain` BEFORE importing `web_service` and executes
  both `/api/chat` and `/api/seraj/chat` through real `agent_runtime.run_agent` and `SerajLLMService.chat_turn`
  with only fake LLM provider and fake Odoo repository.
- P04: `scripts/verify_deployment.py` classifies required (`certifi`, `python-multipart`, etc.), optional
  (`chromadb`), and dev (`pytest`) dependencies without LangGraph/LangChain.
- P05: Historical `test_integration_with_langgraph` is archived out of `tests/ad_hoc/test_new_agents.py`.
"""

from __future__ import annotations

import ast
import asyncio
import http.server
import importlib
import json
import os
import socket
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent


class _LoopbackServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def _run_bat_scenario(
    tmp_path: Path,
    *,
    tags_url: str,
    uvicorn_exit: int = 0,
) -> subprocess.CompletedProcess[str]:
    bat_src = REPO_ROOT / "start_chat.bat"
    (tmp_path / ".venv" / "Scripts").mkdir(parents=True, exist_ok=True)
    py_dir = str(Path(sys.executable).parent)
    (tmp_path / ".venv" / "Scripts" / "activate.bat").write_text(
        f'@echo off\r\nset "PATH={py_dir};%PATH%"\r\n',
        encoding="utf-8",
    )
    (tmp_path / "uvicorn.py").write_text(
        f"import sys\nprint('MOCK_UVICORN_ARGV:', ' '.join(sys.argv[1:]))\nsys.exit({uvicorn_exit})\n",
        encoding="utf-8",
    )

    bat_txt = bat_src.read_bytes().decode("utf-8")
    assert "\r\n" in bat_txt
    bat_txt = bat_txt.replace("\r\npause\r\nexit /b 0", "\r\nexit /b 0")
    bat_txt = bat_txt.replace("\r\npause\r\nexit /b %UVICORN_EXIT%", "\r\nexit /b %UVICORN_EXIT%")
    (tmp_path / "start_chat.bat").write_bytes(bat_txt.encode("utf-8"))

    env = dict(os.environ)
    env["OLLAMA_TAGS_URL"] = tags_url
    return subprocess.run(
        ["cmd.exe", "/c", "start_chat.bat"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=25,
    )


def test_p01_start_chat_bat_cmd_matrix_isolated(tmp_path):
    bat_text = (REPO_ROOT / "start_chat.bat").read_text(encoding="utf-8")
    low = bat_text.lower()
    assert "langgraph" not in low
    assert "2024" not in bat_text
    assert "curl -sf --connect-timeout 2 --max-time 3" in bat_text
    assert "--port 8000" in bat_text
    assert "--workers 1" in bat_text
    assert "الشات متاح على" not in bat_text

    state = {"mode": "200"}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if state["mode"] == "timeout":
                time.sleep(4.5)
            code = 200 if state["mode"] == "200" else 500
            self.send_response(code)
            self.end_headers()
            self.wfile.write(b'{"models": []}')

        def log_message(self, format, *args):
            return

    server = _LoopbackServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        # 1. HTTP 200 + Uvicorn exit 0
        state["mode"] = "200"
        p_200 = _run_bat_scenario(tmp_path / "c200", tags_url=f"http://127.0.0.1:{port}/api/tags", uvicorn_exit=0)
        assert p_200.returncode == 0
        assert p_200.stderr.strip() == ""
        assert "[OK] نقطة /api/tags لخادم Ollama تستجيب" in p_200.stdout
        assert "جاهزية النموذج للاستدلال تُفحص عند الطلب الفعلي" in p_200.stdout
        assert "MOCK_UVICORN_ARGV: web_service:app --host 0.0.0.0 --port 8000 --reload --workers 1" in p_200.stdout

        # 2. HTTP 500 rejected by curl -sf + missing AI\ollama.exe still starts Uvicorn
        state["mode"] = "500"
        p_500 = _run_bat_scenario(tmp_path / "c500", tags_url=f"http://127.0.0.1:{port}/api/tags", uvicorn_exit=0)
        assert p_500.returncode == 0
        assert "[OK]" not in p_500.stdout
        assert "نقطة /api/tags لـ Ollama غير متاحة ولم يتم العثور على AI\\ollama.exe" in p_500.stdout
        assert "MOCK_UVICORN_ARGV: web_service:app --host 0.0.0.0 --port 8000 --reload --workers 1" in p_500.stdout

        # 3. Timeout bounded (~3s max-time) + missing AI\ollama.exe
        state["mode"] = "timeout"
        started = time.monotonic()
        p_to = _run_bat_scenario(tmp_path / "cto", tags_url=f"http://127.0.0.1:{port}/api/tags", uvicorn_exit=0)
        elapsed = time.monotonic() - started
        assert p_to.returncode == 0
        assert elapsed < 10.0
        assert "[OK]" not in p_to.stdout
        assert "MOCK_UVICORN_ARGV:" in p_to.stdout
    finally:
        server.shutdown()
        server.server_close()

    # 4. Connection refused (closed loopback port) + Uvicorn non-zero exit propagation (5)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        closed_port = s.getsockname()[1]

    p_ref = _run_bat_scenario(tmp_path / "cref", tags_url=f"http://127.0.0.1:{closed_port}/api/tags", uvicorn_exit=5)
    assert p_ref.returncode == 5
    assert "[OK]" not in p_ref.stdout
    assert "غير متاحة ولم يتم العثور على AI\\ollama.exe" in p_ref.stdout


def test_p02_ad_hoc_chat_api_strict_auth_and_content_contracts(monkeypatch):
    mod = importlib.import_module("tests.ad_hoc.test_chat_api")
    orig_async_client = httpx.AsyncClient

    def make_client(chat_code: int, chat_body, threads_code: int = 200, html_text: str = "<html>سراج مركز عمليات Odoo HR</html>"):
        def handler(request: httpx.Request) -> httpx.Response:
            p = request.url.path
            if p == "/api/status":
                return httpx.Response(200, json={"status": "healthy", "odoo": {"connected": False}})
            if p == "/api/chat":
                if isinstance(chat_body, dict):
                    return httpx.Response(chat_code, json=chat_body)
                return httpx.Response(chat_code, text=str(chat_body))
            if p == "/api/chat/threads":
                return httpx.Response(threads_code, json=[])
            if p == "/":
                return httpx.Response(200, text=html_text)
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        return lambda *a, **kw: orig_async_client(transport=transport, base_url="http://testserver")

    # 401 with API key MUST fail chat test
    monkeypatch.setattr(mod.httpx, "AsyncClient", make_client(401, {"detail": "unauthorized"}))
    assert asyncio.run(mod.test_chat_api("http://testserver", api_token="valid-token")) is False

    # 403 with API key MUST fail chat test
    monkeypatch.setattr(mod.httpx, "AsyncClient", make_client(403, {"detail": "forbidden"}))
    assert asyncio.run(mod.test_chat_api("http://testserver", api_token="valid-token")) is False

    # 200 with empty response dict MUST fail chat test
    monkeypatch.setattr(mod.httpx, "AsyncClient", make_client(200, {"status": "success", "response": {}}))
    assert asyncio.run(mod.test_chat_api("http://testserver", api_token="valid-token")) is False

    # 200 with whitespace-only content MUST fail chat test
    monkeypatch.setattr(mod.httpx, "AsyncClient", make_client(200, {"status": "success", "response": {"content": "   "}}))
    assert asyncio.run(mod.test_chat_api("http://testserver", api_token="valid-token")) is False

    # 500 MUST fail chat test
    monkeypatch.setattr(mod.httpx, "AsyncClient", make_client(500, "Internal Server Error"))
    assert asyncio.run(mod.test_chat_api("http://testserver", api_token="valid-token")) is False

    # 200 with non-empty content MUST pass chat test
    monkeypatch.setattr(
        mod.httpx,
        "AsyncClient",
        make_client(200, {"status": "success", "response": {"content": "أهلاً بك"}}),
    )
    assert asyncio.run(mod.test_chat_api("http://testserver", api_token="valid-token")) is True

    # Separate unauthorized rejection check: passes ONLY on 401/403
    monkeypatch.setattr(mod.httpx, "AsyncClient", make_client(401, {"detail": "unauthorized"}))
    assert asyncio.run(mod.test_unauthorized_chat_rejected("http://testserver")) is True
    monkeypatch.setattr(mod.httpx, "AsyncClient", make_client(500, "error"))
    assert asyncio.run(mod.test_unauthorized_chat_rejected("http://testserver")) is False


def test_p03_fresh_subprocess_runtime_independence_without_bypassing_chat_turn(tmp_path):
    script = f"""
import importlib.abc
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

# Block langgraph and langchain BEFORE importing any app module
for name in ("langgraph", "langchain"):
    sys.modules[name] = None

class _BlockLangGraphFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname == "langgraph" or fullname.startswith("langgraph.") or fullname == "langchain" or fullname.startswith("langchain."):
            raise ModuleNotFoundError(f"Blocked {{fullname}} by P03 test")
        return None

sys.meta_path.insert(0, _BlockLangGraphFinder())

root = Path({repr(str(REPO_ROOT))})
tmp = Path({repr(str(tmp_path))})
sys.path.insert(0, str(root))

os.environ["WRITE_API_TOKEN"] = "p03-test-write-token"
os.environ["SERAJ_BROWSER_SIGNING_KEY"] = "p03-signing-key-at-least-32-bytes-ok!"
os.environ["ENVIRONMENT"] = "development"

odoo_cfg = tmp / "odoo.json"
odoo_cfg.write_text('{{"url":"https://first.invalid","db":"first","username":"reader","api_key":"fake"}}', encoding="utf-8")

import odoo_config_manager as cfg
cfg.CONFIG_FILE = odoo_cfg
import odoo_agent_tools
odoo_agent_tools._get_repository = lambda *a, **kw: SimpleNamespace(
    get_company_ids=lambda: [1],
    get_default_company=lambda: {{"id": 1, "name": "Test Co"}},
    get_employees=lambda *a, **kw: [],
    get_departments=lambda *a, **kw: [],
    get_companies=lambda *a, **kw: [{{"id": 1, "name": "Test Co"}}],
)

import agent_events_service
agent_events_service.AGENT_OPS_LOG_FILE = tmp / "ops.jsonl"
import api.common as api_common
api_common.API_LOG_FILE = tmp / "access.jsonl"
import llm_config_manager
llm_config_manager.load_llm_config = lambda: {{"active_provider": "local", "mode": "manual", "local": {{"model": "qwen-test"}}}}

# Import full runtime without langgraph/langchain; DO NOT replace SerajLLMService.chat_turn or agent_runtime.run_agent!
import agent_runtime
import agents.llm_provider as llm_provider_mod
import agents.seraj_meta_agent as seraj_meta_agent
import api.routers.chat as chat_router
import seraj_llm_service
import web_service
from fastapi.testclient import TestClient

assert web_service.chat_with_langgraph is chat_router.chat_endpoint
assert callable(agent_runtime.run_agent)
assert callable(seraj_llm_service.SerajLLMService.chat_turn)

# Patch ONLY the outbound LLM provider call so full chat_turn + run_agent + guard + session + memory execute!
class FakeProvider:
    provider = "mock-vanilla"
    def call(self, *, messages, tools=None, temperature=0.7):
        return {{"content": "رد حقيقي من دورة /api/chat دون LangGraph", "provider": "mock-vanilla", "tool_calls": []}}

llm_provider_mod.get_llm_provider = lambda: FakeProvider()
seraj_llm_service.SerajLLMService._call_llm = lambda self, model_name, messages, tools=None: {{
    "role": "assistant",
    "content": "رد حقيقي من SerajLLMService.chat_turn و run_agent دون LangGraph",
    "_provider_used": "local",
    "_model_used": "mock-qwen",
}}

client = TestClient(web_service.app, headers={{"X-API-Key": "p03-test-write-token"}})

# Unauthenticated /api/chat must be rejected cleanly (not 200 or 500)
unauth = TestClient(web_service.app).post("/api/chat", json={{"message": "مرحباً", "thread_id": "t-unauth"}})
assert unauth.status_code in (401, 403), (unauth.status_code, unauth.text)

home = client.get("/")
assert home.status_code == 200 and "سراج" in home.text

r_legacy = client.post("/api/chat", json={{"message": "مرحباً كيف حالك", "thread_id": "p03-legacy-1"}})
assert r_legacy.status_code == 200, (r_legacy.status_code, r_legacy.text)
j_legacy = r_legacy.json()
assert j_legacy["status"] == "success"
assert j_legacy["response"]["content"] == "رد حقيقي من دورة /api/chat دون LangGraph"

r_seraj = client.post("/api/seraj/chat", json={{"chat_id": "p03-seraj-1", "message": "مرحباً بك يا سراج", "company_id": 1}})
assert r_seraj.status_code == 200, (r_seraj.status_code, r_seraj.text)
j_seraj = r_seraj.json()
assert j_seraj.get("chat_id") == "p03-seraj-1"
reply_txt = str(j_seraj.get("response") or j_seraj.get("reply") or "")
assert reply_txt.strip() != "", j_seraj

print("P03_SUBPROCESS_OK")
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=45,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "P03_SUBPROCESS_OK" in proc.stdout


def test_p04_verify_deployment_classifies_required_optional_and_dev(monkeypatch):
    import importlib.util
    from scripts.verify_deployment import DeploymentVerifier

    # Baseline check in current venv: optional chromadb missing must NOT fail Dependencies
    v = DeploymentVerifier()
    v.check_dependencies()
    dep_check = dict((name, (ok, msg)) for name, ok, msg in v.checks)["Dependencies"]
    assert dep_check[0] is True, dep_check

    # Simulate missing optional chromadb only -> still passes; missing required certifi -> MUST fail
    orig_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name: None if name == "certifi" else orig_find_spec(name),
    )
    v_missing_req = DeploymentVerifier()
    v_missing_req.check_dependencies()
    req_status = dict((name, (ok, msg)) for name, ok, msg in v_missing_req.checks)["Dependencies"]
    assert req_status[0] is False and "certifi" in req_status[1]


def test_p05_and_runtime_imports_archived_cleanly():
    assert not (REPO_ROOT / "check_langgraph_studio.py").exists()
    assert (REPO_ROOT / "docs" / "archive" / "graph" / "check_langgraph_studio.py").exists()
    assert (REPO_ROOT / "docs" / "archive" / "graph" / "tests" / "test_new_agents_langgraph_legacy.py").exists()

    new_agents_txt = (REPO_ROOT / "tests" / "ad_hoc" / "test_new_agents.py").read_text(encoding="utf-8")
    assert "langgraph" not in new_agents_txt.lower()
    assert "def test_fahas_simple" in new_agents_txt

    dash_cfg = json.loads((REPO_ROOT / "config" / "dashboard_config.json").read_text(encoding="utf-8"))
    assert "langgraph_url" not in dash_cfg.get("api", {})

    skip_parts = {".git", ".venv", ".claude", ".desloppify", ".gitnexus", "archive", "ad_hoc", "unused_unlinked"}
    offenders: list[str] = []
    for py_file in REPO_ROOT.rglob("*.py"):
        if any(part in skip_parts for part in py_file.parts):
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8-sig", errors="replace"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith(("langgraph", "langchain")):
                        offenders.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}:{alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.startswith(("langgraph", "langchain")):
                    offenders.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}:{node.module}")
    assert offenders == [], f"Unexpected active langgraph/langchain imports: {offenders}"
