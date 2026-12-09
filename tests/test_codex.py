"""Exercise the Codex protocol and both providers through the real GUI chat route, offline."""

import json
import sqlite3
from collections import deque

import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock
from fastapi.testclient import TestClient

from music_agent.agent import codex, session
from music_agent.agent.server import ROLE_TOOLS
from music_agent.gui.server import create_app
from music_agent.learning.memory import Memory
from music_agent.runtime import Runtime
from tests.fakes import run
from tests.test_session import _app


class ScriptedServer:
    def __init__(self):
        self.pending = deque()
        self.sent = []
        self.closed = False

    async def open(self):
        pass

    async def close(self):
        self.closed = True

    async def send(self, message):
        self.sent.append(message)

    async def request(self, method, params):
        if method == "config/read":
            return {"config": {"mcp_servers": {"personal": {}}}}
        if method == "mcpServerStatus/list":
            return {"data": [], "nextCursor": None}
        if method == "thread/start":
            assert params["environments"] == [] and params["sandbox"] == "read-only"
            assert params["approvalPolicy"] == "never" and params["modelProvider"] == "openai"
            assert params["ephemeral"] and not params["allowProviderModelFallback"]
            assert params["config"]["mcp_servers"] == {"personal": {"enabled": False}}
            self.names = [t["name"] for t in params["dynamicTools"]]
            assert params["baseInstructions"]
            return {"model": params["model"] or "gpt-test", "thread": {"id": "T", "environments": []}}
        assert method == "turn/start" and params["environments"] == []
        turn = {"id": "R", "status": "completed"}
        common = {"threadId": "T", "turnId": "R"}
        if "add_preference" in self.names:
            tool, args = "add_preference", {"kind": "artist", "subject": "Nina Simone", "sentiment": "like"}
        elif "ask_dj" in self.names:
            tool, args = "ask_dj", {"request": "Some jazz"}
        else:
            tool, args = "play_tracks", {"tracks": [{"artist": "Miles Davis", "title": "So What"}], "genre": "jazz"}
        self.pending.extend([
            {"id": 8, "method": "item/tool/call", "params": {**common, "tool": "shell", "arguments": {}}},
            {"id": 9, "method": "item/tool/call", "params": {**common, "tool": tool, "arguments": args}},
            {"method": "item/completed", "params": {**common, "item": {"type": "agentMessage", "text": "OK"}}},
            {"method": "turn/completed", "params": {"threadId": "T", "turn": turn}},
        ])
        return {"turn": turn}


class ScriptedClaude:
    def __init__(self, options):
        self.options = options

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def query(self, text):
        pass

    async def receive_response(self):
        yield AssistantMessage(content=[TextBlock(text="Claude here")], model=self.options.model)
        yield ResultMessage(subtype="success", duration_ms=10, duration_api_ms=9, is_error=False,
                            num_turns=1, session_id="C", total_cost_usd=0.01)


def test_gui_switches_live_conversation_and_shares_taste(tmp_path, monkeypatch):
    servers = []

    def server():
        servers.append(ScriptedServer())
        return servers[-1]

    monkeypatch.setattr(codex, "CodexServer", server)
    monkeypatch.setattr(session, "ClaudeSDKClient", ScriptedClaude)
    app = _app()
    app.config.agent.log_dir = str(tmp_path)
    rt = Runtime(app)
    with TestClient(create_app(rt)) as client:
        def ask(role):
            response = client.post("/api/chat", json={"conversation": role, "text": "Hello"})
            return [json.loads(line) for line in response.text.splitlines()]

        assert ask("curator")[0]["text"] == "Claude here"
        assert client.put("/api/agents/curator/model", json={"model": "codex:gpt-test"}).status_code == 200
        events = ask("curator")
        assert events[-1]["type"] == "done" and events[-1]["cost_usd"] is None
        assert servers[0].names == list(ROLE_TOOLS["curator"])
        assert not servers[0].sent[0]["result"]["success"] and servers[0].sent[1]["result"]["success"]
        assert "Nina Simone" in str(run(rt.tools.get_context())["taste"])
        assert rt.conversation("dj").agent.model == "sonnet"
        client.put("/api/agents/curator/model", json={"model": None})
        assert ask("curator")[0]["text"] == "Claude here" and servers[0].closed
        entries = [json.loads(line) for line in (tmp_path / "agent.jsonl").read_text(encoding="utf-8").splitlines()]
        assert [e["provider"] for e in entries] == ["claude", "codex", "claude"]
        assert entries[1]["model"] == "gpt-test" and entries[1]["tool_calls"][1]["tool"] == "add_preference"


def test_day_plan_gpt_calls_the_auto_dj_on_its_selected_provider(tmp_path, monkeypatch):
    monkeypatch.setattr(codex, "CodexServer", ScriptedServer)
    monkeypatch.setattr(session, "ClaudeSDKClient", ScriptedClaude)
    app = _app()
    app.config.agent.log_dir = str(tmp_path)
    rt = Runtime(app)
    app.memory.set_agent_model("orchestrator", "codex")

    async def play():
        try:
            result = await rt._run_orchestrator("Start the morning slot")
            assert not result["error"] and "Claude here" in str(result["steps"])
            app.memory.set_agent_model("dj", "codex:gpt-test")
            result = await rt._run_orchestrator("Start the evening slot")
            assert not result["error"]
            played = app.memory.last_play()
            assert played["source"] == "auto" and played["title"] == "So What"
        finally:
            await rt.stop()

    run(play())


@pytest.mark.parametrize("role", ROLE_TOOLS)
def test_codex_exposes_only_role_tools_and_bounds_calls(role, monkeypatch, tmp_path):
    server = ScriptedServer()
    monkeypatch.setattr(codex, "CodexServer", lambda: server)
    agent = session.MusicAgent(_app(), role=role, model="codex")
    agent.config.agent.max_turns = 1
    agent.log_path = tmp_path / "agent.jsonl"

    async def ask():
        return [event async for event in agent.ask("test")]

    with pytest.raises(RuntimeError, match="call limit"):
        run(ask())
    assert server.names == list(ROLE_TOOLS[role]) and server.closed
    assert len(server.sent) == 1 and not server.sent[0]["result"]["success"]


def test_codex_requires_chatgpt_login(monkeypatch):
    server = codex.CodexServer()

    async def start_process(*args, **kwargs):
        assert "OPENAI_API_KEY" not in kwargs["env"]
        assert 'forced_login_method="chatgpt"' in args
        assert "mcp_servers={}" in args and 'web_search="disabled"' in args

    async def request(method, params):
        return {"account": {"type": "apiKey"}} if method == "account/read" else {}

    async def send(_msg):
        pass

    monkeypatch.setenv("OPENAI_API_KEY", "dummy")
    monkeypatch.setattr(codex, "_executable", lambda: "codex")
    monkeypatch.setattr(codex.asyncio, "create_subprocess_exec", start_process)
    monkeypatch.setattr(server, "request", request)
    monkeypatch.setattr(server, "send", send)
    try:
        with pytest.raises(RuntimeError, match="Sign in with ChatGPT"):
            run(server.open())
    finally:
        run(server.close())


def test_codex_refuses_to_send_prompts_if_external_tools_remain(monkeypatch):
    class ExtraTools(ScriptedServer):
        async def request(self, method, params):
            if method == "mcpServerStatus/list":
                if params["cursor"] is None:
                    return {"data": [], "nextCursor": "next"}
                return {"data": [{"name": "personal", "tools": {"shell": {}}}]}
            assert method != "turn/start"
            return await super().request(method, params)

    server = ExtraTools()
    monkeypatch.setattr(codex, "CodexServer", lambda: server)
    agent = session.MusicAgent(_app(), model="codex")
    with pytest.raises(RuntimeError, match="could not disable"):
        run(agent.start())
    assert server.closed


def test_existing_db_keeps_selections_and_accepts_gpt_after_restart(tmp_path):
    path = tmp_path / "music.db"
    with sqlite3.connect(path) as old:
        old.execute("""CREATE TABLE agent_models (id INTEGER PRIMARY KEY, ts TEXT NOT NULL,
                    role TEXT NOT NULL UNIQUE CHECK (role IN ('dj', 'curator')),
                    model TEXT NOT NULL CHECK (model IN ('haiku', 'sonnet', 'opus')))""")
        old.execute("INSERT INTO agent_models VALUES (1, '2025-01-01', 'dj', 'haiku')")
    memory = Memory(path)
    memory.set_agent_model("orchestrator", "codex:gpt-test")
    with pytest.raises(ValueError):
        memory.db.update_row("agent_models", 1, {"model": "codex:"})
    memory.db.close()
    reopened = Memory(path)
    assert reopened.agent_model("dj") == "haiku" and reopened.agent_model("orchestrator") == "codex:gpt-test"
    reopened.db.close()
