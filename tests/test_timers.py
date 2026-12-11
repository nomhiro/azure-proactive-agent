from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from proactive_agent.events import InboxEvent
from proactive_agent.timers import (
    Discard,
    Fire,
    Redelivery,
    Timer,
    next_occurrence,
    reconcile,
    timer_event_id,
    validate_cron,
)

NOW = datetime(2026, 12, 11, 0, 0, tzinfo=UTC)


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


# ---- 次の回の計算 ----


def test_weekday_brief_in_tokyo_is_midnight_utc():
    # 2026-12-11 は金曜。金曜 9:00 JST（= 00:00 UTC）ちょうどのあとは、次の月曜 9:00 JST。
    assert next_occurrence("0 9 * * 1-5", "Asia/Tokyo", utc(2026, 12, 11, 0, 0)) == utc(
        2026, 12, 14, 0, 0
    )


def test_next_occurrence_is_strictly_after_the_given_time():
    assert next_occurrence("*/3 * * * *", "UTC", utc(2026, 12, 11, 0, 3)) == utc(2026, 12, 11, 0, 6)


def test_next_occurrence_accepts_a_time_in_any_zone():
    jst = datetime.fromisoformat("2026-12-11T08:59:00+09:00")
    assert next_occurrence("0 9 * * 1-5", "Asia/Tokyo", jst) == utc(2026, 12, 11, 0, 0)


def test_a_time_skipped_by_daylight_saving_runs_right_after_the_gap():
    # 米国東部は 2026-03-08 の 2:00 が 3:00 に飛ぶ。2:30 の cron はその日の 3:00 に1回起きる。
    first = next_occurrence("30 2 * * *", "America/New_York", utc(2026, 3, 8, 0, 0))
    assert first == utc(2026, 3, 8, 7, 0)  # 3:00 EDT
    assert next_occurrence("30 2 * * *", "America/New_York", first) == utc(2026, 3, 9, 6, 30)


def test_naive_datetime_is_rejected():
    with pytest.raises(ValueError):
        next_occurrence("0 9 * * *", "UTC", datetime(2026, 12, 11, 0, 0))


@pytest.mark.parametrize(
    ("cron", "zone"), [("not a cron", "UTC"), ("0 9 * * *", "Mars/Olympus"), ("61 * * * *", "UTC")]
)
def test_bad_cron_or_zone_is_rejected(cron: str, zone: str):
    with pytest.raises(ValueError):
        validate_cron(cron, zone)


# ---- 型 ----


def make_timer(**changes) -> Timer:
    base = {
        "id": "fu-1",
        "tenant_id": "contoso",
        "project_id": "demo",
        "kind": "followup",
        "note": "返信を確かめる",
        "created_by": "agent",
        "created_at": NOW,
    }
    return Timer(**{**base, **changes})


def test_schedule_requires_cron_and_timezone():
    with pytest.raises(ValidationError):
        make_timer(kind="schedule")
    schedule = make_timer(kind="schedule", cron="0 9 * * 1-5", timezone="Asia/Tokyo")
    assert schedule.include_pending is False


def test_schedule_with_a_bad_cron_is_rejected():
    with pytest.raises(ValidationError):
        make_timer(kind="schedule", cron="nope", timezone="UTC")


def test_etag_is_read_from_cosmos_but_never_written_back():
    timer = Timer.model_validate({**make_timer().model_dump(mode="json"), "_etag": '"abc"'})
    assert timer.etag == '"abc"'
    assert "etag" not in timer.model_dump(mode="json")
    assert "_etag" not in timer.model_dump(mode="json")


def test_cosmos_system_fields_are_ignored():
    raw = {**make_timer().model_dump(mode="json"), "_rid": "x", "_ts": 1, "_self": "y"}
    assert Timer.model_validate(raw).id == "fu-1"


# ---- InboxEvent の timer 項目 ----


def timer_event(token: str = "t1", **changes) -> InboxEvent:
    base = {
        "event_id": timer_event_id("fu-1", token),
        "tenant_id": "contoso",
        "project_id": "demo",
        "kind": "timer",
        "source": "timer.followup",
        "received_at": NOW,
        "timer_id": "fu-1",
        "arm_token": token,
        "due_at": NOW,
    }
    return InboxEvent(**{**base, **changes})


def test_timer_event_needs_its_timer_fields():
    with pytest.raises(ValidationError):
        timer_event(arm_token=None)


def test_non_timer_event_must_not_carry_timer_fields():
    with pytest.raises(ValidationError):
        timer_event(kind="source")


def test_event_id_carries_timer_id_and_token():
    assert timer_event("abc").event_id == "fu-1:abc"


# ---- 起きた回の判定 ----


def test_timer_missing_from_the_store_is_discarded():
    assert reconcile(None, timer_event()) == Discard("timer がストアにない")


@pytest.mark.parametrize("status", ["cancelled", "done"])
def test_inactive_timer_is_discarded(status: str):
    timer = make_timer(status=status, armed_token="t1")
    assert reconcile(timer, timer_event("t1")) == Discard(f"timer は {status}")


def test_armed_token_is_a_new_occurrence_to_fire():
    assert reconcile(make_timer(armed_token="t1"), timer_event("t1")) == Fire()


def test_fired_token_is_a_redelivery():
    timer = make_timer(armed_token="t2", fired_token="t1")
    assert reconcile(timer, timer_event("t1")) == Redelivery()


def test_completed_token_is_a_stale_copy_even_when_it_is_also_the_fired_one():
    timer = make_timer(armed_token="t2", fired_token="t1", completed_token="t1")
    assert reconcile(timer, timer_event("t1")) == Discard("終わった回の写し")


def test_unknown_token_is_an_old_occurrence():
    timer = make_timer(armed_token="t2")
    result = reconcile(timer, timer_event("t0"))
    assert isinstance(result, Discard) and "古い回" in result.reason


def test_timer_with_nothing_armed_discards_every_token():
    assert isinstance(reconcile(make_timer(), timer_event("t1")), Discard)


def test_reconcile_does_not_change_the_timer():
    timer = make_timer(armed_token="t1", armed_due_at=NOW + timedelta(minutes=1))
    before = timer.model_dump()
    reconcile(timer, timer_event("t1"))
    assert timer.model_dump() == before
