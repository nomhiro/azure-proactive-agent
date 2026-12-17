"""Triage（設計書 4.2）。判断の型と、events の1件を処理する状態の移り変わり。

1つの判断は2つの状態を通る。

  decided    判断を判断ログ（Cosmos DB）に書いた。まだ inbox や保留に届けていない
  delivered  wake は inbox に送った、record は保留に書いた（ignore は届けるものがない）

判断を先に保存するので、判断と配信のあいだで落ちても、再配信されたメッセージは保存した判断を使って
配信からやり直す。モデルは呼び直さない（呼び直すと確率が揺れ、同じイベントが別の判断になりうる）。
inbox への送信は、MessageId が同じなので、Service Bus の重複検出が二重送信を弾く。
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict

from proactive_agent.chat import is_valid_thread_key
from proactive_agent.events import InboxEvent, Urgency
from proactive_agent.gateway import (
    CHAT_MESSAGE_TYPE,
    CHAT_SOURCE,
    WORKPLACE_SOURCE,
    GatewayEvent,
    summarize,
)
from proactive_agent.registry import Config
from proactive_agent.rules import (
    Assignment,
    LastWake,
    ProjectRules,
    RuleHit,
    TriageRule,
    apply_rules,
    collapse_key,
    collapse_step,
    collapsed_rule_id,
    route,
)
from proactive_agent.workplace import WorkplaceRecord, record_from_event

log = logging.getLogger(__name__)

Decision = Literal["wake", "record", "ignore"]
NO_PROJECT = "(none)"
# 最大の確率がこれに届かないモデルの判断は record にする（設計書 4.2）。調整は M6 の評価で行う。
CONFIDENCE_THRESHOLD = 0.6
CHARTER_EXCERPT_CHARS = 2000
# まとめる状態の書き込みで、他の Triage と続けてぶつかったときの上限。超えたら例外にして、
# メッセージの再配信に任せる（判断はまだ保存していないので、やり直せる）
MAX_COLLAPSE_ATTEMPTS = 5


class TriageDecision(BaseModel):
    """判断ログの1件。Cosmos DB のコンテナー decisions に入る（パーティションキーは event_key）。"""

    model_config = ConfigDict(extra="ignore")  # Cosmos DB が足す _etag などは読み捨てる

    id: str  # f"{event_key}:{project_id}"。重複扱いは末尾に :dup:<sequence_number>
    event_key: str
    project_id: str
    tenant_id: str
    decision: Decision
    decided_by: Literal["dedupe", "rule", "model"]
    rule_id: str | None = None
    # 組織のルール（Git）の版と、プロジェクトの有効な版。M6 より前の判断には org_version と
    # project_version がない。ruleset_version は両方を合わせたもの（combined_version）
    ruleset_version: str
    org_version: str | None = None
    project_version: str | None = None
    probabilities: dict[str, float] | None = None  # モデルが返した値そのまま
    # モデルが選んだ判断そのもの（しきい値で record に倒す前。拒否なら None）。集計の案は、これが
    # decision と同じ判断だけを数える（M6）。M6 より前の判断にはない
    model_choice: Decision | None = None
    confidence: float | None = None
    urgency: Urgency = "normal"
    reason: str
    # wake を record にまとめたとき、まとめ先（同じ key で起こしたイベント）の event_key（20章 B2）
    collapsed_into: str | None = None
    status: Literal["decided", "delivered"]
    # events のメッセージの sequence number。同じメッセージの再配信と、窓の外で再び届いた
    # 同じイベントを見分けるのに使う（再配信は同じ番号、届き直したものは新しい番号）。
    sequence_number: int
    event_type: str
    subject: str | None = None
    received_at: datetime
    decided_at: datetime


class PendingEvent(BaseModel):
    """record の保留イベント。brief が読んで既読にする。コンテナー pending（/project_id）。"""

    model_config = ConfigDict(extra="ignore")

    id: str  # inbox の event_id と同じ決め方
    project_id: str
    tenant_id: str
    event_key: str
    event_type: str
    subject: str | None
    summary: str
    urgency: Urgency
    received_at: datetime
    decision_id: str
    reason: str
    # brief が既読にした印（M3）。read_by は、既読にした timer イベントの event_id。
    read_by: str | None = None
    read_at: datetime | None = None


@dataclass(frozen=True)
class ModelVerdict:
    """Decisions API の答え。choice が None なら、モデルが回答を拒否した。"""

    choice: Decision | None
    probabilities: dict[str, float]
    confidence: float | None
    urgency: Urgency


class DecisionPort(Protocol):
    def decide(self, summary: str, charter_excerpt: str) -> ModelVerdict: ...


class DecisionStore(Protocol):
    def get(self, event_key: str, decision_id: str) -> TriageDecision | None: ...

    def create(self, decision: TriageDecision) -> bool:
        """なければ書いて True。同じ id がすでにあれば何もせず False。"""
        ...

    def replace(self, decision: TriageDecision) -> None: ...


class PendingStore(Protocol):
    def add(self, item: PendingEvent) -> None:
        """なければ書く。すでにあれば何もしない（再配信で、既読の印を消さない）。"""
        ...


class CollapseStore(Protocol):
    """「ある key で最後に wake と決めたイベント」。key は (project, rule, collapse_key)。"""

    def get(self, project_id: str, rule_id: str, key: str) -> LastWake | None: ...

    def claim(
        self, project_id: str, rule_id: str, key: str, wake: LastWake, seen: LastWake | None
    ) -> bool:
        """読んだ状態（seen。なければ None）から wake に書き換える。他が先に書いていたら False。"""
        ...


class InboxSender(Protocol):
    def send(self, event: InboxEvent) -> None: ...


class CharterReader(Protocol):
    def __call__(self, tenant_id: str, project_id: str) -> str: ...


class ProjectRulesSource(Protocol):
    def get(self, project_id: str) -> ProjectRules:
        """プロジェクトの有効な版のルール。読めず、最後に読めた版もなければ例外にする。"""
        ...


class EventArchiveWriter(Protocol):
    def add(self, event: GatewayEvent, at: datetime) -> None:
        """なければ書く。影の評価がイベントの本文を引き直すための控え（M6）。"""
        ...


class WorkplaceWriter(Protocol):
    def upsert(self, record: WorkplaceRecord) -> bool:
        """記録の写しを書く（記録の id がキー）。保存済みのほうが新しければ書かず False。"""
        ...


@dataclass(frozen=True)
class TriageDeps:
    config: Config
    decisions: DecisionStore
    pending: PendingStore
    inbox: InboxSender
    model: DecisionPort
    charter: CharterReader
    rules: ProjectRulesSource
    archive: EventArchiveWriter
    collapse: CollapseStore
    workplace: WorkplaceWriter
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)


def combined_version(org_version: str, project_version: str | None) -> str:
    """判断ログの ruleset_version。組織の版とプロジェクトの版を合わせる。"""
    return f"{org_version}+{project_version or '-'}"


def inbox_event_id(event_key: str, project_id: str) -> str:
    """inbox の event_id と MessageId、pending の id。同じ入力からは必ず同じ値になる。"""
    return hashlib.sha256((event_key + project_id).encode()).hexdigest()[:32]


def triage_one(event: GatewayEvent, sequence_number: int, deps: TriageDeps) -> list[TriageDecision]:
    """events の1件を処理する。担当するプロジェクトごとに判断を1件ずつ返す。

    同じメッセージの再配信は、保存した判断をそのまま使い、何も足さない。別のメッセージとして
    届いた同じイベント（窓の外の重複）は、dedupe の判断を別の id で足して、配信しない。
    """
    if event.source == WORKPLACE_SOURCE:
        # 業務システムの写しは、担当や判断に関わらず、判断より前に書く（記録の id がキーで冪等）。
        # 書けなければここで落ちて、再配信でやり直す
        deps.workplace.upsert(record_from_event(event))
    targets = route(event, deps.config.assignments)
    if targets:
        # 担当のあるイベントだけを残す。判断より前に書くので、判断のあるイベントには必ず本文がある。
        deps.archive.add(event, deps.clock())
    return [_triage_for(event, sequence_number, a, deps) for a in targets or [None]]


def _triage_for(
    event: GatewayEvent, sequence_number: int, assignment: Assignment | None, deps: TriageDeps
) -> TriageDecision:
    key = event.event_key
    project_id = assignment.project_id if assignment else NO_PROJECT
    decision_id = f"{key}:{project_id}"

    doc = deps.decisions.get(key, decision_id)
    if doc is None:
        doc = _decide(event, sequence_number, assignment, deps)
        if not deps.decisions.create(doc):
            # 別のメッセージが先に書いた。読み直して、先に書かれたものとして扱う。
            existing = deps.decisions.get(key, decision_id)
            if existing is None:
                raise RuntimeError(f"判断 {decision_id} を作れず、読むこともできない")
            doc = existing

    if doc.status == "decided":
        # 判断は済んだが、配信の前に落ちた。保存した判断で配信からやり直す。
        _deliver(doc, event, deps)
        doc = doc.model_copy(update={"status": "delivered"})
        deps.decisions.replace(doc)

    if doc.sequence_number == sequence_number:
        return doc
    dup = _duplicate_of(doc, event, sequence_number, deps)
    deps.decisions.create(dup)  # 同じ重複のメッセージが再配信されたときは、すでにあってよい
    log.info("重複 event_key=%s project=%s seq=%d を捨てた", key, project_id, sequence_number)
    return dup


def _decide(
    event: GatewayEvent, sequence_number: int, assignment: Assignment | None, deps: TriageDeps
) -> TriageDecision:
    now = deps.clock()
    org = deps.config.ruleset
    project = deps.rules.get(assignment.project_id) if assignment else None
    project_version = project.version if project else None
    base = {
        "event_key": event.event_key,
        "ruleset_version": combined_version(org.version, project_version),
        "org_version": org.version,
        "project_version": project_version,
        "sequence_number": sequence_number,
        "event_type": event.type,
        "subject": event.subject,
        "received_at": event.time,
        "decided_at": now,
    }
    if assignment is None:
        return TriageDecision(
            **base,
            id=f"{event.event_key}:{NO_PROJECT}",
            project_id=NO_PROJECT,
            tenant_id=NO_PROJECT,
            decision="ignore",
            decided_by="rule",
            rule_id="routing:no-assignment",
            urgency="low",
            reason="担当するプロジェクトがない",
            status="delivered",  # 届けるものがない
        )

    scope = {
        **base,
        "id": f"{event.event_key}:{assignment.project_id}",
        "project_id": assignment.project_id,
        "tenant_id": assignment.tenant_id,
    }
    assert project is not None
    hit = apply_rules(event, org.org, project.rules, now)
    if hit is not None and hit.rule.action != "triage":
        return _by_rule(scope, hit, event, deps)
    return _by_model(scope, event, assignment, hit, deps)


def _collapsed_into(
    rule: TriageRule, event: GatewayEvent, project_id: str, deps: TriageDeps
) -> LastWake | None:
    """wake のルールが collapse を持ち、窓の中に同じ key の wake があるとき、そのまとめ先。

    まとめないときは None。このイベントが起こす側なら、必要に応じて「最後の wake」を書く。
    書くのは判断を保存するより前なので、落ちたあとの再処理は、自分の印（event_key が同じ）を
    見て同じ答え（起こす）になる。他の Triage が同じ key を同時に書こうとしたら、etag が合わず
    負けた側が読み直して、まとめる側に回る。起こすのはちょうど1件になる。
    """
    if rule.collapse is None:
        return None
    key = collapse_key(rule.collapse, event)
    if key is None:
        log.warning("ルール %s の collapse の key を作れない。まとめずに起こす", rule.rule_id)
        return None
    window = timedelta(minutes=rule.collapse.window_minutes)
    mine = LastWake(event.event_key, event.time)
    for _ in range(MAX_COLLAPSE_ATTEMPTS):
        last = deps.collapse.get(project_id, rule.rule_id, key)
        step = collapse_step(last, event.event_key, event.time, window)
        if step == "collapse":
            return last
        if step == "pass" or deps.collapse.claim(project_id, rule.rule_id, key, mine, last):
            return None
    raise RuntimeError(
        f"ルール {rule.rule_id} の collapse の状態を {MAX_COLLAPSE_ATTEMPTS} 回続けて書けない"
    )


def _by_rule(scope: dict, hit: RuleHit, event: GatewayEvent, deps: TriageDeps) -> TriageDecision:
    rule = hit.rule
    assert rule.action != "triage"
    anchor = _collapsed_into(rule, event, scope["project_id"], deps)
    if anchor is not None:
        assert rule.collapse is not None
        seconds = abs((event.time - anchor.at).total_seconds())
        return TriageDecision(
            **scope,
            decision="record",
            decided_by="rule",
            rule_id=collapsed_rule_id(rule.rule_id),
            urgency=rule.urgency,
            collapsed_into=anchor.event_key,
            reason=(
                f"ルール {rule.rule_id}（{rule.layer}）は wake と決めたが、同じ key の wake "
                f"（event_key={anchor.event_key}）が {seconds:.0f} 秒の差であり、"
                f"{rule.collapse.window_minutes} 分の窓の中なので、1件にまとめて record にした"
            ),
            status="decided",
        )
    return TriageDecision(
        **scope,
        decision=rule.action,
        decided_by="rule",
        rule_id=rule.rule_id,
        urgency=rule.urgency,
        reason=f"ルール {rule.rule_id}（{rule.layer}）が {rule.action} と決めた",
        status="delivered" if rule.action == "ignore" else "decided",
    )


def _by_model(
    scope: dict, event: GatewayEvent, assignment: Assignment, hit: RuleHit | None, deps: TriageDeps
) -> TriageDecision:
    charter = deps.charter(assignment.tenant_id, assignment.project_id)[:CHARTER_EXCERPT_CHARS]
    verdict = deps.model.decide(summarize(event), charter)
    rule_id = hit.rule.rule_id if hit else None
    routed_by = f"ルール {rule_id} がモデルに回した。" if hit else "どのルールにも当たらなかった。"

    if verdict.choice is None:
        decision: Decision = "record"
        reason = f"{routed_by}モデルが回答を拒否したので record にした"
    else:
        top = verdict.probabilities.get(verdict.choice, 0.0)
        if top < CONFIDENCE_THRESHOLD:
            decision = "record"
            reason = (
                f"{routed_by}モデルは {verdict.choice} を選んだが、確率 {top:.2f} が"
                f"しきい値 {CONFIDENCE_THRESHOLD} に届かないので record にした"
            )
        else:
            decision = verdict.choice
            reason = f"{routed_by}モデルが {decision} を確率 {top:.2f} で選んだ"
    return TriageDecision(
        **scope,
        decision=decision,
        decided_by="model",
        rule_id=rule_id,
        probabilities=verdict.probabilities,
        model_choice=verdict.choice,
        confidence=verdict.confidence,
        urgency=verdict.urgency,
        reason=reason,
        status="delivered" if decision == "ignore" else "decided",
    )


def _duplicate_of(
    doc: TriageDecision, event: GatewayEvent, sequence_number: int, deps: TriageDeps
) -> TriageDecision:
    return TriageDecision(
        id=f"{doc.id}:dup:{sequence_number}",
        event_key=doc.event_key,
        project_id=doc.project_id,
        tenant_id=doc.tenant_id,
        decision="ignore",
        decided_by="dedupe",
        ruleset_version=doc.ruleset_version,
        org_version=doc.org_version,
        project_version=doc.project_version,
        urgency="low",
        reason=f"重複。{doc.id} は sequence {doc.sequence_number} で処理済み（{doc.decision}）",
        status="delivered",
        sequence_number=sequence_number,
        event_type=event.type,
        subject=event.subject,
        received_at=event.time,
        decided_at=deps.clock(),
    )


def _chat_thread_key(event: GatewayEvent) -> str | None:
    """チャットの書き込みなら、そのスレッドの key。run が履歴を付け、返事の宛先にする。"""
    if event.source != CHAT_SOURCE or event.type != CHAT_MESSAGE_TYPE:
        return None
    key = (event.data or {}).get("thread_key")
    return key if isinstance(key, str) and is_valid_thread_key(key) else None


def _deliver(doc: TriageDecision, event: GatewayEvent, deps: TriageDeps) -> None:
    event_id = inbox_event_id(doc.event_key, doc.project_id)
    summary = summarize(event)
    if doc.decision != "ignore":
        log.info(
            "配信 %s event_key=%s project=%s event_id=%s",
            doc.decision,
            doc.event_key,
            doc.project_id,
            event_id,
        )
    if doc.decision == "wake":
        deps.inbox.send(
            InboxEvent(
                event_id=event_id,
                tenant_id=doc.tenant_id,
                project_id=doc.project_id,
                kind="source",
                source="triage",
                event_key=doc.event_key,
                urgency=doc.urgency,
                received_at=doc.received_at,
                # M2 には GatewayEvent の保管先がない。エージェントに渡す内容は要約をここに持つ。
                text=f"{summary}\ntriage: {doc.reason}",
                thread_key=_chat_thread_key(event),
            )
        )
    elif doc.decision == "record":
        deps.pending.add(
            PendingEvent(
                id=event_id,
                project_id=doc.project_id,
                tenant_id=doc.tenant_id,
                event_key=doc.event_key,
                event_type=doc.event_type,
                subject=doc.subject,
                summary=summary,
                urgency=doc.urgency,
                received_at=doc.received_at,
                decision_id=doc.id,
                reason=doc.reason,
            )
        )
