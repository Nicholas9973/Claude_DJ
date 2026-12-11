"""Sonos player: rooms, grouping, safety limits, queue modes (fake speakers)."""
from __future__ import annotations

import sqlite3

import pytest

from music_agent.players.base import PlayerError, PolicyError
from tests.fakes import (
    NIGHT,
    make_player,
    track,
)


def test_room_matching_is_loose():
    player, house = make_player()
    assert player.find_room("morn") is house.by_name("Morn’")
    assert player.find_room("dining").player_name == "Dining Room"
    with pytest.raises(PlayerError, match="Unknown room"):
        player.find_room("kitchen")


def test_default_play_groups_all_with_dining_room_volume():
    player, house = make_player()
    result = player.play([track("A"), track("B", n=2)])
    dining = house.by_name("Dining Room")
    assert all(house.coord_of[s] is dining for s in house.speakers)
    assert sorted(result.rooms) == sorted(s.player_name for s in house.speakers)
    assert {s.volume for s in house.speakers} == {13}   # Night went 18 -> 13
    assert dining.state == "PLAYING" and [i.title for i in dining.queue_items] == ["A", "B"]


def test_play_subset_ungroups_others():
    player, house = make_player()
    player.play([track("A")])                 # all grouped under Dining Room
    result = player.play([track("B")], rooms="Night")
    night = house.by_name("Night")
    assert result.rooms == ["Night"] and night.state == "PLAYING"
    assert house.coord_of[night] is night


def test_volume_source_outside_target_uses_first_target():
    player, house = make_player()
    player.play([track("A")], rooms=["Night", "morn"])
    night, morn = house.by_name("Night"), house.by_name("Morn’")
    assert house.coord_of[morn] is night and night.volume == morn.volume == 18


def test_replace_upcoming_keeps_current_during_transition_and_orders_new_tracks():
    player, house = make_player()
    player.play([track("First"), track("Current", n=2), track("Old next", n=3)])
    coord = house.by_name("Dining Room")
    coord.current, coord.state, coord.play_mode = 1, "TRANSITIONING", "REPEAT_ALL"
    player.play([track("New next", n=4), track("Then this", n=5)], mode="replace_upcoming")
    assert [i.title for i in coord.queue_items] == ["First", "Current", "New next", "Then this"]
    assert coord.current == 1 and coord.state == "TRANSITIONING" and coord.play_mode == "NORMAL"


@pytest.mark.parametrize("mode", ["replace", "replace_upcoming"])
def test_invalid_replacement_preserves_old_queue_and_external_source_is_left_alone(mode):
    player, house = make_player()
    player.play([track("First"), track("Second", n=2)])
    coord = house.by_name("Dining Room")
    bad = track("Unavailable", n=3)
    player.provider.bad_refs.add(bad.ref)
    with pytest.raises(PlayerError, match="None of the items"):
        player.play([bad], mode=mode)
    coord.get_current_media_info = lambda: {"uri": "x-sonos-htastream:TV"}
    with pytest.raises(PlayerError, match="no Sonos queue"):
        player.stop_after_track()
    assert [i.title for i in coord.queue_items] == ["First", "Second"] and coord.state == "PLAYING"


def test_volume_is_capped():
    player, house = make_player(volumes=(("Dining Room", 60), ("Night", 10)))
    result = player.play([track("A")])
    assert result.volume == 35 and {s.volume for s in house.speakers} == {35}
    player.play([track("A")])
    assert player.set_volume(90) == 35 and player.change_volume(+20) == 35
    assert player.set_volume(-5) == 0


def test_quiet_hours_block_start_but_force_overrides():
    player, house = make_player(now=NIGHT)
    with pytest.raises(PolicyError, match="Quiet hours"):
        player.play([track("A")])
    with pytest.raises(PolicyError):
        player.resume()
    assert player.play([track("A")], force=True).queued


def test_quiet_hours_turned_off_allow_night_play():
    player, house = make_player(now=NIGHT, quiet_enabled=False)
    assert player.play([track("A")]).queued


def test_quiet_hours_cap_mode():
    player, house = make_player(now=NIGHT, quiet_mode="cap")
    assert player.play([track("A")]).volume == 13    # below quiet cap 15
    assert player.set_volume(30) == 15


def test_append_and_next_keep_current_group():
    player, house = make_player()
    player.play([track("A"), track("B", n=2), track("C", n=3)], rooms="all")
    dining = house.by_name("Dining Room")
    player.play([track("Z", n=9)], mode="append", rooms="Night")   # rooms ignored while playing
    assert house.coord_of[house.by_name("Night")] is dining
    player.play([track("N", n=8)], mode="next")
    assert [i.title for i in dining.queue_items] == ["A", "N", "B", "C", "Z"]


def test_one_bad_track_does_not_sink_request():
    player, house = make_player()
    good, bad = track("Good"), track("Bad", n=2)
    player.provider.bad_refs.add(bad.ref)
    result = player.play([bad, good])
    assert result.queued == [good] and result.failed[0][0] == bad
    dining = house.by_name("Dining Room")
    assert dining.current == 0 and dining.state == "PLAYING"
    player.provider.bad_refs.add(good.ref)
    with pytest.raises(PlayerError, match="None of the items"):
        player.play([bad, good])


def test_now_playing_reports_group():
    player, house = make_player()
    player.play([track("A")])
    now = player.now_playing()
    assert now.state == "PLAYING" and now.volume == 13 and now.queue_position == 1
    assert now.rooms == sorted(s.player_name for s in house.speakers)


# ------------------------------------------------------------------ stale speaker state (seen in bot.log)
@pytest.mark.parametrize("fixed_hosts", [False, True])
def test_offline_group_member_is_skipped_then_reappears(monkeypatch, fixed_hosts):
    clock = 0
    monkeypatch.setattr("music_agent.players.sonos.monotonic", lambda: clock)
    player, house = make_player()
    player.play([track("First")])
    missing = house.by_name("Morn’")
    player.set_room_volume(missing.player_name, 9)
    if fixed_hosts:
        player.config.sonos.hosts = [s.ip_address for s in house.speakers]
        monkeypatch.setattr("soco.SoCo", house.by_name)
    else:
        monkeypatch.setattr("soco.discover", lambda timeout: set(house.speakers))
    missing.online = False
    player.refresh()
    assert player.rooms() == ["Dining Room", "Night"]
    assert player.now_playing().rooms == player.rooms()
    assert [v.room for v in player.room_volumes()] == player.rooms()
    with pytest.raises(PlayerError, match="isolate"):
        player.play([track("Private")], rooms="Dining Room")
    assert player.now_playing().title == "First"
    assert player.play([track("Second")]).rooms == player.rooms()
    player.set_volume(10)
    player.set_room_volume("Night", 7)
    assert missing.volume == 9 and player.balance.difference(missing.player_name) == -4
    assert house.coord_of[missing] is house.by_name("Dining Room")
    missing.online = True
    clock += 61
    assert player.rooms() == ["Dining Room", missing.player_name, "Night"]
    assert player.now_playing().rooms == player.rooms()


def test_discovery_recovers_from_a_fully_offline_household(monkeypatch):
    player, house = make_player()
    calls = []
    monkeypatch.setattr("soco.discover", lambda timeout: calls.append(timeout) or set(house.speakers))
    for spk in house.speakers:
        spk.online = False
    player.refresh()
    for _ in range(2):
        with pytest.raises(PlayerError, match="No reachable Sonos speakers"):
            player.rooms()
    assert len(calls) == 1
    house.by_name("Night").online = True
    player.speakers(refresh=True)
    assert player.rooms() == ["Night"]


def test_offline_coordinator_does_not_hide_another_playing_group(monkeypatch):
    player, house = make_player()
    dining, night = house.by_name("Dining Room"), house.by_name("Night")
    player.play([track("Solo")], rooms="Night")
    house.by_name("Morn’").join(dining)
    dining.online = False
    player._active_room = None
    monkeypatch.setattr("soco.discover", lambda timeout: set(house.speakers))
    player.refresh()
    assert player.now_playing().rooms == ["Night"]
    night.join(dining)
    with pytest.raises(PlayerError, match="coordinator is unavailable"):
        player.now_playing()


def test_stale_group_is_healed_by_rereading_cache():
    player, house = make_player()
    house.by_name("Night").stale_reads = 1            # one stale read, fixed by clearing SoCo's cache
    result = player.play([track("A")])
    assert len(result.rooms) == 3


def test_stale_group_triggers_rediscovery_and_retry(monkeypatch):
    player, house = make_player()
    house.by_name("Night").stale_reads = 2            # still stale after clearing the cache
    discovered = []
    monkeypatch.setattr("soco.discover", lambda timeout: discovered.append(1) or set(house.speakers))
    result = player.play([track("A")])
    assert discovered == [1] and len(result.rooms) == 3
    assert house.by_name("Dining Room").state == "PLAYING"


def test_unreachable_speakers_give_a_clear_error(monkeypatch):
    player, house = make_player()
    for spk in house.speakers:
        spk.stale_reads = 100
    monkeypatch.setattr("soco.discover", lambda timeout: set(house.speakers))
    with pytest.raises(PlayerError, match="Can't reach the speakers"):
        player.now_playing()


def test_room_volume_saves_a_balance_that_group_changes_keep():
    player, house = make_player()                                 # Dining Room 13, Morn' 13, Night 18
    player.play([track("A")])                                     # all levelled to 13
    night, dining = house.by_name("Night"), house.by_name("Dining Room")
    assert player.set_room_volume("night", 8) == 8 and night.volume == 8
    assert player.balance.differences() == {"Night": -5}         # Morn' is level with Dining Room
    vols = {v.room: v for v in player.room_volumes()}
    assert vols["Night"].difference == -5 and vols["Dining Room"].reference and vols["Night"].in_group

    assert player.set_volume(20) == 20                            # the group moves together
    assert (dining.volume, night.volume) == (20, 15)
    assert player.change_volume(-4) == 16 and night.volume == 11
    player.play([track("B")])                                     # a new set keeps the balance too
    assert (dining.volume, night.volume) == (16, 11)
    assert player.now_playing().volume == 16

    assert player.change_room_volume("Night", +2) == 13 and player.balance.difference("Night") == -3
    assert player.reset_balance() == 16 and {s.volume for s in house.speakers} == {16}
    assert player.balance.differences() == {}


def test_balance_is_capped_per_speaker_and_kept_when_not_playing_the_reference():
    player, house = make_player()
    player.play([track("A")])
    player.set_room_volume("Night", 23)                           # Night 10 louder than Dining Room
    assert player.set_volume(30) == 30 and house.by_name("Night").volume == 35   # capped, not 40
    assert player.set_room_volume("Dining Room", 90) == 35        # one room is capped too
    player.set_room_volume("Dining Room", 13)
    player.set_room_volume("Night", 23)
    player.play([track("B")], rooms=["Night"])                    # Dining Room not playing
    assert house.by_name("Night").volume == 23                    # 13 + 10, not re-levelled
    assert player.now_playing().volume == 13                      # the group level stays meaningful
    with pytest.raises(PlayerError, match="Unknown room"):
        player.set_room_volume("Attic", 5)


def test_balance_is_saved_in_the_database():
    from music_agent.players.balance import SpeakerBalance
    from tests.fakes import make_memory
    memory = make_memory()
    SpeakerBalance(memory.db).save({"Night": -5, "Morn’": 0})
    again = SpeakerBalance(memory.db)                             # e.g. after a restart
    assert again.differences() == {"Night": -5} and again.difference("night") == -5
    with pytest.raises(sqlite3.IntegrityError):
        memory.db.update_row("speaker_balance", 1, {"difference": 500})
