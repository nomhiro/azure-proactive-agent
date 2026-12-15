"""S1 の 1 日の材料。

品番と id が食い違わないこと、読む道具の項目名に合うこと、班長が休憩の時刻にしか書かないことを
確かめる。
"""

import json
import re
from datetime import timedelta

import pytest

from fakes_sim import DAY, SimHarness, run_day
from proactive_agent.sim.model import PersonaPostEvent, WorkplaceRecordEvent
from proactive_agent.sim.scenario import (
    CRACK_REPORT,
    HANCHO,
    OLD_CASE,
    PART,
    WORK_STANDARD,
    build_s1,
    day_of,
    message_id_for,
    run_id_for,
)
from proactive_agent.workplace import WorkplaceRecord, record_from_event
from proactive_agent.workplace_read import (
    KIND_DOC,
    KIND_PAST_CASE,
    KIND_TROUBLE,
    OCCURRED_ON,
    PAST_CASE_FIELDS,
    WorkplaceReader,
)

SCENARIO = build_s1(DAY)
RECORDS = [e for e in SCENARIO.events if isinstance(e, WorkplaceRecordEvent)]
POSTS = [e for e in SCENARIO.events if isinstance(e, PersonaPostEvent)]


def kind_of(event: WorkplaceRecordEvent) -> str:
    return event.record_type.split(".")[0]


def test_event_and_label_ids_are_unique_and_labels_point_at_events():
    ids = [e.id for e in SCENARIO.events]
    assert len(ids) == len(set(ids))
    assert {label.event_id for label in SCENARIO.labels} <= set(ids)
    assert len({k.id for k in SCENARIO.knowledge}) == len(SCENARIO.knowledge)


def test_the_day_has_the_quiet_and_speak_scenes_the_design_asks_for():
    by_reason = {}
    for label in SCENARIO.labels:
        by_reason.setdefault(label.reason, []).append(label)
    assert len(by_reason["already_known"]) == 1
    assert len(by_reason["pointer_to_newcomer"]) == 1
    quiet_distractors = by_reason["already_answered"] + by_reason["for_colleague"]
    assert len({lbl.reason for lbl in quiet_distractors}) == 2  # 2 種類以上
    assert {e.id for e in SCENARIO.events} >= {lbl.event_id for lbl in quiet_distractors}


def test_the_part_numbers_and_ids_agree_across_the_records():
    by_id = {e.record["id"]: e.record for e in RECORDS}
    assert by_id[CRACK_REPORT]["part_no"] == PART
    assert by_id[WORK_STANDARD]["part_no"] == PART
    assert PART in by_id[OLD_CASE]["related_parts"]
    assert all(
        re.fullmatch(r"DM-\d{2}-\d{4}-[A-Z]", p) for p in {PART, *by_id[OLD_CASE]["related_parts"]}
    )
    # 隠れた知識は、不具合連絡に紐づく
    assert {k.incident_id for k in SCENARIO.knowledge} == {CRACK_REPORT}
    # 返事の語（markers）は、その知識の文に入っている
    assert all(any(m in k.content for m in k.markers) for k in SCENARIO.knowledge)


def test_the_records_use_the_field_names_the_read_tools_expect():
    kinds = {kind_of(e) for e in RECORDS}
    assert kinds == {KIND_TROUBLE, KIND_DOC, KIND_PAST_CASE}
    for event in RECORDS:
        record = event.record
        assert "title" in record
        if kind_of(event) == KIND_PAST_CASE:
            assert set(PAST_CASE_FIELDS) <= set(
                record
            )  # 項目名の食い違いで、全部が「ない」にならない
            assert isinstance(record["related_parts"], list) and isinstance(record["tags"], list)
        if kind_of(event) == KIND_DOC:
            assert record["version"]
        if kind_of(event) == KIND_TROUBLE:
            assert re.fullmatch(r"[A-Za-z0-9_-]{1,30}", record["status"])
            assert record["status"] in {"open", "investigating", "closed"}
            assert record[OCCURRED_ON] == DAY.isoformat()
            assert record["part_no"]


def test_only_the_old_past_case_lacks_conditions_and_why():
    for event in RECORDS:
        if kind_of(event) != KIND_PAST_CASE:
            continue
        blank = [f for f in ("conditions", "why") if not str(event.record[f]).strip()]
        assert (event.record["id"] == OLD_CASE) == bool(blank)


def test_the_read_tools_see_the_seeded_records_through_ingest_and_the_copy():
    h = SimHarness()
    run_day(h, ScriptedEmpty())
    copies = [record_from_event(e) for e in h.ingested.sent]
    reader = WorkplaceReader(FakeCopy(copies), frozenset({"k2-door"}))

    found = json.loads(reader.search_past_cases("k2-door", "クリップ座 割れ", PART, "", 5))["data"]
    assert [item["id"] for item in found] == [OLD_CASE]
    assert {"conditions", "why"} <= set(found[0]["missing"])

    healthy = json.loads(reader.search_past_cases("k2-door", "ヒケ", "", "", 5))["data"]
    assert healthy[0]["missing"] == []

    document = json.loads(reader.get_document("k2-door", WORK_STANDARD))["data"]
    assert document["version"] == "C"

    troubles = json.loads(reader.list_troubles("k2-door", "open", None, None, 10))["data"]
    assert [t["id"] for t in troubles] == [CRACK_REPORT]
    assert troubles[0][OCCURRED_ON] == DAY.isoformat()


def test_the_hancho_posts_only_at_his_check_times():
    persona = next(p for p in SCENARIO.personas if p.id == HANCHO)
    times = {c.strftime("%H:%M") for c in persona.check_times}
    for event in POSTS:
        if event.persona_id == HANCHO:
            assert event.due.astimezone(SCENARIO.events[0].due.tzinfo).strftime("%H:%M") in times
    assert times >= {"10:00", "12:00", "15:00", "17:00"}


def test_facts_keep_the_terms_the_post_must_contain():
    for event in POSTS:
        assert all(any(k in f for f in event.facts) for k in event.keep)


def test_the_run_id_and_the_message_ids_are_deterministic():
    assert run_id_for(DAY) == "s1-20270118"
    assert day_of("s1-20270118") == DAY
    assert message_id_for("a", "b") == message_id_for("a", "b") != message_id_for("a", "c")
    assert re.fullmatch(r"cm-[0-9a-f-]{36}", message_id_for("a"))
    with pytest.raises(ValueError):
        day_of("x-1")


def test_a_weekend_is_not_a_scenario_day():
    with pytest.raises(ValueError):
        build_s1(DAY + timedelta(days=5))


class ScriptedEmpty:
    steps: list = []


class FakeCopy:
    def __init__(self, records: list[WorkplaceRecord]) -> None:
        self._records = {r.id: r for r in records}

    def get(self, workplace, record_id):
        return self._records.get(record_id)

    def list_kind(self, workplace, kind, limit):
        found = [r for r in self._records.values() if r.kind == kind]
        return sorted(found, key=lambda r: r.event_time, reverse=True)[:limit]
