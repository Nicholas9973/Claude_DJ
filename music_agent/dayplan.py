"""The day plan: a rough outline of what music you want when, read by the orchestrator.

It lives in ``day_plan.local.toml`` when present at startup, otherwise in
``day_plan.toml`` (project root). You can edit it by hand, on the
GUI's Day page, or through the curator. Times can be fixed (``"13:00"``) or
relative to when you wake up or go to bed (``"wake"``, ``"wake+90m"``,
``"sleep-1h"``), so a later weekend wake-up moves the morning with it.

A bedtime earlier than wake-up means after midnight (``sleep = "01:00"``). The
hours after midnight then still belong to the evening before: its parts of the
day, its bedtime and whether it was a weekday or the weekend.

The file is read again on every check, so edits apply straight away.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from music_agent.config import PROJECT_ROOT


def default_plan_path(root: Path = PROJECT_ROOT) -> Path:
    """Use the household's private copy for both reads and edits when present."""
    private = root / "day_plan.local.toml"
    return private if private.is_file() else root / "day_plan.toml"


DAY_PLAN_PATH = default_plan_path()
DAYS = ("all", "weekdays", "weekend")
_RELATIVE = re.compile(r"^(wake|sleep)\s*(?:([+-])\s*(\d+)\s*(h|m|min)?)?$")

HEADER = """\
# The day plan: a rough outline of the music you want through the day.
# The orchestrator reads it every few minutes and asks the DJ for fitting music.
# Edit it here, on the GUI's Day page, or ask the curator. Changes apply at the next check.
#
# Times are "HH:MM", or relative to waking up / going to bed: "wake", "wake+90m", "sleep-1h".
# A bedtime earlier than wake-up is after midnight (sleep = "01:00" = 1 am the next night).
# A slot lasts until the next one starts. days = "all", "weekdays" or "weekend".
# At bedtime (sleep), the day plan's own music fades out and stops; music you chose is left alone.
# quiet = true means: don't start music then (music already playing is left alone).
# rooms = ["Night"] plays only there (leave it out for the default rooms).
#
# Volume: morning_volume is where the volume is reset each morning (at the first check after
# waking up). After that, a part's volume_change (e.g. +3 or -2) is added to whatever the volume
# is when that part begins, so your own adjustments are kept. Capped by [safety] in config.toml.
"""


@dataclass
class Slot:
    """One part of the day.

    Attributes:
        start: ``"HH:MM"``, or ``"wake"`` / ``"sleep"`` with an optional offset
            like ``"+90m"`` or ``"-1h"``.
        mood: What you want then, in your own words (the rougher the better).
        days: ``"all"``, ``"weekdays"`` or ``"weekend"``.
        rooms: Only these rooms; empty for the default.
        quiet: Don't start music during this slot.
        volume_change: Added to the volume when this part begins (e.g. +3,
            -2), on top of any change you made yourself; 0 leaves it.
    """

    start: str
    mood: str = ""
    days: str = "all"
    rooms: list[str] = field(default_factory=list)
    quiet: bool = False
    volume_change: int = 0


@dataclass
class DayPlan:
    """The whole outline plus the orchestrator's settings.

    Attributes:
        enabled: The orchestrator runs only when this is true.
        wake: When you get up on weekdays, ``"HH:MM"``.
        sleep: Weekday bedtime: no music is started after it, and the
            orchestrator's own music fades out. Earlier than ``wake`` means
            after midnight (Friday night counts as a weekday).
        weekend_wake: Wake-up on Saturday and Sunday.
        weekend_sleep: Bedtime on Saturday and Sunday.
        check_every_minutes: How often the speakers are checked (cheap; Claude
            is only asked when something needs doing).
        quiet_after_stop_hours: After you stop or pause the music, stay quiet this long.
        respect_requests_minutes: Music you asked for yourself isn't replaced
            when a new slot starts until it is this old.
        morning_volume: The volume is reset to this each morning (plus the
            changes of any parts already begun); None never resets it.
        slots: The parts of the day.
    """

    enabled: bool = False
    wake: str = "08:00"
    sleep: str = "23:00"
    weekend_wake: str = "09:30"
    weekend_sleep: str = "23:30"
    check_every_minutes: int = 5
    quiet_after_stop_hours: float = 3
    respect_requests_minutes: int = 120
    morning_volume: int | None = None
    slots: list[Slot] = field(default_factory=list)

    # ------------------------------------------------------------ reading the plan
    def is_weekend(self, day: date) -> bool:
        """Saturday or Sunday."""
        return day.weekday() >= 5

    def wake_sleep(self, day: date) -> tuple[time, time]:
        """Wake-up and bedtime on this day, as clock times (bedtime may be after midnight)."""
        if self.is_weekend(day):
            return parse_clock(self.weekend_wake), parse_clock(self.weekend_sleep)
        return parse_clock(self.wake), parse_clock(self.sleep)

    def window(self, day: date) -> tuple[datetime, datetime]:
        """When this day's waking hours start and end; the end is the next date if bedtime is after midnight."""
        wake, sleep = self.wake_sleep(day)
        return datetime.combine(day, wake), at_bedtime(day, wake, sleep)

    def plan_day(self, now: datetime) -> date:
        """The day of the plan ``now`` belongs to: yesterday until a bedtime after midnight, else today."""
        yesterday = now.date() - timedelta(days=1)
        return yesterday if now < self.window(yesterday)[1] else now.date()

    def slots_for(self, day: date) -> list[tuple[datetime, Slot]]:
        """The slots that apply on this day with their start moments, earliest first."""
        wake, sleep = self.wake_sleep(day)
        weekend = self.is_weekend(day)
        out = [(resolve_at(s.start, day, wake, sleep), s) for s in self.slots
               if s.days == "all" or (s.days == "weekend") == weekend]
        return sorted(out, key=lambda pair: pair[0])

    def awake(self, now: datetime) -> bool:
        """Between wake-up and bedtime."""
        wake, sleep = self.window(self.plan_day(now))
        return wake <= now < sleep

    def current(self, now: datetime) -> tuple[datetime, Slot] | None:
        """The slot in effect now (the first one before it starts), or None outside waking hours."""
        if not self.awake(now):
            return None
        slots = self.slots_for(self.plan_day(now))
        started = [pair for pair in slots if pair[0] <= now]
        return started[-1] if started else (slots[0] if slots else None)

    def volume_changes_until(self, now: datetime) -> int:
        """The sum of the day's ``volume_change`` of every part that has begun by ``now``."""
        if not self.awake(now):
            return 0
        return sum(s.volume_change for t, s in self.slots_for(self.plan_day(now)) if t <= now)

    def upcoming(self, now: datetime) -> tuple[datetime, Slot] | None:
        """The next slot to start before this day's bedtime, if any."""
        day = self.plan_day(now)
        sleep = self.window(day)[1]
        return next(((t, s) for t, s in self.slots_for(day) if now < t < sleep), None)

    def today(self, now: datetime) -> dict[str, Any]:
        """Today's outline in plain data: wake, sleep and each slot with its time."""
        day = self.plan_day(now)
        wake, sleep = self.wake_sleep(day)
        current = self.current(now)
        return {
            "date": day.strftime("%A %Y-%m-%d"), "weekend": self.is_weekend(day),
            "wake": f"{wake:%H:%M}", "sleep": f"{sleep:%H:%M}",
            "slots": [{"time": f"{t:%H:%M}", **slot_dict(s), "now": current is not None and current[1] is s}
                      for t, s in self.slots_for(day)],
        }

    def as_dict(self) -> dict[str, Any]:
        """The plan as plain data (what the GUI edits and the file stores)."""
        return asdict(self)


# ------------------------------------------------------------ parsing and checking
def parse_clock(text: str) -> time:
    """``"07:30"`` -> ``time(7, 30)``.

    Raises:
        ValueError: Not a time of day.
    """
    try:
        return datetime.strptime(str(text).strip(), "%H:%M").time()
    except ValueError:
        raise ValueError(f"'{text}' is not a time like 07:30") from None


def at_bedtime(day: date, wake: time, sleep: time) -> datetime:
    """Bedtime of this day as a moment: on the next date when it is earlier than wake-up.

    Args:
        day: The day of the plan.
        wake: Wake-up that day.
        sleep: Bedtime that day.

    Returns:
        The moment of going to bed.
    """
    return datetime.combine(day + timedelta(days=1) if sleep <= wake else day, sleep)


def resolve_at(start: str, day: date, wake: time, sleep: time) -> datetime:
    """A slot's start moment on a day with this wake-up and bedtime.

    A fixed time between midnight and a bedtime after midnight belongs to the
    night after ``day`` (``"00:30"`` with ``sleep = "01:00"``).

    Args:
        start: ``"HH:MM"``, ``"wake"``, ``"wake+90m"``, ``"sleep-1h"``, ...
        day: The day of the plan.
        wake: Wake-up that day.
        sleep: Bedtime that day.

    Returns:
        The moment the slot starts.

    Raises:
        ValueError: Not a time this understands, or it falls outside the day
            (before its midnight, or at the next wake-up or later).
    """
    text = str(start).strip().lower()
    m = _RELATIVE.match(text)
    bedtime = at_bedtime(day, wake, sleep)
    if not m:
        clock = parse_clock(text)
        late = bedtime.date() > day and clock <= sleep
        return datetime.combine(day + timedelta(days=1) if late else day, clock)
    base, sign, amount, unit = m.groups()
    minutes = int(amount or 0) * (60 if unit == "h" else 1) * (-1 if sign == "-" else 1)
    anchor = datetime.combine(day, wake) if base == "wake" else bedtime
    moved = anchor + timedelta(minutes=minutes)
    if not datetime.combine(day, time()) <= moved < datetime.combine(day + timedelta(days=1), wake):
        raise ValueError(f"'{start}' falls outside the day")
    return moved


def resolve_time(start: str, wake: time, sleep: time) -> time:
    """A slot's start as a time of day with this wake-up and bedtime (see ``resolve_at``).

    Args:
        start: ``"HH:MM"``, ``"wake"``, ``"wake+90m"``, ``"sleep-1h"``, ...
        wake: Wake-up that day.
        sleep: Bedtime that day (earlier than ``wake`` means after midnight).

    Returns:
        The clock time the slot starts.

    Raises:
        ValueError: Not a time this understands, or it falls outside the day.
    """
    return resolve_at(start, date(2000, 1, 3), wake, sleep).time()


def from_dict(data: dict[str, Any]) -> DayPlan:
    """Build and check a plan from plain data (the file, the GUI or the curator).

    Raises:
        ValueError: Anything wrong, with a message saying what.
    """
    known = set(DayPlan.__dataclass_fields__)
    unknown = set(data) - known
    if unknown:
        raise ValueError(f"Unknown day plan setting(s): {', '.join(sorted(unknown))}")
    slots = []
    for i, raw in enumerate(data.get("slots") or [], 1):
        if not isinstance(raw, dict):
            raise ValueError(f"Slot {i} must be a table of settings")
        extra = set(raw) - set(Slot.__dataclass_fields__)
        if extra:
            raise ValueError(f"Slot {i} has unknown setting(s): {', '.join(sorted(extra))}")
        rooms = raw.get("rooms") or []
        if isinstance(rooms, str):
            rooms = [r.strip() for r in rooms.split(",") if r.strip()]
        change = _number(raw.get("volume_change"), f"Slot {i}: volume_change") or 0
        slots.append(Slot(start=str(raw.get("start", "")).strip(), mood=str(raw.get("mood") or "").strip(),
                          days=str(raw.get("days") or "all"), rooms=[str(r) for r in rooms],
                          quiet=bool(raw.get("quiet", False)), volume_change=change))
    settings = {k: v for k, v in data.items() if k != "slots"}
    if "morning_volume" in settings:
        settings["morning_volume"] = _number(settings["morning_volume"], "morning_volume")
    plan = DayPlan(**{**settings, "slots": slots})
    plan.enabled = bool(plan.enabled)
    check(plan)
    return plan


def _number(value: Any, name: str) -> int | None:
    """A whole number from the file, the GUI or the curator; None when empty."""
    if value in ("", None):
        return None
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise ValueError(f"{name} must be a whole number")
    try:
        return int(float(str(value).replace("+", "")))
    except ValueError:
        raise ValueError(f"{name} must be a whole number") from None


def check(plan: DayPlan) -> None:
    """Raise ValueError unless the plan makes sense."""
    for day in (date(2026, 1, 5), date(2026, 1, 10)):        # a Monday and a Saturday
        wake, sleep = plan.wake_sleep(day)
        if wake == sleep:
            raise ValueError("Bedtime can't be the same as wake-up "
                             "(a bedtime earlier than wake-up means after midnight)")
    if not 1 <= int(plan.check_every_minutes) <= 60:
        raise ValueError("check_every_minutes must be 1-60")
    if not 0 <= float(plan.quiet_after_stop_hours) <= 24:
        raise ValueError("quiet_after_stop_hours must be 0-24")
    if not 0 <= int(plan.respect_requests_minutes) <= 24 * 60:
        raise ValueError("respect_requests_minutes must be 0-1440")
    if plan.morning_volume is not None and not 0 <= plan.morning_volume <= 100:
        raise ValueError("morning_volume must be 0-100")
    for i, s in enumerate(plan.slots, 1):
        if s.days not in DAYS:
            raise ValueError(f"Slot {i}: days must be one of {', '.join(DAYS)}")
        if not s.quiet and not s.mood:
            raise ValueError(f"Slot {i} ({s.start}) needs a mood, or quiet = true")
        if not -30 <= s.volume_change <= 30:
            raise ValueError(f"Slot {i}: volume_change must be between -30 and +30")
        for day in (date(2026, 1, 5), date(2026, 1, 10)):
            try:
                resolve_at(s.start, day, *plan.wake_sleep(day))
            except ValueError as exc:
                raise ValueError(f"Slot {i}: {exc}") from None


def slot_dict(s: Slot) -> dict[str, Any]:
    """A slot as compact data (empty fields left out)."""
    d: dict[str, Any] = {"start": s.start, "mood": s.mood}
    if s.days != "all":
        d["days"] = s.days
    if s.rooms:
        d["rooms"] = s.rooms
    if s.quiet:
        d["quiet"] = True
    if s.volume_change:
        d["volume_change"] = s.volume_change
    return d


# ------------------------------------------------------------ the file
def load(path: Path = DAY_PLAN_PATH) -> DayPlan:
    """Read the plan; a missing file is a disabled, empty plan.

    Raises:
        ValueError: The file isn't valid TOML or the plan doesn't make sense.
    """
    if not path.exists():
        return DayPlan()
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{path.name} is not valid TOML: {exc}") from None
    return from_dict(data)


def save(plan: DayPlan, path: Path = DAY_PLAN_PATH) -> None:
    """Check and write the plan (comments are replaced by the standard header)."""
    check(plan)
    lines = [HEADER]
    for key, value in plan.as_dict().items():
        if key != "slots" and value is not None:
            lines.append(f"{key} = {_toml(value)}")
    for s in plan.slots:
        lines += ["", "[[slots]]", f"start = {_toml(s.start)}", f"mood = {_toml(s.mood)}"]
        if s.days != "all":
            lines.append(f"days = {_toml(s.days)}")
        if s.rooms:
            lines.append(f"rooms = {_toml(s.rooms)}")
        if s.quiet:
            lines.append("quiet = true")
        if s.volume_change:
            lines.append(f"volume_change = {s.volume_change}")
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(path)           # never leave a half-written plan


def _toml(value: Any) -> str:
    """One value in TOML syntax (only the types a plan uses)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml(v) for v in value) + "]"
    text = str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
    return f'"{text}"'
