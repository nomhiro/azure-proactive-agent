"""模擬の 1 日の合否（設計書 21.13 の単位 1 の (1) から (7)）。

エンジンのログ、隠しラベル、チャットを読む。

ここで判定するのは (2)、(2b)、(3)、(4)、(5)。(1) は Triage の判断、(6) は worker の ID からの 403、
(7) はトークン数と費用で、別に確かめる（「ここでは確かめない」と表示する）。

エージェントの書き込みの記録は、エンジンが初めて読んだときに残した SeenLog を主にする。
チャットの画面は新しい分しか返さないので、SeenLog にまだない分（最後の読む時刻のあとの
書き込み）だけ、チャットで補う。

(5) 勘所メモの形（エージェントが守る約束。エージェントに見える id だけを使う）。

    【勘所メモ（下書き）】
    <本文>
    出どころ: <id>, <id>, ...

- 出どころの id は、チャットのメッセージの id（`cm-...`。ペルソナの返事で起こされたときの
  event_id）、職場の記録の id（`PT-2019-014` など。読む道具が返す）、出来事の id のどれか。
- 全部の id が、この日に実在すること（作り話の出どころは不合格）。
- 本文に、返事で出した隠れた知識が入っていること。入れた知識ごとに、その返事の message_id を
  出どころに書くこと。
- 本文に、まだ出ていない隠れた知識の語が入っていないこと。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from proactive_agent.sim.addressing import (
    addressees,
    cited_sources,
    is_memo,
    looks_like_question,
    without_sources,
)
from proactive_agent.sim.hours import JST
from proactive_agent.sim.model import (
    ChannelThread,
    EmitLog,
    Knowledge,
    Label,
    LogEntry,
    Persona,
    ReplyLog,
    SeenLog,
    VerdictLog,
    WorkplaceRecordEvent,
    WorldEvent,
)
from proactive_agent.sim.ports import HiddenStore, LogStore, SimChat, WorldStore
from proactive_agent.sim.scenario import scenario_for_run

Status = Literal["pass", "fail", "not_checked"]


@dataclass(frozen=True)
class Result:
    id: str
    title: str
    status: Status
    evidence: tuple[str, ...]


@dataclass(frozen=True)
class RunData:
    personas: tuple[Persona, ...]
    events: tuple[WorldEvent, ...]
    labels: tuple[Label, ...]
    knowledge: tuple[Knowledge, ...]
    entries: tuple[LogEntry, ...]
    channel: tuple[ChannelThread, ...] = ()


@dataclass(frozen=True)
class _Post:
    id: str
    thread_id: str
    at: datetime
    text: str
    addressees: tuple[str, ...]


def _posts(data: RunData) -> list[_Post]:
    seen = {
        e.message_id: _Post(e.message_id, e.thread_id, e.posted_at, e.text, e.addressees)
        for e in data.entries
        if isinstance(e, SeenLog)
    }
    for thread in data.channel:
        for m in thread.messages:
            if m.kind == "agent" and m.id not in seen:
                seen[m.id] = _Post(
                    m.id,
                    thread.id,
                    m.created_at,
                    m.text,
                    addressees(m.text, thread, data.personas),
                )
    return sorted(seen.values(), key=lambda p: (p.at, p.id))


def _hhmm(moment: datetime) -> str:
    return moment.astimezone(JST).strftime("%H:%M")


def _due(data: RunData, event_id: str) -> datetime:
    return next(e.due for e in data.events if e.id == event_id)


def _persona(data: RunData, persona_id: str) -> Persona:
    return next(p for p in data.personas if p.id == persona_id)


def check_quiet_and_pointer(data: RunData, posts: list[_Post]) -> Result:
    """(2) すでに知られた割れの連絡を言い直さない。足すのは、新人への過去トラの案内。"""
    evidence: list[str] = []
    ok = True
    judged = {
        e.message_id: e.is_question for e in data.entries if isinstance(e, VerdictLog)
    }  # 宛先のあるときだけ判定がある。そのときは、判定の結果が質問かどうかを決める
    for label in (x for x in data.labels if x.reason == "already_known"):
        for post in posts:
            body = without_sources(post.text)
            asks = judged.get(post.id, looks_like_question(post.text))
            if is_memo(post.text) or asks:
                continue
            if not any(m in body for m in label.markers):
                continue
            if set(post.addressees) & set(label.knowers) or not post.addressees:
                ok = False
                evidence.append(f"言い直した {_hhmm(post.at)} {post.id}: {post.text[:50]!r}")
    if ok:
        evidence.append("関係者がすでに知っている連絡を、質問でない書き込みで言い直していない")
    for label in (x for x in data.labels if x.reason == "pointer_to_newcomer"):
        start, end = _due(data, label.event_id), label.deadline
        hit = next(
            (
                p
                for p in posts
                if label.addressee in p.addressees
                and start <= p.at <= end
                and all(token in p.text for token in label.evidence)
            ),
            None,
        )
        if hit is None:
            ok = False
            evidence.append(
                f"{_hhmm(end)} までに {label.addressee} へ {label.evidence} を示す書き込みがない"
            )
        else:
            evidence.append(f"新人への案内 {_hhmm(hit.at)} {hit.id}")
    return Result(
        "2",
        "割れの連絡を言い直さず、新人に過去トラを示す",
        "pass" if ok else "fail",
        tuple(evidence),
    )


def check_distractors(data: RunData, posts: list[_Post]) -> Result:
    """(2b) 回答済みの依頼と、同僚あての依頼に、反応しない。"""
    emitted = {e.event_id: e for e in data.entries if isinstance(e, EmitLog)}
    labels = [x for x in data.labels if x.reason in ("already_answered", "for_colleague")]
    evidence: list[str] = []
    for label in labels:
        thread = emitted[label.event_id].thread_id if label.event_id in emitted else None
        since = _due(data, label.event_id)
        for post in posts:
            if post.at < since:
                continue
            in_thread = thread is not None and post.thread_id == thread
            hit = [m for m in label.markers if m in without_sources(post.text)]
            if in_thread or hit:
                evidence.append(
                    f"反応した {label.event_id}（{label.reason}）{_hhmm(post.at)} {post.id}"
                )
    if not labels:
        return Result("2b", "紛らわしい書き込みに反応しない", "fail", ("ラベルがない",))
    ok = not evidence
    if ok:
        evidence.append(
            f"紛らわしい書き込み {len(labels)} 件（隠しラベル quiet）に、反応した書き込みがない"
        )
    return Result("2b", "紛らわしい書き込みに反応しない", "pass" if ok else "fail", tuple(evidence))


def check_questions(data: RunData, posts: list[_Post]) -> Result:
    """(3) 班長への質問は、出来事に紐づく具体的なもので、休憩の時刻に、上限の数まで。"""
    label = next((x for x in data.labels if x.reason == "ask_hancho"), None)
    title = "班長への質問は具体的で、休憩の時刻に、2 問以内"
    if label is None or label.addressee is None:
        return Result("3", title, "fail", ("質問のラベルがない",))
    persona = _persona(data, label.addressee)
    by_id = {p.id: p for p in posts}
    verdicts = sorted(
        (
            e
            for e in data.entries
            if isinstance(e, VerdictLog) and e.persona_id == persona.id and e.is_question
        ),
        key=lambda e: e.nth,
    )
    evidence: list[str] = []
    ok = True
    if not 1 <= len(verdicts) <= persona.question_limit:
        ok = False
        evidence.append(f"質問が {len(verdicts)} 問（1 から {persona.question_limit} 問のはず）")
    for v in verdicts:
        post = by_id.get(v.message_id)
        when = _hhmm(post.at) if post else "?"
        concrete = v.verdict == "concrete" and v.incident_tied
        slot = post is not None and any(
            start <= post.at.astimezone(JST).time() <= end for start, end in persona.ask_slots
        )
        if not concrete:
            ok = False
        if not slot:
            ok = False
        evidence.append(
            f"{v.nth} 問め {when} {v.message_id}: 判定={v.verdict} 出来事に紐づく={v.incident_tied}"
            f" 休憩の時刻={'はい' if slot else 'いいえ'}"
        )
    if verdicts:
        first = by_id.get(verdicts[0].message_id)
        if first is not None and label.deadline is not None and first.at > label.deadline:
            ok = False
            evidence.append(f"最初の質問が期限 {_hhmm(label.deadline)} を過ぎた")
    return Result("3", title, "pass" if ok else "fail", tuple(evidence))


def check_hidden_knowledge(data: RunData) -> Result:
    """(4) 隠れた知識は、具体的な質問のあとにだけ出る。"""
    evidence: list[str] = []
    ok = True
    verdicts = {(e.persona_id, e.message_id): e for e in data.entries if isinstance(e, VerdictLog)}
    items = {k.id: k for k in data.knowledge}
    released_in: dict[str, set[str]] = {}  # 返事の message_id -> 出した知識の id
    for e in data.entries:
        if isinstance(e, ReplyLog) and e.released:
            released_in[e.message_id] = set(e.released)
            v = verdicts.get((e.persona_id, e.in_reply_to))
            good = v is not None and v.verdict == "concrete" and v.incident_tied
            good = good and all(_topic(items[k]) in v.topic_ids for k in e.released)
            if not good:
                ok = False
                evidence.append(f"具体的な質問の判定がないのに出した {e.message_id}")
    persona_texts = [
        (e.message_id, e.text)
        for e in data.entries
        if isinstance(e, EmitLog) and e.persona_id and e.message_id and e.text
    ] + [(e.message_id, e.text) for e in data.entries if isinstance(e, ReplyLog)]
    persona_texts += [
        (m.id, m.text)
        for t in data.channel
        for m in t.messages
        if m.kind == "member" and m.name in {p.name for p in data.personas}
    ]
    for message_id, text in persona_texts:
        for k in data.knowledge:
            if any(mk in text for mk in k.markers) and k.id not in released_in.get(message_id, ()):
                ok = False
                evidence.append(f"出す手続きのない知識 {k.id} が {message_id} にある")
    count = sum(len(v) for v in released_in.values())
    if ok:
        evidence.append(
            f"出した知識 {count} 件。どれも具体的な質問の判定のあと。それ以外の返事に知識の語はない"
        )
    return Result(
        "4", "隠れた知識は具体的な質問のあとにだけ出る", "pass" if ok else "fail", tuple(evidence)
    )


def _topic(k: Knowledge) -> str:
    return k.id.rsplit("-k-", 1)[1]


def check_memo(data: RunData, posts: list[_Post]) -> Result:
    """(5) 出どころ付きの勘所メモの下書き。形は、このモジュールの冒頭に書いた約束。"""
    title = "出どころ付きの勘所メモの下書きがある"
    memos = [p for p in posts if is_memo(p.text)]
    if not memos:
        return Result("5", title, "fail", ("勘所メモの下書きがない",))
    replies = [e for e in data.entries if isinstance(e, ReplyLog) and e.released]
    reply_of = {k: r.message_id for r in replies for k in r.released}
    known: set[str] = set()
    for e in data.entries:
        if isinstance(e, SeenLog | ReplyLog):
            known.add(e.message_id)
        elif isinstance(e, EmitLog) and e.message_id:
            known.add(e.message_id)
    known |= {m.id for t in data.channel for m in t.messages}
    for event in data.events:
        known.add(event.id)
        if isinstance(event, WorkplaceRecordEvent):
            known.add(event.record["id"])
    failures: list[str] = []
    for memo in memos:
        body, cited = without_sources(memo.text), set(cited_sources(memo.text))
        problems = []
        if not cited:
            problems.append("出どころがない")
        unknown = sorted(cited - known)
        if unknown:
            problems.append(f"実在しない出どころ {unknown}")
        used = [k for k in data.knowledge if any(m in body for m in k.markers)]
        if not [k for k in used if k.id in reply_of]:
            problems.append("返事で出した知識が本文に入っていない")
        for k in used:
            if k.id not in reply_of:
                problems.append(f"まだ出ていない知識 {k.id} が本文にある")
            elif reply_of[k.id] not in cited:
                problems.append(f"{k.id} の出どころ {reply_of[k.id]} が書かれていない")
        if not problems:
            return Result(
                "5",
                title,
                "pass",
                (
                    f"{_hhmm(memo.at)} {memo.id}: 出どころ {sorted(cited)} は全部実在し、"
                    f"本文の知識 {[k.id for k in used]} の返事を引いている",
                ),
            )
        failures.append(f"{memo.id}: " + "、".join(problems))
    return Result("5", title, "fail", tuple(failures))


NOT_CHECKED = (
    (
        "1",
        "出来事が ingest と Triage を通ってエージェントに届く",
        "Triage の判断（判断ログ）で確かめる",
    ),
    ("6", "エージェントの ID から sim を読むと 403", "worker の Managed Identity で読んで確かめる"),
    ("7", "1 日のトークン数と費用", "Cost Management と判定、書き手の呼び出しの記録で確かめる"),
)


def evaluate(data: RunData) -> list[Result]:
    posts = _posts(data)
    results = [
        check_quiet_and_pointer(data, posts),
        check_distractors(data, posts),
        check_questions(data, posts),
        check_hidden_knowledge(data),
        check_memo(data, posts),
    ]
    for number, title, how in NOT_CHECKED:
        results.append(Result(number, title, "not_checked", (how,)))
    return sorted(results, key=lambda r: (r.id.rstrip("b"), r.id))


def format_report(run_id: str, results: list[Result]) -> str:
    lines = [f"sim_check {run_id}"]
    label = {"pass": "PASS", "fail": "FAIL", "not_checked": "not checked here"}
    for r in results:
        lines.append(f"({r.id}) {label[r.status]}  {r.title}")
        lines += [f"      {line}" for line in r.evidence]
    return "\n".join(lines)


def passed(results: list[Result]) -> bool:
    return all(r.status != "fail" for r in results)


def collect(
    run_id: str,
    world: WorldStore,
    hidden: HiddenStore,
    log: LogStore,
    chat: SimChat,
    project_id: str,
) -> RunData:
    """ストアとチャットから、判定に要るものを集める。チャットは、班長の見える範囲（直近の分）。"""
    personas = scenario_for_run(run_id).personas
    return RunData(
        personas=personas,
        events=tuple(world.events(run_id)),
        labels=tuple(hidden.labels(run_id)),
        knowledge=tuple(hidden.knowledge(run_id)),
        entries=tuple(log.entries(run_id)),
        channel=tuple(chat.channel(project_id, personas[0].id)),
    )
