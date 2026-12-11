from datetime import UTC, datetime, timedelta

import pytest

from fakes import NOW, make_timer_harness
from proactive_agent.schedules import ScheduleSpec
from proactive_agent.timer_service import (
    MAX_ACTIVE_FOLLOWUPS,
    Admitted,
    TimerError,
)
from proactive_agent.timers import Discard, TimerConflict


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


def set_followup(h, minutes: int = 30, note: str = "返信を確かめる"):
    return h.service.set_followup("contoso", "demo", h.now + timedelta(minutes=minutes), note)


# ---- フォローアップの設定 ----


def test_followup_is_armed_in_the_inbox_and_stored_with_the_same_token():
    h = make_timer_harness()
    timer = set_followup(h)

    (event,) = h.scheduler.events()
    assert event.kind == "timer" and event.source == "timer.followup"
    assert event.session_id is None and event.project_id == "demo"
    assert event.event_id == f"{timer.id}:{timer.armed_token}"
    assert (event.timer_id, event.arm_token) == (timer.id, timer.armed_token)
    assert event.due_at == timer.armed_due_at == NOW + timedelta(minutes=30)
    assert event.text == "返信を確かめる"
    assert h.store.get("demo", timer.id).armed_sequence_number in h.scheduler.scheduled


@pytest.mark.parametrize(
    ("minutes", "note"),
    [(0, "x"), (-5, "x"), (31 * 24 * 60, "x"), (30, "  "), (30, "あ" * 1001)],
)
def test_followup_outside_the_allowed_range_is_refused_and_nothing_is_armed(minutes, note):
    h = make_timer_harness()
    with pytest.raises(TimerError):
        set_followup(h, minutes, note)
    assert h.scheduler.scheduled == {} and h.store.docs == {}


def test_followup_without_an_offset_is_refused():
    h = make_timer_harness()
    with pytest.raises(TimerError):
        h.service.set_followup("contoso", "demo", datetime(2026, 12, 12, 9, 0), "x")


def test_followup_with_a_jst_offset_is_stored_in_utc():
    h = make_timer_harness()
    due = datetime.fromisoformat("2026-12-11T18:30:00+09:00")  # NOW(00:00Z) の 30 分後
    timer = h.service.set_followup("contoso", "demo", due, "x")
    assert timer.armed_due_at == NOW + timedelta(minutes=30)
    assert timer.armed_due_at.utcoffset() == timedelta(0)


def test_active_followups_are_capped_per_project():
    h = make_timer_harness()
    for _ in range(MAX_ACTIVE_FOLLOWUPS):
        set_followup(h)
    with pytest.raises(TimerError):
        set_followup(h)
    # 別のプロジェクトは数えない。
    h.service.set_followup("contoso", "other", NOW + timedelta(hours=1), "x")


def test_followup_that_cannot_be_stored_is_unarmed():
    h = make_timer_harness()

    def conflicting_create(timer):
        raise TimerConflict("同じ id")

    h.store.create = conflicting_create
    with pytest.raises(TimerConflict):
        set_followup(h)
    assert h.scheduler.scheduled == {}  # 入れた scheduled message は取り消した


def test_followup_that_failed_to_schedule_is_not_stored():
    h = make_timer_harness()
    h.scheduler.fail_schedule = True
    with pytest.raises(RuntimeError):
        set_followup(h)
    assert h.store.docs == {}


# ---- 取り消しと一覧 ----


def test_cancel_marks_the_store_then_cancels_the_scheduled_message():
    h = make_timer_harness()
    timer = set_followup(h)
    sequence = timer.armed_sequence_number

    cancelled = h.service.cancel_followup("demo", timer.id)

    assert cancelled.status == "cancelled" and cancelled.armed_token is None
    assert h.scheduler.cancelled == [sequence] and h.scheduler.scheduled == {}


def test_cancelled_followup_that_still_arrives_is_discarded():
    h = make_timer_harness()
    timer = set_followup(h)
    event = h.scheduler.arrive()
    h.scheduler.fail_cancel = True

    h.service.cancel_followup("demo", timer.id)  # SB の取り消しに失敗しても、ストアは cancelled

    assert h.service.admit(event) == Discard("timer は cancelled")


def test_cancel_of_an_unknown_or_other_projects_timer_is_refused():
    h = make_timer_harness()
    timer = set_followup(h)
    with pytest.raises(TimerError):
        h.service.cancel_followup("demo", "fu-nope")
    with pytest.raises(TimerError):
        h.service.cancel_followup("other", timer.id)  # 別プロジェクトの timer は見えない
    assert h.store.get("demo", timer.id).status == "active"


def test_cancel_twice_is_refused_with_the_reason():
    h = make_timer_harness()
    timer = set_followup(h)
    h.service.cancel_followup("demo", timer.id)
    with pytest.raises(TimerError, match="cancelled"):
        h.service.cancel_followup("demo", timer.id)


def test_cancel_retries_when_it_collides_with_another_write():
    h = make_timer_harness()
    timer = set_followup(h)
    h.store.conflicts_to_inject = 2
    assert h.service.cancel_followup("demo", timer.id).status == "cancelled"


def test_list_shows_only_active_followups_in_due_order():
    h = make_timer_harness()
    late = set_followup(h, 90, "遅い")
    soon = set_followup(h, 10, "早い")
    gone = set_followup(h, 20, "取り消す")
    h.service.cancel_followup("demo", gone.id)
    assert [t.id for t in h.service.list_followups("demo")] == [soon.id, late.id]


# ---- 起きた回（worker の run の前と後） ----


def test_followup_fires_once_and_is_done_after_the_run():
    h = make_timer_harness()
    timer = set_followup(h)
    event = h.scheduler.arrive()
    h.advance(minutes=30, seconds=3)

    admitted = h.service.admit(event)

    assert isinstance(admitted, Admitted)
    fired = h.store.get("demo", timer.id)
    assert fired.fired_token == event.arm_token and fired.fired_at == h.now
    assert fired.armed_token is None and fired.status == "active"

    h.service.complete([admitted])
    done = h.store.get("demo", timer.id)
    assert done.status == "done" and done.completed_token == event.arm_token
    # 終わったあとに同じメッセージが届いても、run に入れない。
    assert h.service.admit(event) == Discard("timer は done")


def test_redelivery_before_complete_runs_again_without_changing_the_store():
    h = make_timer_harness()
    set_followup(h)
    event = h.scheduler.arrive()
    first = h.service.admit(event)
    stored = h.store.only()

    second = h.service.admit(event)  # worker が complete の前に落ちて、再配信された

    assert isinstance(second, Admitted)
    assert h.store.only() == stored and second.timer == first.timer


def test_complete_is_idempotent():
    h = make_timer_harness()
    set_followup(h)
    admitted = h.service.admit(h.scheduler.arrive())
    h.service.complete([admitted])
    stored = h.store.only()
    h.service.complete([admitted])
    assert h.store.only() == stored


def test_unknown_timer_and_orphan_message_are_discarded():
    """schedule したがストアに書く前に落ちた回は、起きてもストアにないので捨てる。"""
    h = make_timer_harness()
    timer = set_followup(h)
    event = h.scheduler.arrive()
    del h.store.docs[("demo", timer.id)]
    assert h.service.admit(event) == Discard("timer がストアにない")


def test_fire_that_collides_with_a_cancel_raises_so_the_message_is_redelivered():
    h = make_timer_harness()
    timer = set_followup(h)
    event = h.scheduler.arrive()
    h.store.conflicts_to_inject = 1
    with pytest.raises(TimerConflict):
        h.service.admit(event)
    # やり直し（再配信）では、ストアは変わっていないので同じ回として Fire する。
    assert isinstance(h.service.admit(event), Admitted)
    assert h.store.get("demo", timer.id).fired_token == event.arm_token


# ---- schedule ----

BRIEF = ScheduleSpec(
    "contoso", "demo", "morning-brief", "0 9 * * 1-5", "Asia/Tokyo", True, "朝の brief"
)


def test_sync_creates_and_arms_the_next_weekday_morning_in_utc():
    h = make_timer_harness(utc(2026, 12, 11, 3, 0))  # 金曜 12:00 JST
    h.service.sync([BRIEF])
    timer = h.store.get("demo", "sched-morning-brief")
    assert timer.armed_due_at == utc(2026, 12, 14, 0, 0)  # 月曜 9:00 JST
    assert (timer.created_by, timer.include_pending, timer.status) == ("config", True, "active")
    (event, due) = next(iter(h.scheduler.scheduled.values()))
    assert due == utc(2026, 12, 14, 0, 0) and event.source == "timer.schedule"


def test_schedule_fire_arms_the_next_occurrence_before_the_run():
    h = make_timer_harness(utc(2026, 12, 11, 3, 0))
    h.service.sync([BRIEF])
    first = h.scheduler.arrive()
    h.now = utc(2026, 12, 14, 0, 0, 20)

    admitted = h.service.admit(first)

    timer = h.store.get("demo", "sched-morning-brief")
    assert isinstance(admitted, Admitted) and admitted.timer == timer
    assert timer.fired_token == first.arm_token
    assert timer.armed_due_at == utc(2026, 12, 15, 0, 0)  # 火曜 9:00 JST
    assert timer.armed_token != first.arm_token
    assert [e.arm_token for e in h.scheduler.events()] == [timer.armed_token]

    h.service.complete([admitted])
    after = h.store.get("demo", "sched-morning-brief")
    assert after.status == "active" and after.completed_token == first.arm_token


def test_fire_after_downtime_skips_the_missed_occurrences():
    h = make_timer_harness(utc(2026, 12, 11, 3, 0))
    cron = ScheduleSpec("contoso", "demo", "hourly", "0 * * * *", "UTC", False, "毎時")
    h.service.sync([cron])
    first = h.scheduler.arrive()
    h.now = utc(2026, 12, 11, 8, 30)  # 5時間止まっていた

    h.service.admit(first)

    assert h.store.get("demo", "sched-hourly").armed_due_at == utc(2026, 12, 11, 9, 0)


def test_old_occurrence_that_arrives_after_the_next_was_armed_is_discarded():
    h = make_timer_harness(utc(2026, 12, 11, 3, 0))
    h.service.sync([BRIEF])
    first = h.scheduler.arrive()
    h.now = utc(2026, 12, 14, 0, 0, 5)
    h.service.complete([h.service.admit(first)])
    assert h.service.admit(first) == Discard("終わった回の写し")


def test_schedule_fire_that_cannot_store_unarms_the_next_message():
    h = make_timer_harness(utc(2026, 12, 11, 3, 0))
    h.service.sync([BRIEF])
    first = h.scheduler.arrive()
    h.now = utc(2026, 12, 14, 0, 0, 5)
    h.store.conflicts_to_inject = 1

    with pytest.raises(TimerConflict):
        h.service.admit(first)

    assert h.scheduler.events() == []  # 次の回の予定は取り消した


def test_sync_twice_changes_nothing():
    h = make_timer_harness(utc(2026, 12, 11, 3, 0))
    h.service.sync([BRIEF])
    stored, scheduled = h.store.only(), dict(h.scheduler.scheduled)
    report = h.service.sync([BRIEF])
    assert h.store.only() == stored and h.scheduler.scheduled == scheduled
    assert "変更なし" in report[0]


def test_sync_updates_the_note_without_rearming():
    h = make_timer_harness(utc(2026, 12, 11, 3, 0))
    h.service.sync([BRIEF])
    token = h.store.only().armed_token
    edited = ScheduleSpec(**{**BRIEF.__dict__, "note": "新しい指示"})
    h.service.sync([edited])
    assert (h.store.only().note, h.store.only().armed_token) == ("新しい指示", token)


def test_sync_rearms_when_the_cron_changes_and_cancels_the_old_message():
    h = make_timer_harness(utc(2026, 12, 11, 3, 0))
    h.service.sync([BRIEF])
    old = h.store.only()
    moved = ScheduleSpec(**{**BRIEF.__dict__, "cron": "30 9 * * 1-5"})

    h.service.sync([moved])

    timer = h.store.only()
    assert timer.armed_due_at == utc(2026, 12, 14, 0, 30)
    assert timer.armed_token != old.armed_token
    assert old.armed_sequence_number in h.scheduler.cancelled
    assert [e.arm_token for e in h.scheduler.events()] == [timer.armed_token]


def test_sync_rearms_a_lost_arm_but_not_one_that_is_just_being_delivered():
    h = make_timer_harness(utc(2026, 12, 11, 3, 0))
    h.service.sync([BRIEF])
    token = h.store.only().armed_token

    h.now = utc(2026, 12, 14, 0, 5)  # 予定を5分過ぎた。worker が起きて処理している最中かもしれない
    h.service.sync([BRIEF])
    assert h.store.only().armed_token == token

    h.now = utc(2026, 12, 14, 0, 30)  # 30分過ぎても fire されない = arm が失われた
    h.service.sync([BRIEF])
    assert h.store.only().armed_token != token
    assert h.store.only().armed_due_at == utc(2026, 12, 15, 0, 0)


def test_sync_cancels_what_left_the_config_and_reactivates_it_when_it_returns():
    h = make_timer_harness(utc(2026, 12, 11, 3, 0))
    h.service.sync([BRIEF])
    sequence = h.store.only().armed_sequence_number

    report = h.service.sync([])
    assert h.store.only().status == "cancelled" and sequence in h.scheduler.cancelled
    assert h.scheduler.scheduled == {} and "cancelled" in report[0]

    h.service.sync([BRIEF])
    assert h.store.only().status == "active" and len(h.scheduler.scheduled) == 1


def test_sync_leaves_agent_followups_alone():
    h = make_timer_harness(utc(2026, 12, 11, 3, 0))
    followup = set_followup(h)
    h.service.sync([])
    assert h.store.get("demo", followup.id).status == "active"


def test_cancel_of_a_followup_that_already_fired_is_refused_and_it_still_becomes_done():
    h = make_timer_harness()
    timer = h.service.set_followup("t", "demo", NOW + timedelta(hours=1), "確認")
    admitted = h.service.admit(h.scheduler.arrive())
    with pytest.raises(TimerError, match="すでに起きている"):
        h.service.cancel_followup("demo", timer.id)
    h.service.complete([admitted])
    assert h.store.only().status == "done"
