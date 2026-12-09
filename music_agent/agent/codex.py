"""ChatGPT subscription backend using the Codex app-server's stdio protocol."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import tempfile
import time
from collections import deque
from collections.abc import AsyncIterator
from pathlib import Path

from claude_agent_sdk import SdkMcpTool
from jsonschema import Draft7Validator

from music_agent.agent.events import CodexResult, Event
from music_agent.config import CODEX_DEFAULT


def _executable() -> str:
    override = os.environ.get("MUSIC_AGENT_CODEX")
    if override:
        return override
    binary = shutil.which("codex.exe") or shutil.which("codex")
    if binary:
        return binary
    if os.name == "nt":
        # A GUI launched from Explorer may not inherit the VS Code terminal's PATH.
        candidates = list((Path.home() / ".vscode/extensions").glob("openai.chatgpt-*/bin/windows-*/codex.exe"))
        if candidates:
            return str(max(candidates, key=lambda p: p.stat().st_mtime))
    raise RuntimeError("Install the Codex CLI, then run 'codex login' and sign in with ChatGPT.")


# Disable built-in capabilities at process startup. Thread creation also disables inherited MCP registrations.
_CONFIG = {
    "model_provider": '"openai"', "forced_login_method": '"chatgpt"', "mcp_servers": "{}",
    "web_search": '"disabled"', "project_doc_max_bytes": "0",
    **{f"features.{name}": "false" for name in (
        "shell_tool", "unified_exec", "apps", "plugins", "hooks", "multi_agent", "multi_agent_v2",
        "browser_use", "computer_use", "image_generation", "code_mode", "view_image", "memories", "goals",
    )},
}


class CodexServer:
    """A private app-server process with one reader and at most one outstanding client request."""

    def __init__(self):
        self.proc: asyncio.subprocess.Process | None = None
        self.directory: tempfile.TemporaryDirectory | None = None
        self.pending: deque[dict] = deque()
        self.sequence = 0

    async def open(self) -> None:
        """Start the installed Codex CLI and check its login type without handling credentials."""
        binary = _executable()
        self.directory = tempfile.TemporaryDirectory(prefix="music-dj-")
        flags = [arg for key, value in _CONFIG.items() for arg in ("-c", f"{key}={value}")]
        env = {k: v for k, v in os.environ.items() if k not in ("CODEX_API_KEY", "OPENAI_API_KEY")}
        try:
            self.proc = await asyncio.create_subprocess_exec(
                binary, "app-server", *flags, cwd=self.directory.name, env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                limit=8 * 1024 * 1024, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except OSError as exc:
            raise RuntimeError(f"Could not start Codex. Check the CLI installation. {exc}") from exc
        await self.request("initialize", {"clientInfo": {"name": "music_dj", "title": "Music DJ", "version": "1"},
                                          "capabilities": {"experimentalApi": True}})
        await self.send({"method": "initialized"})
        account = (await self.request("account/read", {})).get("account")
        if not account or account.get("type") != "chatgpt":
            raise RuntimeError("Run 'codex login' and choose Sign in with ChatGPT to use your subscription.")

    async def send(self, message: dict) -> None:
        """Write one JSON-RPC message."""
        self.proc.stdin.write(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
        await self.proc.stdin.drain()

    async def read(self) -> dict:
        """Read a complete message, or report a stopped server."""
        line = await self.proc.stdout.readline()
        if not line:
            raise RuntimeError("Codex stopped responding. Check that the installed CLI supports app-server.")
        return json.loads(line)

    async def request(self, method: str, params: dict) -> dict:
        """Call an RPC method, preserving any events that arrive before its response."""
        self.sequence += 1
        await self.send({"id": self.sequence, "method": method, "params": params})
        try:
            async with asyncio.timeout(45):
                while True:
                    msg = await self.read()
                    if "method" in msg:
                        self.pending.append(msg)
                    elif msg.get("id") == self.sequence:
                        if "error" in msg:
                            raise RuntimeError(f"Codex {method} failed: {msg['error'].get('message', 'unknown error')}")
                        return msg["result"]
        except TimeoutError as exc:
            raise RuntimeError(f"Codex timed out during {method}.") from exc

    async def close(self) -> None:
        """End the private process, including any interrupted turn."""
        try:
            if self.proc is not None:
                if self.proc.returncode is None:
                    self.proc.kill()
                await self.proc.communicate()
        finally:
            self.proc = None
            self.pending.clear()
            if self.directory:
                self.directory.cleanup()
                self.directory = None


async def available_models() -> list[dict[str, str]]:
    """List visible models from the signed-in Codex installation for the System page."""
    server = CodexServer()
    try:
        await server.open()
        models = _items(server, "model/list", {"modelProvider": "openai"})
        return [{"value": f"codex:{m['model']}", "label": m.get("displayName") or m["model"]}
                async for m in models if not m.get("hidden")]
    finally:
        await server.close()


async def _items(server: CodexServer, method: str, params: dict) -> AsyncIterator[dict]:
    """Read every page of a Codex inventory."""
    cursor = None
    while True:
        page = await server.request(method, {**params, "cursor": cursor})
        for item in page["data"]:
            yield item
        cursor = page.get("nextCursor")
        if not cursor:
            return


class CodexSession:
    """One tool-limited Codex thread. Only handlers from the role's registry are callable."""

    def __init__(self, tools: list[SdkMcpTool], max_turns: int):
        self.tools = {tool.name: tool for tool in tools}
        self.max_turns = max_turns
        self.server = CodexServer()
        self.thread = ""
        self.model = ""
        self.tokens = {}

    async def start(self, selection: str, prompt: str) -> None:
        """Open an ephemeral thread with no execution environment and only role-specific dynamic tools."""
        await self.server.open()
        # Codex merges MCP tables by name. An empty table alone can leave user or managed servers enabled.
        config = (await self.server.request("config/read", {}))["config"]
        disabled = {name: {"enabled": False} for name in config.get("mcp_servers", {})}
        response = await self.server.request("thread/start", {
            "modelProvider": "openai", "model": None if selection == CODEX_DEFAULT else selection.removeprefix("codex:"),
            "baseInstructions": prompt, "environments": [], "ephemeral": True,
            "config": {"mcp_servers": disabled},
            "approvalPolicy": "never", "sandbox": "read-only", "allowProviderModelFallback": False,
            "dynamicTools": [{"type": "function", "name": t.name, "description": t.description,
                              "inputSchema": t.input_schema, "deferLoading": False} for t in self.tools.values()],
        })
        if response["thread"].get("environments") != []:
            raise RuntimeError("Update Codex to a version that supports threads without environment access.")
        self.thread = response["thread"]["id"]
        self.model = response["model"]
        async for server in _items(self.server, "mcpServerStatus/list", {"threadId": self.thread}):
            if server.get("tools") or server.get("resources") or server.get("resourceTemplates"):
                raise RuntimeError(f"Codex could not disable the external server '{server['name']}' for this role.")

    async def close(self) -> None:
        """Release this conversation."""
        await self.server.close()

    async def _run_tool(self, name: str, args: dict) -> tuple[str, bool]:
        tool = self.tools.get(name)
        if tool is None:
            return "Unknown tool for this role.", True
        invalid = next(Draft7Validator(tool.input_schema).iter_errors(args), None)
        if invalid is not None:
            return f"Invalid arguments: {invalid.message}", True
        result = await tool.handler(args)
        return result["content"][0]["text"], bool(result.get("is_error"))

    async def ask(self, text: str) -> AsyncIterator[Event]:
        """Run one turn, dispatching music tools locally and returning the same events as Claude."""
        started = time.monotonic()
        turn = await self.server.request("turn/start", {"threadId": self.thread,
            "input": [{"type": "text", "text": text}], "environments": []})
        turn_id = turn["turn"]["id"]
        calls = 0
        before = self.tokens.copy()
        try:
            async with asyncio.timeout(600):
                while True:
                    msg = self.server.pending.popleft() if self.server.pending else await self.server.read()
                    method, p = msg.get("method"), msg.get("params", {})
                    if "id" in msg:
                        if (method != "item/tool/call" or p.get("threadId") != self.thread
                                or p.get("turnId") != turn_id or p.get("namespace")):
                            await self.server.send({"id": msg["id"], "error": {"code": -32601,
                                                   "message": "Only this role's music tools are available."}})
                            continue
                        calls += 1
                        if calls > self.max_turns:
                            raise RuntimeError("Codex reached the configured music tool call limit.")
                        name, args = p["tool"], p["arguments"]
                        yield Event("tool_call", name, args if isinstance(args, dict) else {})
                        output, failed = await self._run_tool(name, args)
                        await self.server.send({"id": msg["id"], "result": {"success": not failed,
                            "contentItems": [{"type": "inputText", "text": output}]}})
                        yield Event("tool_result", name, output, is_error=failed)
                    elif p.get("threadId") == self.thread:
                        if method == "turn/completed" and p["turn"]["id"] == turn_id:
                            outcome = p["turn"]
                            if outcome["status"] != "completed":
                                raise RuntimeError((outcome.get("error") or {}).get("message") or
                                                   f"Codex turn {outcome['status']}.")
                            break
                        if p.get("turnId") != turn_id:
                            continue
                        if method == "thread/tokenUsage/updated":
                            self.tokens = p["tokenUsage"]["total"]
                        elif method == "item/completed" and p["item"]["type"] == "agentMessage":
                            yield Event("text", data=p["item"]["text"])
        except TimeoutError as exc:
            raise RuntimeError("Codex timed out waiting for a reply.") from exc
        usage = {"input_tokens": self.tokens.get("inputTokens", 0) - before.get("inputTokens", 0),
                 "output_tokens": self.tokens.get("outputTokens", 0) - before.get("outputTokens", 0)}
        yield Event("done", data=CodexResult(1, round(1000 * (time.monotonic() - started)),
                                             usage if self.tokens else None))
