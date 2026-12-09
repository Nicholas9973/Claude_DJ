"""Messages shared by the agent backends and the GUI, Discord and terminal."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from claude_agent_sdk import ResultMessage


@dataclass
class Event:
    """A tool call, tool result, text block or completed turn."""

    kind: str
    name: str = ""
    data: Any = None
    is_error: bool = False


@dataclass
class CodexResult:
    """Completion metadata for one Codex request, in the units used by the request log."""

    num_turns: int
    duration_ms: int
    usage: dict[str, int] | None = None
    is_error: bool = False
    subtype: str = "success"


@dataclass
class Turn:
    """A request, the music tools it called, and its reply and usage."""

    prompt: str
    tool_calls: list[dict] = field(default_factory=list)
    reply: str = ""
    result: ResultMessage | CodexResult | None = None
    cost_usd: float | None = None
