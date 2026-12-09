"""Exercise prepared DJ requests through their real tool handlers, SQLite and fake speakers."""

import asyncio
import json
from datetime import timedelta

import pytest

from music_agent.agent.server import build_tools
from music_agent.agent.session import MusicAgent
from music_agent.agent.tools import ToolError
from music_agent.app import App
from music_agent.learning.database import Database
from music_agent.playback_schedule import PlaybackSchedule
from music_agent.runtime import Runtime
from tests.fakes import CATALOGUE, Clock, make_memory, make_tools, run


def test_prepared_music_survives_restart_and_runs_once_at_the_requested_time(tmp_path):
    clock = Clock()
    memory = make_memory(clock)
    tools, house = make_tools(now=clock, memory=memory)
    tools.source = "dj"
    path = tmp_path / "music.db"
    db = Database(path)
    tools.controls.schedule = PlaybackSchedule(db, tools.run_scheduled, clock)
    sdk = {tool.name: tool for tool in build_tools(tools)}
    when = clock.t + timedelta(hours=1)
    result = run(sdk["play_tracks"].handler({"tracks": [{"title": "So What", "artist": "Miles Davis"}],
                 "genre": "jazz", "rooms": ["Night"], "at": when.isoformat(), "for_others": True}))
    saved = json.loads(result["content"][0]["text"])
    assert saved["scheduled_for"] == when.isoformat() and "queued" not in saved
    assert memory.last_play() is None and memory.current_genre() is None
    db.close()
    db = Database(path)
    scheduler = tools.controls.schedule = PlaybackSchedule(db, tools.run_scheduled, clock)
    assert run(tools.scheduled_requests())["pending"][0]["id"] == saved["id"]
    run(scheduler.run_due())
    assert tools.player.now_playing().state == "STOPPED"
    memory.start_quiet("dj")
    clock.t = when

    async def simultaneous_ticks():
        await asyncio.gather(scheduler.run_due(), scheduler.run_due())

    run(simultaneous_ticks())
    assert house.by_name("Night").state == "PLAYING" and tools.player.now_playing().title == "So What"
    assert memory.db.query("SELECT audience FROM plays")[0]["audience"] == "others"
    assert memory.current_genre()["genre"] == "jazz"
    assert memory.quiet_since() is None
    assert len(memory.db.query("SELECT id FROM plays")) == 1
    assert run(tools.scheduled_requests())["recent"][0]["status"] == "done"
    db.close()


def test_sleep_timer_cancel_missed_and_quiet_hours_at_dispatch():
    clock = Clock()
    memory = make_memory(clock)
    tools, _ = make_tools(now=clock, memory=memory)
    scheduler = tools.controls.schedule = PlaybackSchedule(memory.db, tools.run_scheduled, clock)
    tools.player.play(CATALOGUE[:2])
    due = (clock.t + timedelta(minutes=30)).isoformat()
    first = run(tools.playback_control("stop", due))
    assert run(tools.scheduled_requests(first["id"])) == {"cancelled": first["id"]}
    with pytest.raises(ToolError, match="no longer pending"):
        run(tools.scheduled_requests(first["id"]))
    run(tools.playback_control("stop", due))
    assert memory.quiet_since() is None and tools.player.now_playing().state == "PLAYING"
    clock.t += timedelta(minutes=30)
    run(scheduler.run_due())
    assert tools.player.now_playing().state == "STOPPED" and memory.quiet_since() == clock.t
    night = clock.t.replace(hour=23, minute=30)
    run(tools.playback_control("resume", night.isoformat()))
    run(tools.play_item(CATALOGUE[-1].ref, at=(night - timedelta(hours=1)).isoformat()))
    clock.t = night
    run(scheduler.run_due())
    history = run(tools.scheduled_requests())["recent"]
    assert history[0]["status"] == "failed" and "Quiet hours" in history[0]["detail"]
    assert history[1]["status"] == "missed"
    assert tools.player.now_playing().state == "STOPPED"
    for bad in ("today at four", "2026-10-01", due):
        with pytest.raises(ToolError):
            run(tools.playback_control("stop", bad))


def test_timed_pause_resumes_the_original_track_after_restart(fade_setup):
    tools, _, clock = fade_setup
    sdk = {tool.name: tool for tool in build_tools(tools)}
    response = run(sdk["playback_control"].handler({"action": "pause", "minutes": 30}))
    saved = json.loads(response["content"][0]["text"])
    assert saved["scheduled_for"] == (clock.t + timedelta(minutes=30)).isoformat()
    assert tools.player.now_playing().state == "PAUSED_PLAYBACK"
    new_tools, _ = make_tools(now=clock, memory=tools.memory)
    new_tools.player = tools.player
    scheduler = new_tools.controls.schedule = PlaybackSchedule(tools.memory.db, new_tools.run_scheduled, clock)
    clock.t += timedelta(minutes=29)
    run(scheduler.run_due())
    assert tools.player.now_playing().state == "PAUSED_PLAYBACK"
    clock.t += timedelta(minutes=1)
    run(scheduler.run_due())
    assert tools.player.now_playing().state == "PLAYING" and tools.memory.quiet_since() is None


@pytest.mark.parametrize("change", ["stop", "physical_stop", "room_change", "pause_again"])
def test_later_controls_supersede_timed_pause_but_keep_independent_requests(fade_setup, change):
    tools, house, clock = fade_setup
    independent = run(tools.playback_control("resume", (clock.t + timedelta(hours=1)).isoformat()))
    run(tools.playback_control("pause", minutes=30))
    if change == "physical_stop":
        tools.player.stop()
    elif change == "room_change":
        house.by_name("Night").unjoin()
    else:
        run(tools.playback_control("pause" if change == "pause_again" else "stop"))
    clock.t += timedelta(minutes=30)
    run(tools.controls.schedule.run_due())
    requests = run(tools.scheduled_requests())
    assert requests["recent"][0]["status"] == "cancelled"
    assert [r["id"] for r in requests["pending"]] == [independent["id"]]
    assert tools.player.now_playing().state in ("PAUSED_PLAYBACK", "STOPPED")
    clock.t += timedelta(minutes=30)
    run(tools.controls.schedule.run_due())
    assert tools.player.now_playing().state == "PLAYING"


def test_gui_and_discord_agents_share_the_runtime_clock_even_with_day_plan_off(tmp_path):
    memory = make_memory()
    tools, _ = make_tools(memory=memory)
    app = App(tools.config, tools.player, tools.provider, memory=memory, day_plan_path=tmp_path / "plan.toml")
    runtime = Runtime(app)
    discord_tools = MusicAgent(app).tools

    async def exercise():
        await runtime.start(orchestrate=False, dispatch_schedule=True)
        try:
            clock = Clock()
            app.controls.schedule.now = clock
            due = clock.t + timedelta(minutes=10)
            job = await discord_tools.play_item(CATALOGUE[-1].ref, at=due.isoformat())
            listed = await runtime.conversation("dj").agent.tools.scheduled_requests()
            assert listed["pending"][0]["id"] == job["id"]
            clock.t = due
            await asyncio.sleep(0)  # let the actual background clock pick up the due selection
        finally:
            await runtime.stop()  # waits for a dispatch already in progress
        assert app.player.now_playing().state == "PLAYING" and app.controls.schedule is None

    run(exercise())


@pytest.fixture
def fade_setup():
    clock = Clock()
    memory = make_memory(clock)
    tools, house = make_tools(now=clock, memory=memory)
    tools.player.play(CATALOGUE[:2])
    tools.controls.schedule = PlaybackSchedule(memory.db, tools.run_scheduled, clock,
                                               player=tools.player, lock=tools.controls.lock)
    return tools, house, clock


def test_hour_fade_uses_six_even_steps_and_keeps_room_balance(fade_setup):
    tools, house, clock = fade_setup
    run(tools.set_volume(level=10, room="Night"))  # three points below the group
    sdk = {tool.name: tool for tool in build_tools(tools)}
    response = run(sdk["fade_volume"].handler({"start_level": 12, "target_level": 6, "minutes": 60}))
    saved = json.loads(response["content"][0]["text"])
    start = clock.t
    assert saved["ends_at"] == (start + timedelta(hours=1)).isoformat()
    assert tools.player.now_playing().volume == 12
    for step in range(1, 7):
        clock.t = start + timedelta(minutes=step * 10, seconds=-1)
        run(tools.controls.schedule.run_due())
        assert tools.player.now_playing().volume == 13 - step
        clock.t += timedelta(seconds=1)
        run(tools.controls.schedule.run_due())
        assert tools.player.now_playing().volume == 12 - step
        assert house.by_name("Night").volume == 9 - step
    assert tools.player.now_playing().state == "PLAYING"
    assert run(tools.scheduled_requests())["recent"][0]["status"] == "done"


def test_fade_catches_up_after_restart_and_can_be_cancelled(fade_setup):
    tools, _, clock = fade_setup
    job = run(tools.fade_volume(7, 60))  # starts at the current level of 13
    scheduler = tools.controls.schedule = PlaybackSchedule(tools.memory.db, tools.run_scheduled, clock,
                                                           player=tools.player, lock=tools.controls.lock)
    clock.t += timedelta(minutes=32)
    run(scheduler.run_due())
    assert tools.player.now_playing().volume == 10
    assert run(tools.scheduled_requests())["pending"][0]["id"] == job["id"]
    run(tools.scheduled_requests(job["id"]))
    clock.t += timedelta(hours=1)
    run(scheduler.run_due())
    assert tools.player.now_playing().volume == 10


def test_fade_is_replaced_by_a_new_fade_or_manual_volume(fade_setup):
    tools, _, clock = fade_setup
    first = run(tools.fade_volume(6, 60))
    second = run(tools.fade_volume(19, 30))
    assert [r["id"] for r in run(tools.scheduled_requests())["pending"]] == [second["id"]]
    assert run(tools.scheduled_requests())["recent"][0]["id"] == first["id"]
    clock.t += timedelta(minutes=5)
    run(tools.controls.schedule.run_due())
    assert tools.player.now_playing().volume == 14
    run(tools.set_volume(level=18))
    assert not tools.controls.schedule.has_fade()
    run(tools.fade_volume(6, 10))
    tools.player.set_volume(22)  # manual Sonos control outside the DJ
    clock.t += timedelta(minutes=5)
    run(tools.controls.schedule.run_due())
    assert tools.player.now_playing().volume == 22 and not tools.controls.schedule.has_fade()


def test_invalid_fade_or_expired_fade_never_changes_the_live_volume(fade_setup):
    tools, _, clock = fade_setup
    for args in [(6, 0, 12), (101, 60, 12), (6, 60, -1)]:
        with pytest.raises(ToolError):
            run(tools.fade_volume(*args))
    assert tools.player.now_playing().volume == 13 and not tools.controls.schedule.has_fade()
    job = run(tools.fade_volume(60, 60))
    assert job["volume_cap"] == 35
    clock.t += timedelta(hours=2)
    run(tools.controls.schedule.run_due())
    assert tools.player.now_playing().volume == 13 and run(tools.scheduled_requests())["recent"][0]["status"] == "missed"


def test_fade_checks_the_current_safety_cap_on_each_step(fade_setup):
    tools, house, clock = fade_setup
    safety = tools.config.safety
    safety.quiet_mode = "cap"
    safety.quiet_max_volume = 8
    clock.t = clock.t.replace(hour=22, minute=50)
    run(tools.fade_volume(18, 60, start_level=12))
    clock.t += timedelta(minutes=10)  # quiet hours just began
    run(tools.controls.schedule.run_due())
    assert all(s.volume <= 8 for s in house.speakers)
    clock.t += timedelta(minutes=50)
    run(tools.controls.schedule.run_due())
    assert run(tools.scheduled_requests())["recent"][0]["detail"] == "Finished at volume 8."
