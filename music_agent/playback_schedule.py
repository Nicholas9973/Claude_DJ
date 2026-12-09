"""One-shot DJ requests, prepared ahead of time and played by the local runtime."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field, TypeAdapter, model_validator

from music_agent.learning.database import Database
from music_agent.models import MediaItem
from music_agent.players.base import MODES, Player

log = logging.getLogger(__name__)
MISSED_AFTER_SECONDS = 60


class PausedTrack(BaseModel):
    """The pause, speaker group and track a relative resume belongs to."""

    quiet_id: int
    rooms: list[str]
    title: str | None
    artist: str | None
    queue_position: int | None


class SupersededPause(Exception):
    """The listener changed playback before the end of a timed pause."""


class PlaybackRequest(BaseModel):
    """A prepared selection or a timed transport command. All execute through MusicTools."""

    action: Literal["play", "stop", "pause", "resume"]
    items: list[MediaItem] = Field(default_factory=list)
    mode: str = "replace"
    rooms: list[str] | str | None = None
    for_others: bool = False
    genre: str | None = None
    paused_track: PausedTrack | None = None

    @model_validator(mode="after")
    def validate_selection(self) -> PlaybackRequest:
        """A play needs a valid queue mode and music. Transport commands take no music."""
        if self.mode not in MODES or bool(self.items) != (self.action == "play"):
            raise ValueError("Invalid selection or queue mode for the scheduled action.")
        if self.paused_track and self.action != "resume":
            raise ValueError("Only a resume can belong to a timed pause.")
        return self

    def label(self) -> str:
        """Describe this request in listings and playback history."""
        if self.paused_track:
            return "Resume after timed pause"
        if not self.items:
            return self.action.capitalize()
        return f"Play {self.genre or self.items[0].title} ({len(self.items)} item(s))"


class VolumeFade(BaseModel):
    """A linear group-volume change with whole-number Sonos levels and an absolute deadline."""

    action: Literal["fade_volume"]
    start: int = Field(ge=0, le=100)
    target: int = Field(ge=0, le=100)
    minutes: int = Field(gt=0)
    started: int
    last_level: int = Field(ge=0, le=100)
    rooms: list[str]

    @model_validator(mode="after")
    def validate_timeline(self) -> VolumeFade:
        """Check that the fade has at least one step and a representable deadline."""
        if self.start == self.target:
            raise ValueError("The start and target levels are the same.")
        try:
            datetime.fromtimestamp(self.end)
        except (OverflowError, OSError, ValueError):
            raise ValueError("The fade ends outside the supported date range.") from None
        return self

    @property
    def end(self) -> int:
        """Epoch second at which the target is reached."""
        return self.started + self.minutes * 60

    def step(self, now: int) -> tuple[int, int | None]:
        """Return the level due now and the next change, rounding each deadline up to a second."""
        count = abs(self.target - self.start)
        duration = self.minutes * 60
        completed = min(count, max(0, now - self.started) * count // duration)
        if completed == count:
            return self.target, None
        level = self.start + (completed if self.target > self.start else -completed)
        next_due = self.started + ((completed + 1) * duration + count - 1) // count
        return level, next_due

    def label(self) -> str:
        """Describe this fade in the DJ's list of timers."""
        return f"Fade group volume from {self.start} to {self.target} over {self.minutes} min"


_REQUEST = TypeAdapter(PlaybackRequest | VolumeFade)
_ACTIVE_FADE = "status='pending' AND json_extract(request, '$.action')='fade_volume'"
_PAUSE_RESUME = "json_type(request, '$.paused_track')='object'"


@dataclass
class PlaybackControls:
    """Shared ordering of speaker commands, plus services available in the running DJ."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    revision: int = 0  # a person's successful command supersedes an in-flight automatic selection
    continue_plan: Callable[[], Awaitable[dict[str, Any]]] | None = None
    schedule: PlaybackSchedule | None = None

    def quiet_deadline(self, since: datetime, source: str | None, hours: float) -> datetime:
        """A timed pause has its own deadline. Ordinary stops use the household's quiet period."""
        if source == "timed_pause" and self.schedule:
            until = self.schedule.pause_until()
            if until is not None:
                return until
        return since + timedelta(hours=hours)


class PlaybackSchedule:
    """Persistent local-time requests. One runtime owns dispatch, even with multiple DJ chats."""

    def __init__(self, db: Database, dispatch: Callable[[PlaybackRequest], Awaitable[None]],
                 now: Callable[[], datetime] = datetime.now, *, player: Player | None = None,
                 lock: asyncio.Lock | None = None):
        self.db, self.dispatch, self.now = db, dispatch, now
        self.player = player
        self.lock = lock or asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._stopping = False
        db.add_schema("""
            CREATE TABLE IF NOT EXISTS scheduled_playback (
                id INTEGER PRIMARY KEY AUTOINCREMENT, due INTEGER NOT NULL, request TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN ('pending','claimed','done','failed','missed','cancelled')),
                detail TEXT
            );
            CREATE INDEX IF NOT EXISTS scheduled_playback_due ON scheduled_playback(status, due);
        """)
        db.add_check("scheduled_playback", self._validate_row)

    @staticmethod
    def _validate_row(row: dict) -> None:
        """Validate requests edited through the database page too."""
        _REQUEST.validate_json(row["request"])
        datetime.fromtimestamp(int(row["due"]))

    def add(self, at: str, request: PlaybackRequest) -> dict:
        """Save a request and confirm its ID and local date/time."""
        try:
            if "T" not in at and " " not in at:
                raise ValueError
            when = datetime.fromisoformat(at)
            due = int(when.timestamp())
            if when.tzinfo is None and datetime.fromtimestamp(due) != when.replace(microsecond=0):
                raise ValueError
        except (ValueError, OverflowError, OSError):
            raise ValueError("Give a valid local date and time in YYYY-MM-DDTHH:MM format.") from None
        if due <= self.now().timestamp():
            raise ValueError("That time has passed. Choose a future time.")
        row_id = self.db.insert("scheduled_playback", {"due": due, "request": request.model_dump_json()})
        return {"id": row_id, "scheduled_for": datetime.fromtimestamp(due).isoformat(timespec="seconds"),
                "selection": request.label()}

    def list_requests(self) -> dict:
        """Show pending requests and the most recent outcomes, including refusals."""
        def describe(row: Any) -> dict:
            request = _REQUEST.validate_json(row["request"])
            out = {"id": row["id"], "at": datetime.fromtimestamp(row["due"]).isoformat(timespec="seconds"),
                   "selection": request.label(), "status": row["status"], "detail": row["detail"]}
            if isinstance(request, VolumeFade):
                out["ends_at"] = datetime.fromtimestamp(request.end).isoformat(timespec="seconds")
            return out
        return {"pending": [describe(r) for r in self.db.query(
                    "SELECT * FROM scheduled_playback WHERE status='pending' ORDER BY due,id")],
                "recent": [describe(r) for r in self.db.query(
                    "SELECT * FROM scheduled_playback WHERE status!='pending' ORDER BY due DESC,id DESC LIMIT 10")]}

    def cancel(self, request_id: int) -> dict:
        """Cancel only a still-pending action."""
        if not self.db.execute("UPDATE scheduled_playback SET status='cancelled' WHERE id=? AND status='pending'",
                               (request_id,)):
            raise ValueError("That request is no longer pending.")
        return {"cancelled": request_id}

    def cancel_pause_resumes(self) -> None:
        """A newer transport request supersedes only timers created by a timed pause."""
        self.db.execute(f"UPDATE scheduled_playback SET status='cancelled', detail='Playback changed' "
                        f"WHERE status='pending' AND {_PAUSE_RESUME}")

    def pause_until(self) -> datetime | None:
        """The deadline of the current timed pause, including a resume being dispatched."""
        rows = self.db.query(f"SELECT MAX(due) AS due FROM scheduled_playback "
                             f"WHERE status IN ('pending','claimed') AND {_PAUSE_RESUME}")
        return datetime.fromtimestamp(rows[0]["due"]) if rows[0]["due"] is not None else None

    def has_fade(self) -> bool:
        """Whether the listener is controlling the group volume over time."""
        return bool(self.db.query(f"SELECT 1 FROM scheduled_playback WHERE {_ACTIVE_FADE} LIMIT 1"))

    def cancel_fades(self, reason: str) -> None:
        """Retire the group fade when another volume command takes over."""
        self.db.execute(f"UPDATE scheduled_playback SET status='cancelled', detail=? WHERE {_ACTIVE_FADE}", (reason,))

    def save_fade(self, fade: VolumeFade) -> dict:
        """Replace an earlier fade atomically, exposing one cancellable ID for the entire timeline."""
        _, due = fade.step(fade.started)
        with self.db.transaction() as conn:
            conn.execute(f"UPDATE scheduled_playback SET status='cancelled',detail='Replaced by a new fade' "
                         f"WHERE {_ACTIVE_FADE}")
            row_id = conn.execute("INSERT INTO scheduled_playback(due,request) VALUES(?,?)",
                                  (due, fade.model_dump_json())).lastrowid
        return {"id": row_id, "selection": fade.label(),
                "ends_at": datetime.fromtimestamp(fade.end).isoformat(timespec="seconds")}

    async def _advance_fade(self, row: Any, fade: VolumeFade) -> None:
        """Apply one absolute level, catching up directly when the clock or service resumes."""
        async with self.lock:
            if not self.db.query("SELECT 1 FROM scheduled_playback WHERE id=? AND status='pending' AND due=?",
                                 (row["id"], row["due"])):
                return
            now = int(self.now().timestamp())
            status, detail = "done", None
            try:
                if now > fade.end + MISSED_AFTER_SECONDS:
                    status = "missed"
                else:
                    current = await asyncio.to_thread(self.player.now_playing)
                    if sorted(current.rooms) != sorted(fade.rooms) or current.volume != fade.last_level:
                        status, detail = "cancelled", "The group's volume or rooms changed."
                    else:
                        level, next_due = fade.step(now)
                        if fade.target < fade.start:
                            level = min(level, fade.last_level)  # a temporary safety cap may already have lowered it
                        applied = await asyncio.to_thread(self.player.set_volume, level)
                        if next_due is not None:
                            fade.last_level = applied
                            self.db.execute("UPDATE scheduled_playback SET due=?,request=? WHERE id=? AND status='pending'",
                                            (next_due, fade.model_dump_json(), row["id"]))
                            return
                        detail = f"Finished at volume {applied}."
            except Exception as exc:
                status, detail = "failed", str(exc)
                log.exception("Volume fade #%d failed", row["id"])
            self.db.execute("UPDATE scheduled_playback SET status=?,detail=? WHERE id=? AND status='pending'",
                            (status, detail, row["id"]))

    async def run_due(self) -> None:
        """Claim before touching speakers so restarts and competing ticks never replay a command."""
        now = self.now().timestamp()
        for row in self.db.query("SELECT * FROM scheduled_playback WHERE status='pending' AND due <= ? ORDER BY due,id",
                                 (now,)):
            try:
                request = _REQUEST.validate_json(row["request"])
            except ValueError as exc:
                self.db.execute("UPDATE scheduled_playback SET status='failed',detail=? WHERE id=? AND status='pending'",
                                (str(exc), row["id"]))
                continue
            if isinstance(request, VolumeFade):
                await self._advance_fade(row, request)
                continue
            if self.now().timestamp() - row["due"] > MISSED_AFTER_SECONDS:
                self.db.execute("UPDATE scheduled_playback SET status='missed' WHERE id=? AND status='pending'",
                                (row["id"],))
                continue
            if not self.db.execute("UPDATE scheduled_playback SET status='claimed',detail='Dispatch began; "
                                   "delivery unconfirmed' WHERE id=? AND status='pending'",
                                   (row["id"],)):
                continue
            try:
                await self.dispatch(request)
                status, detail = "done", None
            except SupersededPause as exc:
                status, detail = "cancelled", str(exc)
            except Exception as exc:
                status, detail = "failed", str(exc)
                log.exception("Scheduled playback #%d failed", row["id"])
            self.db.execute("UPDATE scheduled_playback SET status=?,detail=? WHERE id=?", (status, detail, row["id"]))

    def start(self) -> None:
        """Start the clock alongside the main DJ service."""
        if not self._task or self._task.done():
            self._stopping = False
            self._task = asyncio.create_task(self._loop(), name="scheduled-playback")

    async def _loop(self) -> None:
        while not self._stopping:
            try:
                await self.run_due()
            except Exception:
                log.exception("Could not check the DJ schedule")
            await asyncio.sleep(1)

    async def stop(self) -> None:
        """Stop the clock. Unclaimed future requests remain in SQLite."""
        if self._task:
            self._stopping = True
            await self._task
            self._task = None
