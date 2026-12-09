"""The long-running service that every front-end shares.

One ``Runtime`` owns the speakers, memory and playback watcher (via ``App``),
the Discord bot, the orchestrator (which follows the day plan), and any number
of named conversations with Claude. The GUI and the Discord bot are just two
ways of talking to it, so they see the same speakers and the same memory and
never run two watchers.

The orchestrator talks to two conversations of its own: ``"orchestrator"``
(the agent that decides the style) and ``"auto-dj"`` (a DJ whose plays are
recorded with source ``"auto"``, so they don't count as the person's choice).

To add a new front-end, give it a ``Runtime`` and use ``conversation(name, role)``
for its own chat with Claude, and ``tools`` / ``curator`` for direct, AI-free
controls with the same validation the agents get.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from music_agent.agent.curator_tools import CuratorTools
from music_agent.agent.describe import describe_call, describe_result
from music_agent.agent.session import Event, MusicAgent
from music_agent.agent.tools import MusicTools
from music_agent.app import App
from music_agent.discord_bot import BotRunner
from music_agent.orchestrator import Orchestrator
from music_agent.playback_schedule import PlaybackSchedule

log = logging.getLogger(__name__)

AgentFactory = Callable[..., MusicAgent]  # (app, role="dj", **extras) -> agent; MusicAgent itself fits
ORCHESTRATOR, AUTO_DJ = "orchestrator", "auto-dj"   # the orchestrator's own conversations
HISTORY_LIMIT = 100  # messages kept per conversation for the GUI


class Conversation:
    """One named conversation with Claude, safe to use from several requests.

    Requests run one at a time. Each request runs in its own task, so it
    finishes (and is recorded) even if whoever asked stops listening, e.g.
    the browser tab is closed mid-reply.

    Args:
        name: Label, e.g. ``"gui"``.
        agent: The conversation with Claude.

    Attributes:
        history: Messages so far, oldest first: ``{"role": "user", "text"}``
            and ``{"role": "agent", "text", "steps", ...}``.
    """

    def __init__(self, name: str, agent: MusicAgent):
        self.name = name
        self.agent = agent
        self.history: list[dict[str, Any]] = []
        self._lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()

    @property
    def busy(self) -> bool:
        """True while a request is being handled."""
        return self._lock.locked()

    async def ask(self, text: str) -> AsyncIterator[dict[str, Any]]:
        """Send a request and stream what happens as plain dicts.

        Args:
            text: The person's message.

        Yields:
            ``{"type": "tool_call" | "tool_result" | "text" | "done" | "error", ...}``.
        """
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        task = asyncio.create_task(self._run(text, queue), name=f"conversation-{self.name}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        while (item := await queue.get()) is not None:
            yield item

    async def reset(self) -> None:
        """Start a fresh conversation (the taste profile is kept)."""
        async with self._lock:
            await self.agent.reset()
            self.history.clear()

    async def close(self) -> None:
        """Disconnect from Claude."""
        await self.agent.close()

    async def _run(self, text: str, queue: asyncio.Queue) -> None:
        """Handle one request, feeding events to ``queue`` and recording them in ``history``."""
        async with self._lock:
            self._remember({"role": "user", "text": text, "time": _now()})
            reply: dict[str, Any] = {"role": "agent", "text": "", "steps": [], "time": _now()}
            started = time.monotonic()
            try:
                async for event in self.agent.ask(text):
                    item = event_to_dict(event)
                    if item["type"] in ("tool_call", "tool_result"):
                        reply["steps"].append(item)
                    elif item["type"] == "text":
                        reply["text"] = f"{reply['text']}\n\n{item['text']}".strip()
                    elif item["type"] == "done":
                        reply.update(cost_usd=item["cost_usd"], error=item["error"])
                    queue.put_nowait(item)
            except Exception as exc:  # a broken session shouldn't poison the next request
                log.exception("Conversation %s failed", self.name)
                reply["error"] = str(exc)
                queue.put_nowait({"type": "error", "message": str(exc)})
                with contextlib.suppress(Exception):
                    await self.agent.reset()
            finally:
                reply["seconds"] = round(time.monotonic() - started, 1)
                self._remember(reply)
                queue.put_nowait(None)

    def _remember(self, message: dict[str, Any]) -> None:
        """Append to history, keeping it bounded."""
        self.history.append(message)
        del self.history[:-HISTORY_LIMIT]


class Runtime:
    """Everything that runs for as long as the program runs.

    Args:
        app: Shared parts (speakers, memory, watcher, ...).
        agent_factory: Makes a conversation with Claude; replaced in tests.

    Attributes:
        tools: Direct controls (no Claude), with the same safety rules and
            validation the agent gets.
        curator: Direct taste and playlist editing (no Claude), as the curator does it.
        bot: The Discord bot's lifecycle.
        orchestrator: Follows the day plan in the background (see ``start``).
        log_file: Where this process logs, if anywhere (shown in the GUI).
    """

    def __init__(self, app: App, agent_factory: AgentFactory = MusicAgent):
        self.app = app
        self._agent_factory = agent_factory
        self.tools = MusicTools(app.config, app.player, app.provider, memory=app.memory,
                                weather=app.weather, watcher=app.watcher, playlists=app.playlists, controls=app.controls)
        self.tools.source = "gui"
        self.curator = CuratorTools(self.tools, app.trackinfo)
        self.bot = BotRunner(app, agent_factory)
        self.orchestrator = Orchestrator(app, self._run_orchestrator)
        self.started_at = datetime.now()
        self.log_file: Path | None = None
        self._conversations: dict[str, Conversation] = {}

    def conversation(self, name: str, role: str = "dj") -> Conversation:
        """Return the named conversation, creating it on first use.

        Args:
            name: Any label; each name is a separate chat with Claude.
            role: Agent for a new conversation: ``"dj"``, ``"curator"`` or ``"orchestrator"``.
        """
        if name not in self._conversations:
            extras = {"ask_dj": self.ask_dj} if role == "orchestrator" else {}
            agent = self._agent_factory(self.app, role=role, **extras)
            if name == AUTO_DJ:
                agent.tools.source = "auto"     # its plays aren't the person's choice, and it can't start a quiet
            self._conversations[name] = Conversation(name, agent)
        return self._conversations[name]

    async def ask_dj(self, request: str) -> dict[str, Any]:
        """Send the orchestrator's request to its DJ and collect what happened.

        Returns:
            ``{"reply", "steps", "error"}``.
        """
        return await _collect(self.conversation(AUTO_DJ, role="dj"), request)

    async def _run_orchestrator(self, message: str) -> dict[str, Any]:
        """Wake the orchestrator agent with a fresh conversation (and a fresh DJ), so each run stays cheap."""
        orchestrator = self.conversation(ORCHESTRATOR, role="orchestrator")
        auto_dj = self.conversation(AUTO_DJ, role="dj")
        auto_dj.agent.tools.auto_revision = self.orchestrator.check_revision
        await orchestrator.reset()
        await auto_dj.reset()
        return await _collect(orchestrator, message)

    async def continue_day_plan(self) -> dict[str, Any]:
        """Release manual quiet and immediately ask the orchestrator for the current slot's music."""
        async with self.app.controls.lock:
            self.app.controls.revision += 1
            if self.app.controls.schedule:
                self.app.controls.schedule.cancel_pause_resumes()
            revision = self.app.controls.revision
        result = await self.orchestrator.check(continue_plan=True, requested_revision=revision)
        return {"action": result["action"], "note": result.get("error") or result.get("reply") or result["reason"]}

    async def start(self, orchestrate: bool = True, dispatch_schedule: bool | None = None) -> None:
        """Start background work: the playback watcher, and the orchestrator.

        Args:
            orchestrate: Also follow the day plan. Only one process should
                (a test GUI started with ``--no-bot`` doesn't).
            dispatch_schedule: Run the one-shot playback clock. Defaults to orchestrate.
        """
        if self.app.watcher:
            self.app.watcher.start()
        if (dispatch_schedule if dispatch_schedule is not None else orchestrate) and self.app.memory:
            if self.app.controls.schedule is None:
                scheduled = MusicTools(self.app.config, self.app.player, self.app.provider, memory=self.app.memory,
                                       watcher=self.app.watcher, controls=self.app.controls)
                scheduled.source = "dj"
                self.app.controls.schedule = PlaybackSchedule(self.app.memory.db, scheduled.run_scheduled,
                                                              player=self.app.player, lock=self.app.controls.lock)
            self.app.controls.schedule.start()
        if orchestrate:
            self.app.controls.continue_plan = self.continue_day_plan
            self.orchestrator.start()

    async def stop(self) -> None:
        """Stop the orchestrator, the bot, the conversations and the watcher."""
        self.app.controls.continue_plan = None
        if self.app.controls.schedule:
            await self.app.controls.schedule.stop()
            self.app.controls.schedule = None
        await self.orchestrator.stop()
        await self.bot.stop()
        for conv in self._conversations.values():
            with contextlib.suppress(Exception):
                await conv.close()
        if self.app.watcher:
            await self.app.watcher.stop()


def event_to_dict(event: Event) -> dict[str, Any]:
    """Turn an agent event into JSON-friendly data with a one-line summary.

    Args:
        event: From ``MusicAgent.ask``.

    Returns:
        A dict with ``type`` plus fields for that type.
    """
    if event.kind == "tool_call":
        return {"type": "tool_call", "name": event.name, "input": event.data,
                "summary": describe_call(event.name, event.data or {})}
    if event.kind == "tool_result":
        return {"type": "tool_result", "is_error": event.is_error, "summary": describe_result(event.data)}
    if event.kind == "text":
        return {"type": "text", "text": event.data.strip()}
    turn = event.data
    result = getattr(turn, "result", None)
    return {
        "type": "done",
        "cost_usd": getattr(turn, "cost_usd", None),
        "turns": getattr(result, "num_turns", None),
        "error": getattr(result, "subtype", "error") if event.is_error else None,
    }


async def _collect(conv: Conversation, text: str) -> dict[str, Any]:
    """Ask a conversation something and gather the reply, one-line steps and any error."""
    out: dict[str, Any] = {"reply": "", "steps": [], "error": None}
    async for item in conv.ask(text):
        if item["type"] in ("tool_call", "tool_result"):
            out["steps"].append(item["summary"])
        elif item["type"] == "text":
            out["reply"] = f"{out['reply']}\n{item['text']}".strip()
        elif item["type"] == "done" and item.get("error"):
            out["error"] = item["error"]
        elif item["type"] == "error":
            out["error"] = item["message"]
    return out


def _now() -> str:
    """Local time as ISO text, for history entries."""
    return datetime.now().isoformat(timespec="seconds")
