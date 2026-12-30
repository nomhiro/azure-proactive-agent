"""質問（ask_member）と勘所メモの検査。決まりは config/schedules.yaml の k2-door の本物を使う。"""

import json
from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError

from fakes import REPO_ROOT, InMemoryStore, make_timer_harness
from fakes_outbox import FakeChat
from fakes_workplace import ReadableWorkplace
from proactive_agent.asking import AskDesk, AskRule
from proactive_agent.chat import AGENT_AUTHOR, Author
from proactive_agent.memory import Memory, MemoryScope
from proactive_agent.schedules import load_schedules
from proactive_agent.sim.hours import JST
from proactive_agent.sim.scenario import HANCHO, PERSONAS
from proactive_agent.tools import PostBuffer, ToolContext, execute
from proactive_agent.turns import ToolCall
from proactive_agent.workplace_read import KIND_PAST_CASE, KIND_TROUBLE, WorkplaceReader

PROJECT = "k2-door"
RULES = load_schedules(REPO_ROOT / "config").asking[PROJECT]
OKAMURA = Author(kind="member", id=HANCHO, name="岡村（成形班長）")
NAKAGAWA = Author(kind="member", id="persona-shinjin", name="中川（生技の新人）")
SAID = "乾燥時間は、乾燥機に材料を入れた時刻から数える。電源を入れた時刻じゃない。"


def at(hhmm: str, day: int = 4) -> datetime:
    return datetime.fromisoformat(f"2027-01-{day:02d}T{hhmm}:00+09:00")  # 1-4 は月曜


class Desk:
    """1 日のあいだに何度も run が起きる舞台。書き込みは、run が終わるとチャットに届く。"""

    def __init__(self, rules=RULES) -> None:
        self.rules = rules
        self.chat = FakeChat()
        records = ReadableWorkplace()
        records.put("door", KIND_TROUBLE, {"id": "FR-24-0311", "title": "割れ"}, at("08:30"))
        records.put("door", KIND_PAST_CASE, {"id": "PT-2019-014", "title": "割れ"}, at("08:00"))
        self.workplace = WorkplaceReader(records, frozenset({"door"}))
        self.said("m-shinjin", NAKAGAWA, "記録を確認しました。", "cm-1", at("08:50"))
        self.said("m-shinjin", OKAMURA, SAID, "cm-2", at("10:00"))
        self.said("m-hancho", OKAMURA, "乾燥機の件、相談したい。", "cm-3", at("10:01"))

    def said(self, key, author, text, message_id, when, run_id=None) -> None:
        self.chat.add_message(
            PROJECT, key, message_id=message_id, author=author, text=text, at=when, run_id=run_id
        )

    def run(self, when: datetime, name: str, run_id: str = "", deliver: bool = True, **args) -> str:
        run_id = run_id or f"run-{when:%d%H%M%S}"
        posts = PostBuffer()
        ctx = ToolContext(
            Memory(MemoryScope("contoso", PROJECT), InMemoryStore()),
            make_timer_harness().service,
            self.chat,
            posts,
            workplace=self.workplace,
            asks=AskDesk(self.rules, run_id, JST, lambda: when),
        )
        result = execute(ToolCall("c1", name, json.dumps(args, ensure_ascii=False)), ctx)
        self.last_posts = [p.text for p in posts.posts]
        for n, p in enumerate(posts.posts if deliver else (), 1):
            message_id = f"{run_id}-{n:02d}"
            self.said(p.thread_key, AGENT_AUTHOR, p.text, message_id, when, run_id)
        return result

    def ask(self, when: datetime, **changes) -> str:
        args = {
            "thread_key": "m-shinjin",
            "member": "岡村",
            "incident_id": "FR-24-0311",
            "question": "乾燥時間は、何時から数えていますか。",
        }
        run = {k: changes.pop(k) for k in ("run_id", "deliver") if k in changes}
        return self.run(when, "ask_member", **run, **(args | changes))

    def post(self, text: str, thread_key: str = "m-shinjin") -> str:
        return self.run(at("10:02"), "post_message", thread_key=thread_key, text=text)


def test_the_configured_rule_matches_what_the_simulated_foreman_expects():
    persona = next(p for p in PERSONAS if p.id == HANCHO)
    (rule,) = RULES
    assert rule.member_id == persona.id
    assert rule.handles == persona.handles
    assert rule.daily_limit == persona.question_limit
    assert tuple((w.start, w.end) for w in rule.windows) == persona.ask_slots


def test_a_question_is_sent_with_the_address_and_the_incident_id():
    desk = Desk()
    assert desk.ask(at("09:30"), member="@班長").startswith("キューに入れた")
    assert desk.last_posts == ["@岡村 FR-24-0311 の件です。乾燥時間は、何時から数えていますか。"]


def test_the_third_question_of_the_day_is_refused_even_in_another_thread():
    """12-30 に起きたこと。1 問めと 2 問めのあと、14:30 の 3 問めは届かない。"""
    desk = Desk()
    desk.ask(at("09:30"))
    desk.ask(at("11:30"))
    refused = desk.ask(at("14:30"), thread_key="m-other")
    assert refused.startswith("Error:")
    assert "2027-01-05T09:30+09:00" in refused  # 次に聞けるのは翌日
    assert desk.last_posts == []
    assert desk.ask(at("09:30", day=5)).startswith("キューに入れた")


def test_after_the_limit_on_friday_the_next_time_is_monday():
    desk = Desk()
    desk.ask(at("09:30", day=8))
    desk.ask(at("11:30", day=8))
    assert "2027-01-11T09:30+09:00" in desk.ask(at("14:30", day=8))


def test_a_redelivered_run_does_not_count_its_own_question():
    desk = Desk()
    desk.ask(at("09:30"))
    desk.ask(at("11:30"), run_id="same")
    assert desk.ask(at("11:31"), run_id="same").startswith("キューに入れた")


@pytest.mark.parametrize(
    ("when", "next_time"),
    [
        (at("08:31"), "2027-01-04T09:30+09:00"),
        (at("10:02"), "2027-01-04T11:30+09:00"),
        (at("09:59"), "2027-01-04T11:30+09:00"),  # 届くのが枠の外になる
        (at("18:30"), "2027-01-05T09:30+09:00"),
        (at("09:45", day=9), "2027-01-11T09:30+09:00"),  # 土曜
    ],
)
def test_outside_the_windows_the_refusal_says_when_to_ask(when, next_time):
    desk = Desk()
    refused = desk.ask(when)
    assert refused.startswith("Error:") and next_time in refused
    assert desk.last_posts == []


@pytest.mark.parametrize(
    "changes",
    [
        {"incident_id": "PT-2019-014"},  # 過去トラ
        {"incident_id": "DM-24-0137-B"},  # 品番
        {"incident_id": "FR-99-9999"},
        {"question": "PT-2019-014 で 4 時間を数えるのは、なぜですか？"},
        {"question": "@中川 何時から数えていますか"},
        {"question": "1 問め\n2 問め"},
        {"question": " "},
        {"member": "中川"},
    ],
)
def test_a_question_that_breaks_a_rule_is_refused(changes):
    desk = Desk()
    assert desk.ask(at("09:30"), **changes).startswith("Error:")
    assert desk.last_posts == []


def test_a_question_to_the_foreman_cannot_go_around_the_tool():
    desk = Desk()
    assert "ask_member" in desk.post("@岡村 前に何が起きたのですか？")
    assert "ask_member" in desk.post("@班長 理由を教えてください。")
    assert "ask_member" in desk.post("前に何が起きたのですか？", thread_key="m-hancho")


def test_other_posts_are_not_touched():
    desk = Desk()
    for text, key in [
        ("@新人 過去トラ PT-2019-014 を見ましたか。", "m-shinjin"),
        ("原因は乾燥不足ですか、と品証が書いています。", "m-shinjin"),
        ("@岡村 記録を直しておきました。", "m-hancho"),
    ]:
        assert desk.post(text, thread_key=key).startswith("キューに入れた")


def test_a_project_without_rules_asks_with_post_message():
    desk = Desk(rules=())
    assert desk.ask(at("09:30")).startswith("Error:")
    assert desk.post("@岡村 何時からですか？").startswith("キューに入れた")


def memo(body: str = "「材料を入れた時刻から数える」とのこと。", sources: str = "cm-2, FR-24-0311"):
    return f"【勘所メモ（下書き）】\n岡村班長は、{body}\n出どころ: {sources}"


def test_a_memo_with_real_sources_and_the_members_words_is_posted():
    assert Desk().post(memo()).startswith("キューに入れた")


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        (memo(sources="cm-2, DM-24-0137-B"), "DM-24-0137-B"),  # 04-05 の流し直しの失敗
        (memo("材料を入れた時点から数えると説明した。"), "言い換えず"),  # 04-08 の失敗
        (memo("「材料を投入した時から数える」とのこと。"), "言い換えず"),
        (memo("「乾燥時間」の話をした。"), "言い換えず"),
        (memo(sources="FR-24-0311"), "cm-"),
        (memo().replace("出どころ: ", ""), "出どころ"),
        ("乾燥時間のメモ\n" + memo(), "1 行め"),
    ],
)
def test_a_memo_that_cannot_be_traced_is_refused(text, reason):
    desk = Desk()
    refused = desk.post(text)
    assert refused.startswith("Error:") and reason in refused
    assert desk.last_posts == []


def test_windows_out_of_order_are_rejected_when_the_config_is_loaded():
    window = {"start": "11:30", "end": "12:00"}
    earlier = {"start": "09:30", "end": "10:00"}
    base = {"member_id": "m", "handles": ["岡村"], "daily_limit": 2}
    with pytest.raises(ValidationError):
        AskRule.model_validate({**base, "windows": [window, earlier]})
    with pytest.raises(ValidationError):
        AskRule.model_validate({**base, "windows": [{"start": "12:00", "end": "11:30"}]})


def test_the_window_stays_open_until_shortly_before_its_end():
    (rule,) = RULES
    end = at("10:00")
    assert rule.is_open(end - timedelta(minutes=3))
    assert not rule.is_open(end)
