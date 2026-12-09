"""The orchestrator: when it wakes the agent, and how it stays out of the person's way."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from music_agent import dayplan
from music_agent.agent.tools import MusicTools, ToolError
from music_agent.app import App
from music_agent.dayplan import DayPlan, Slot
from music_agent.orchestrator import Orchestrator, Situation, decide, recent_styles, slot_key
from music_agent.playback_schedule import PlaybackSchedule
from tests.fakes import CATALOGUE, Clock, make_memory, make_tools, run

NINE = datetime(2026, 10, 14, 9, 0)      # a Wednesday; wake 08:00, bed 23:00


def plan(**kw):
    slots = [Slot("wake", "gentle"), Slot("14:00", "afternoon groove", volume_change=3),
             Slot("18:00", "dinner", volume_change=-2), Slot("sleep-1h", "", quiet=True)]
    return DayPlan(**{"enabled": True, "morning_volume": 8, "slots": slots, **kw})


def situation(now=NINE, **kw):
    return Situation(now=now, plan=kw.pop("plan", plan()), **{"playing": False, **kw})


def key(now, mood="gentle"):
    return slot_key(plan().plan_day(now), next(s for s in plan().slots if s.mood == mood))


@pytest.mark.parametrize(("kw", "action"), [
    ({"plan": plan(enabled=False)}, "idle"),
    ({"now": NINE.replace(hour=7)}, "idle"),                                     # before wake-up
    ({"in_safety_quiet": True}, "idle"),
    ({}, "start"),                                                              # nothing playing
    ({"playing": True, "remaining": 2, "acted_slot": key(NINE)}, "top_up"),
    ({"playing": True, "remaining": 10, "acted_slot": key(NINE)}, "idle"),
    ({"playing": True, "remaining": 10}, "adopt"),                              # just started: take over quietly
    ({"last_action": NINE - timedelta(minutes=5)}, "idle"),                     # acted moments ago
])
def test_when_the_agent_is_woken(kw, action):
    assert decide(situation(**kw)).action == action


def test_a_new_part_of_the_day_waits_for_music_you_chose():
    at = NINE.replace(hour=14, minute=30)
    playing = {"now": at, "playing": True, "remaining": 10, "acted_slot": key(at)}
    assert decide(situation(**playing)).action == "new_slot"
    mine = decide(situation(**playing, user_music_at=at - timedelta(minutes=45)))
    assert mine.action == "idle" and "you chose" in mine.reason
    assert decide(situation(**playing, user_music_at=at - timedelta(hours=3))).action == "new_slot"


def test_a_stop_means_quiet_but_a_finished_queue_does_not():
    stopped = decide(situation(was_playing=True, was_remaining=8))
    assert stopped.action == "quiet"
    assert decide(situation(was_playing=True, was_remaining=1)).action == "start"   # the queue just ran out
    quiet = {"quiet_until": NINE + timedelta(hours=2)}
    assert decide(situation(**quiet)).action == "idle"
    assert decide(situation(**quiet, playing=True, was_playing=False)).action == "unquiet"
    assert decide(situation(quiet_until=NINE - timedelta(minutes=1))).action == "start"


def test_quiet_parts_of_the_day_start_nothing():
    late = NINE.replace(hour=22, minute=30)
    first = decide(situation(now=late))
    assert first.action == "adopt" and first.slot.quiet
    assert decide(situation(now=late, acted_slot=slot_key(late.date(), first.slot))).action == "idle"


def test_a_bedtime_after_midnight_keeps_the_evening_going():
    p = plan(sleep="02:00")
    evening = NINE.replace(hour=23, minute=30)
    after_midnight = evening + timedelta(hours=1)
    dinner = slot_key(evening.date(), next(s for s in p.slots if s.mood == "dinner"))
    assert decide(situation(now=after_midnight, plan=p, playing=True, remaining=10,
                            acted_slot=dinner)).action == "idle"         # same slot, not a new day
    assert decide(situation(now=after_midnight.replace(hour=1, minute=5), plan=p)).slot.quiet   # sleep-1h = 01:00
    assert decide(situation(now=after_midnight.replace(hour=2, minute=5), plan=p)).action == "idle"


# ----------------------------------------------------------------- the loop, with fake speakers
@pytest.fixture
def orch(tmp_path):
    """(orchestrator, player, memory, clock, messages sent to the agent)."""
    clock = Clock(NINE)
    memory = make_memory(clock)
    tools, _ = make_tools(now=clock, memory=memory)
    path = tmp_path / "day_plan.toml"
    dayplan.save(plan(), path)
    app = App(tools.config, tools.player, tools.provider, memory=memory, day_plan_path=path)
    sent = []

    async def run_agent(message):
        sent.append(message)
        return {"reply": "Asked for gentle folk.", "steps": ["ask_dj ..."], "error": None}

    return Orchestrator(app, run_agent, now_fn=clock), tools.player, memory, clock, sent


def test_starts_music_then_leaves_it_alone(orch):
    o, player, _, clock, sent = orch
    first = run(o.check())
    assert first["action"] == "start" and first["reply"] == "Asked for gentle folk."
    assert "nothing is playing" in sent[0] and "gentle" in sent[0]
    player.play(CATALOGUE[:6])                       # what the DJ would have queued
    clock.t += timedelta(minutes=15)
    assert run(o.check())["action"] == "idle" and len(sent) == 1
    assert o.status()["runs_today"] == 1 and o.status()["history"][0]["action"] == "start"


def test_stopping_from_the_sonos_app_keeps_it_quiet_for_hours(orch):
    o, player, memory, clock, sent = orch
    player.play(CATALOGUE[:6])
    assert run(o.check())["action"] == "adopt"
    player.pause()                                   # e.g. from the phone
    clock.t += timedelta(minutes=5)
    assert run(o.check())["action"] == "quiet" and memory.quiet_since() == clock.t
    clock.t += timedelta(hours=2)
    assert "staying quiet" in run(o.check())["reason"]
    clock.t += timedelta(hours=1, minutes=5)         # 3 h later
    assert run(o.check())["action"] == "start" and len(sent) == 1


def test_resuming_ends_the_quiet(orch):
    o, player, memory, clock, _ = orch
    player.play(CATALOGUE[:6])
    run(o.check())
    player.pause()
    run(o.check())
    player.resume()
    clock.t += timedelta(minutes=5)
    assert run(o.check())["action"] == "unquiet" and memory.quiet_since() is None


def test_finishing_a_song_blocks_topups_then_holds_quiet(orch):
    o, player, memory, clock, sent = orch
    tools = MusicTools(player.config, player, player.provider, memory=memory, controls=o.app.controls)
    player.play(CATALOGUE[:5], rooms="Night")
    player.skip()
    before = player.now_playing()
    run(tools.playback_control("stop_after_track"))
    after = player.now_playing()
    assert (after.title, after.queue_position, after.state) == (before.title, 2, "PLAYING")
    assert after.queue_length == 2 and after.rooms == ["Night"]
    assert run(o.check())["action"] == "idle" and not sent
    player.stop()  # Sonos reaches the end of its queue
    clock.t += timedelta(minutes=3)
    assert run(o.check())["action"] == "quiet" and memory.quiet_since() == clock.t
    assert run(o.check())["action"] == "idle" and not sent


def test_timed_pause_can_outlast_the_usual_quiet_period(orch):
    o, player, memory, clock, sent = orch
    tools = MusicTools(player.config, player, player.provider, memory=memory, controls=o.app.controls)
    tools.controls.schedule = PlaybackSchedule(memory.db, tools.run_scheduled, clock)
    player.play(CATALOGUE[:3])
    run(tools.playback_control("pause", minutes=240))
    clock.t += timedelta(hours=3, minutes=5)
    assert run(o.check())["action"] == "idle" and not sent
    clock.t += timedelta(minutes=55)
    run(tools.controls.schedule.run_due())
    assert player.now_playing().state == "PLAYING"


def test_explicit_handoff_ignores_recent_action_and_manual_stop(orch):
    o, player, memory, _, sent = orch
    run(o.check())
    player.play(CATALOGUE[:5])
    run(o.check())
    player.pause()
    memory.start_quiet("dj")
    entry = run(o.check(continue_plan=True))
    assert memory.quiet_since() is None and entry["action"] == "continue_plan"
    assert len(sent) == 2 and "gentle" in sent[-1]
    assert run(o.check())["action"] == "idle" and memory.quiet_since() is None


@pytest.mark.parametrize("opts", [{"plan": plan(enabled=False)}, {"in_safety_quiet": True},
                                 {"now": NINE.replace(hour=23, minute=30)}, {"now": NINE.replace(hour=22, minute=30)}])
def test_handoff_respects_plan_and_safety_windows(opts):
    assert not decide(situation(**opts), continue_plan=True).wakes_agent


def test_automatic_replacement_preserves_active_track_and_yields_to_newer_stop(orch):
    o, player, memory, _, _ = orch
    auto = MusicTools(player.config, player, player.provider, memory=memory, controls=o.app.controls)
    user = MusicTools(player.config, player, player.provider, memory=memory, controls=o.app.controls)
    auto.source, auto.auto_revision = "auto", o.app.controls.revision
    player.play(CATALOGUE[:5])
    player.skip()
    previous = player.now_playing()
    out = run(auto.play_item(CATALOGUE[-1].ref, mode="replace"))
    current = player.now_playing()
    assert out["mode"] == "replace_upcoming"
    assert current.title == previous.title and current.queue_position == 2 and current.queue_length == 3
    run(user.playback_control("stop_after_track"))
    with pytest.raises(ToolError, match="superseded"):
        run(auto.play_item(CATALOGUE[-1].ref, mode="append"))
    assert player.now_playing().queue_length == 2


def test_plan_edits_apply_at_the_next_check(orch):
    o, _, _, _, sent = orch
    dayplan.save(plan(enabled=False), o.app.day_plan_path)
    assert run(o.check())["reason"] == "the day plan is turned off" and not sent


def test_unreachable_speakers_mean_doing_nothing(orch, monkeypatch):
    o, player, _, _, sent = orch

    def broken():
        raise OSError("no speakers")
    monkeypatch.setattr(player, "now_playing", broken)
    assert run(o.check())["action"] == "idle" and not sent


# ----------------------------------------------------------------- stops through the tools
def test_stopping_through_the_dj_or_gui_starts_a_quiet_period_and_music_ends_it():
    memory = make_memory()
    tools, _ = make_tools(memory=memory)
    tools.source = "dj"
    run(tools.play_tracks([{"title": "So What", "artist": "Miles Davis"}]))
    out = run(tools.playback_control("stop"))
    assert "day plan" in out["note"] and memory.quiet_since() is not None
    run(tools.play_tracks([{"title": "Chan Chan", "artist": "Buena Vista Social Club"}]))
    assert memory.quiet_since() is None
    # The orchestrator's own DJ never starts or ends a quiet period.
    tools.source = "auto"
    run(tools.playback_control("pause"))
    assert memory.quiet_since() is None
    tools.source = "gui"
    run(tools.playback_control("pause"))
    memory_since = memory.quiet_since()
    tools.source = "auto"
    run(tools.play_tracks([{"title": "So What", "artist": "Miles Davis"}]))
    assert memory.quiet_since() == memory_since
    assert memory.quiet_history()[0]["from"] == "gui"


# ----------------------------------------------------------------- volume per part of the day
def test_the_volume_is_reset_each_morning(orch):
    o, player, _, _, _ = orch
    player.set_volume(30)                            # left loud last night
    first = run(o.check())
    assert first["volume"] == 8 and first["volume_note"] == "morning reset to 8"
    assert player.now_playing().volume == 8
    player.set_volume(12)                            # you turn it up: not reset again today
    assert "volume" not in run(o.check())


def test_new_parts_nudge_the_volume_on_top_of_your_own_changes(orch):
    o, player, _, clock, _ = orch
    run(o.check())                                   # 09:00: reset to 8
    player.play(CATALOGUE[:6])
    player.set_volume(12)                            # you turn it up just before the afternoon
    clock.t = clock.t.replace(hour=14, minute=2)
    after = run(o.check())
    assert after["volume"] == 15 and after["volume_note"] == "+3 for the new part of the day"
    clock.t = clock.t.replace(hour=14, minute=10)
    assert "volume" not in run(o.check())            # once per part


def test_a_slot_volume_change_yields_to_the_requested_fade(orch):
    o, player, memory, clock, _ = orch
    tools = MusicTools(player.config, player, player.provider, memory=memory, controls=o.app.controls, now_fn=clock)
    tools.controls.schedule = PlaybackSchedule(memory.db, tools.run_scheduled, clock,
                                               player=player, lock=tools.controls.lock)
    clock.t = clock.t.replace(hour=13, minute=45)
    run(o.check())
    run(tools.fade_volume(6, 60, start_level=12))
    clock.t += timedelta(minutes=20)
    run(tools.controls.schedule.run_due())
    assert "volume" not in run(o.check()) and player.now_playing().volume == 10
    clock.t += timedelta(minutes=40)
    run(tools.controls.schedule.run_due())
    assert "volume" not in run(o.check()) and player.now_playing().volume == 6


def test_parts_missed_between_checks_are_caught_up(orch):
    o, player, _, clock, _ = orch
    run(o.check())
    clock.t = clock.t.replace(hour=18, minute=30)    # the afternoon (+3) and dinner (-2) both began
    assert run(o.check())["volume"] == 9


def test_no_morning_reset_after_a_mid_day_restart(orch):
    o, player, _, clock, _ = orch
    clock.t = clock.t.replace(hour=15)               # first check of the day, long after waking
    player.set_volume(20)
    assert "volume" not in run(o.check()) and player.now_playing().volume == 20
    clock.t = clock.t.replace(hour=18, minute=5)
    assert run(o.check())["volume"] == 18            # but later parts still nudge it


# ----------------------------------------------------------------- bedtime
def test_bedtime_fades_out_only_the_orchestrators_music():
    late = NINE.replace(hour=23, minute=5)
    assert decide(situation(now=late, playing=True, music_is_ours=True)).action == "bedtime"
    assert decide(situation(now=late, playing=True)).action == "idle"                  # music you chose
    assert decide(situation(now=late, music_is_ours=True)).action == "idle"            # already silent
    once = situation(now=late, playing=True, music_is_ours=True, faded_at=late - timedelta(minutes=20))
    assert decide(once).action == "idle"                                               # you pressed play again
    assert decide(situation(now=late, playing=True, music_is_ours=True,
                            plan=plan(enabled=False))).action == "idle"


def test_bedtime_fade_stops_then_puts_the_volume_back(orch):
    o, player, memory, clock, sent = orch
    o.fade_seconds = 0
    dayplan.save(plan(sleep="22:30"), o.app.day_plan_path)    # bedtime before the safety quiet hours
    tools = MusicTools(player.config, player, player.provider, memory=memory, controls=o.app.controls)
    tools.source = "auto"
    run(tools._queue(CATALOGUE[:6], "replace", None))
    player.set_volume(11)
    clock.t = clock.t.replace(hour=22, minute=35)
    out = run(o.check())
    assert out["action"] == "bedtime" and "faded out" in out["volume_note"]
    np = player.now_playing()
    assert np.state == "STOPPED" and np.volume == 11 and not sent
    player.resume()                                              # you want a bit more: not fought
    clock.t += timedelta(minutes=5)
    assert run(o.check())["action"] == "idle" and player.now_playing().state == "PLAYING"


def test_bedtime_leaves_music_you_chose(orch):
    o, player, memory, clock, _ = orch
    o.fade_seconds = 0
    player.play(CATALOGUE[:6])
    memory.record_plays(CATALOGUE[:6], None, "dj", "me")
    tools = MusicTools(player.config, player, player.provider, memory=memory, controls=o.app.controls)
    tools.source = "auto"
    run(tools._queue(CATALOGUE[6:7], "append", None))
    clock.t = clock.t.replace(hour=23, minute=5)
    assert run(o.check())["action"] == "idle" and player.now_playing().state == "PLAYING"
    for _ in range(6):
        player.skip()
    assert run(o.check())["action"] == "bedtime"



def test_the_wake_up_note_lists_recent_styles_for_this_part_of_the_day():
    p = plan()
    dinner = next(sl for sl in p.slots if sl.mood == "dinner")
    styles = [(NINE.replace(day=12, hour=19), "70s soul"), (NINE.replace(day=12, hour=19, minute=50), "70s soul"),
              (NINE.replace(day=12, hour=15), "funk"),                 # another part of the day
              (NINE.replace(day=13, hour=18, minute=30), "bossa nova"),
              (NINE.replace(hour=9), "folk"), (NINE.replace(hour=15), "disco")]
    lines = recent_styles(p, NINE.replace(hour=18, minute=5), dinner, styles)
    assert lines == ["This part of the day on recent days (newest first): Tue bossa nova; Mon 70s soul.",
                     "Styles played so far today: folk; disco."]
    assert recent_styles(p, NINE, dinner, []) == []


def test_the_wake_up_note_includes_the_styles_from_memory():
    memory = make_memory(Clock(NINE.replace(day=13, hour=18, minute=30)))
    request = memory.start_request("[Day plan] About an hour of bossa nova")
    memory.set_request_genre(request, "bossa nova")
    assert memory.day_plan_genres(7) == [(NINE.replace(day=13, hour=18, minute=30), "bossa nova")]
    memory.start_request("play some jazz")                          # the person's own: not listed
    assert len(memory.day_plan_genres(7)) == 1
