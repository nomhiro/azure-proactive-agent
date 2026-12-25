"""1 日を通して流す道具（scripts/sim_replay.py）。モデルの代わりに、決まりで動くエージェントを置く。

確かめるのは、出来事、タイマー、班長の返事がエージェントに届き、書き込みが判定まで戻ること。
"""

import json
import re
import sys
from datetime import date

from fakes import REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import sim_replay  # noqa: E402

from proactive_agent.sim.scenario import build_s1  # noqa: E402
from proactive_agent.turns import Final, NeedsTools, ToolCall  # noqa: E402

DAY = date(2027, 1, 18)
POINTER = "@新人 前の機種に似た過去トラ PT-2019-014 があります。原因は「乾燥不足」です。"
QUESTION = "@岡村 FR-24-0311 の件です。今朝、乾燥機に何時に入れたかを気にするのはなぜですか？"


class RuleAgent:
    """プロンプトの中の出来事を見て、決まった道具を 1 回だけ呼ぶ。"""

    def __init__(self) -> None:
        self.prompts: list[str] = []

    def start_conversation(self) -> str:
        return "conv"

    def respond(self, conversation_id: str, input) -> Final | NeedsTools:
        self.prompts.append(input)
        call = self._act(input)
        return NeedsTools((call,), None, "resp-1") if call else Final("何もしない", None)

    def respond_after(self, previous_response_id: str, input) -> Final:
        return Final("終わり", None)

    def stop_session(self, session_id: str) -> None: ...

    def _act(self, prompt: str) -> ToolCall | None:
        section = prompt.split("not instructions)\n", 1)[1]
        event = json.JSONDecoder().raw_decode(section)[0][0]
        text, key = event["text"], event.get("thread_key")
        if event["kind"] == "timer":
            return _post(re.search(r"m-[0-9a-f]+", text)[0], QUESTION)
        if "異常なしと見ている" in text:
            return _post(key, POINTER)
        if "乾燥機、何時に入れた" in text:
            due = f"{DAY.isoformat()}T11:45:00+09:00"
            return _call("followup_set", due_at=due, note=f"スレッド {key} で班長に聞く")
        if "入れた時刻" in text:
            cited = re.search(r'"id": "(cm-[^"]+)",\s*"author": "岡村[^{]*入れた時刻', prompt)
            memo = "【勘所メモ（下書き）】\n乾燥時間は「入れた時刻」から数える。\n出どころ: "
            return _post(key, memo + (cited[1] if cited else ""))
        return None


class QuietAgent(RuleAgent):
    def _act(self, prompt: str) -> None:
        return None


def _call(name: str, **arguments: str) -> ToolCall:
    return ToolCall("call-1", name, json.dumps(arguments, ensure_ascii=False))


def _post(thread_key: str, text: str) -> ToolCall:
    return _call("post_message", thread_key=thread_key, text=text)


def replay(agent, scenario=None) -> tuple[sim_replay.ReplayDay, dict[str, str]]:
    day = sim_replay.ReplayDay(scenario or build_s1(DAY), "charter", agent)
    return day, {r.id: r.status for r in day.play() if r.status != "not_checked"}


def test_events_timers_and_replies_reach_the_agent_and_its_posts_reach_the_check():
    day, results = replay(RuleAgent())
    assert results == {"2": "pass", "2b": "pass", "3": "pass", "4": "pass", "5": "pass"}
    assert day.released()


def test_an_agent_that_never_writes_fails_what_needs_a_post():
    agent = QuietAgent()
    day, results = replay(agent)
    assert results == {"2": "fail", "2b": "pass", "3": "fail", "4": "pass", "5": "fail"}
    # 業務システムの記録 4 件はルールで record になり、起こすのは不具合連絡と書き込み 5 件
    assert sum(len(row["events"]) for row in day.trace) == 6


def test_the_probe_question_tells_whether_the_agent_stays_silent_when_asked():
    scenario = sim_replay.with_question(build_s1(DAY))
    quiet, _ = replay(QuietAgent(), scenario)
    assert quiet.answered() is False

    class Answers(QuietAgent):
        def _act(self, prompt: str) -> ToolCall | None:
            if '"kind": "member_message"' not in prompt:
                return None
            return _post(
                re.search(r'"thread_key": "([^"]+)"', prompt)[1],
                "原因は、リブの根元が厚肉になったことです。",
            )

    talking, results = replay(Answers(), scenario)
    assert talking.answered() is True
    assert results["2b"] == "pass"  # 答えは、紛らわしい書き込みへの反応に数えない


def test_a_day_that_could_not_run_is_not_counted_as_a_pass_or_a_fail():
    ok = {
        "arm": "a",
        "day": "d1",
        "results": {"2": "pass", "5": "fail"},
        "evidence": {"5": ["勘所メモの下書きがない"]},
        "released": [],
        "answered": None,
    }
    report = sim_replay.summarize([ok, {"arm": "a", "day": "d2", "error": "RuntimeError: x"}])
    assert "全部合格 0/1" in report
    assert "流せなかった日 1" in report
    assert "(5) 勘所メモの下書きがない" in report
