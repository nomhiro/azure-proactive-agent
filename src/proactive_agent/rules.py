"""ルールと、担当割り当てによるルーティング（設計書 4.2）。純粋関数だけを置く。

ルールは組織の必須ルール、プロジェクトのルール、学習から提案されたルール（learned）の順に評価し、
各層で最初に当たったものを採る。上の層の決まった判断（wake、record、ignore）は、下の層のルールで
書き換えられない。action が triage のルールは「モデルに回す」という道筋で、判断ではない。
プロジェクトの層の triage には、その下の learned のルールが取って代わってよい（19章）。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from fnmatch import fnmatchcase
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from proactive_agent.events import Urgency
from proactive_agent.gateway import GatewayEvent, github_repo, resolve_path

Scalar = str | bool | int | float
RuleAction = Literal["wake", "record", "ignore", "triage"]  # triage = モデルに回す
# プロジェクトごとの GitHub の実行先（設計書 20章）。sim は模擬（Cosmos DB）、live は本物の GitHub
GitHubTarget = Literal["sim", "live"]


AssignmentSource = Literal["github", "workplace", "chat"]


class Assignment(BaseModel):
    """どのイベントをどのプロジェクトが担当するか。M2 は管理者が登録した有効なものだけ（D10）。

    振り分けの鍵は送り元で決まる。github は repo、workplace は職場の ID（`data.workplace`）、
    chat はプロジェクト（`data.project_id`。担当があるプロジェクトにだけ届く）。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    assignment_id: str
    tenant_id: str
    project_id: str
    source: AssignmentSource
    repos: list[str] = []  # github の担当は repo 単位（12.2）。"contoso/checkout-api"
    workplaces: list[str] = []  # workplace の担当は職場の ID 単位（21.16 の 5）。"k2-door"
    # GitHub への呼び出しの実行先（書き込みも読み取りも）。既定は sim で、本物を呼ばない
    github: GitHubTarget = "sim"
    # 担当者にできる、本文で @メンションしてよい GitHub のログイン。live では必須
    allowed_logins: list[str] = []
    created_by: Literal["admin"] = "admin"
    status: Literal["active"] = "active"

    @model_validator(mode="after")
    def _keys_match_source(self) -> Assignment:
        name = self.assignment_id
        if bool(self.repos) != (self.source == "github"):
            raise ValueError(f"{name}: repos は source: github のときだけ、必ず書く")
        if bool(self.workplaces) != (self.source == "workplace"):
            raise ValueError(f"{name}: workplaces は source: workplace のときだけ、必ず書く")
        if self.source != "github" and (self.github != "sim" or self.allowed_logins):
            raise ValueError(f"{name}: github と allowed_logins を書けるのは source: github だけ")
        return self

    @model_validator(mode="after")
    def _live_needs_allowed_logins(self) -> Assignment:
        if self.github == "live" and not self.allowed_logins:
            raise ValueError(f"{self.assignment_id}: github: live には allowed_logins が要る")
        return self


class Condition(BaseModel):
    """data のドット区切りパスに対する条件。演算子はちょうど1つ書く。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    equals: Scalar | None = None
    one_of: list[Scalar] | None = None
    contains: str | None = None  # 値が配列の要素に一致する、または文字列に含まれる
    endswith: str | None = None
    same_as: str | None = None  # 別のパスの値のどれかと一致する
    exists: bool | None = None

    @model_validator(mode="after")
    def _exactly_one_operator(self) -> Condition:
        operators = sorted(
            f for f in self.model_fields_set if f != "path" and getattr(self, f) is not None
        )
        if len(operators) != 1:
            raise ValueError(f"{self.path}: 演算子は1つだけ書く（書かれたもの: {operators}）")
        return self

    def holds(self, data: dict[str, Any]) -> bool:
        values = resolve_path(data, self.path)
        if self.exists is not None:
            return bool(values) == self.exists
        if self.equals is not None:
            return any(_same(v, self.equals) for v in values)
        if self.one_of is not None:
            return any(_same(v, e) for v in values for e in self.one_of)
        if self.contains is not None:
            return any(isinstance(v, str) and self.contains in v for v in values)
        if self.endswith is not None:
            return any(isinstance(v, str) and v.endswith(self.endswith) for v in values)
        if self.same_as is not None:
            others = resolve_path(data, self.same_as)
            return any(_same(v, o) for v in values for o in others)
        raise AssertionError("到達しない")


def _same(a: object, b: object) -> bool:
    """型も含めて一致を見る（True と 1、"1" と 1 を同じにしない）。"""
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, int | float) and isinstance(b, int | float):
        return a == b
    return type(a) is type(b) and a == b


class RuleMatch(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: str = "*"  # fnmatch のパターン
    where: list[Condition] = []  # すべて満たすとき当たる


class Collapse(BaseModel):
    """同じ key の wake が窓の中で続いたら、あとのものを record にまとめる（12.3、20章 B2）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # payload のドット区切りのパス。すべてのパスの値の組が同じなら「同じもの」とみなす。
    # run の ID のように再実行で変わらない値を選ぶ（変わる値を入れると、まとまらない）
    key: list[str] = Field(min_length=1)
    window_minutes: int = Field(gt=0, le=24 * 60)


class TriageRule(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    rule_id: str
    layer: Literal["org", "project", "learned"]
    match: RuleMatch
    action: RuleAction
    urgency: Urgency = "normal"
    # learned だけが持つ。期限を過ぎたら当たらない（棚卸しで延ばすかを決める。4.2）
    expires_at: datetime | None = None
    # action が wake のルールだけが持てる。なければ、当たるたびに起こす
    collapse: Collapse | None = None

    @model_validator(mode="after")
    def _expiry_only_for_learned(self) -> TriageRule:
        if self.layer == "learned":
            if self.expires_at is None or self.expires_at.tzinfo is None:
                raise ValueError(f"{self.rule_id}: learned には時刻帯つきの expires_at が要る")
        elif self.expires_at is not None:
            raise ValueError(f"{self.rule_id}: expires_at を持てるのは learned だけ")
        return self

    @model_validator(mode="after")
    def _collapse_only_for_wake(self) -> TriageRule:
        if self.collapse is not None and self.action != "wake":
            raise ValueError(f"{self.rule_id}: collapse を持てるのは action が wake のルールだけ")
        return self

    @model_serializer(mode="wrap")
    def _omit_absent_collapse(self, handler: Any) -> dict[str, Any]:
        """collapse のないルールは、項目ごと書かない。

        版のハッシュ（rules_version）と、Cosmos DB の文書が、collapse を足す前と同じ内容になる。
        項目を null で書くと、すでに有効な版のハッシュが変わって、版の検査が通らなくなる。
        collapse のないルールだけの版は、古いコードでも読める。
        """
        data = handler(self)
        if data.get("collapse") is None:
            data.pop("collapse", None)
        return data

    def matches(self, event: GatewayEvent) -> bool:
        return fnmatchcase(event.type, self.match.type) and all(
            c.holds(event.data or {}) for c in self.match.where
        )

    def in_force(self, now: datetime) -> bool:
        return self.expires_at is None or now < self.expires_at


class RuleSet(BaseModel):
    """組織の必須ルール（Git の config/rules.yaml）。プロジェクトのルールは Cosmos DB にある。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: str  # 正規化した内容のハッシュ。判断ログに org_version として残す
    org: list[TriageRule]


@dataclass(frozen=True)
class ProjectRules:
    """あるプロジェクトの、有効な版のルール。版がなければ（有効な印がない）ルールなし。"""

    project_id: str
    version: str | None
    rules: tuple[TriageRule, ...] = ()


def rules_version(rules: Iterable[TriageRule]) -> str:
    """ルールの並びの版。正規化した内容の SHA-256 の先頭12桁。順番も内容に含める。"""
    canonical = json.dumps(
        [r.model_dump(mode="json") for r in rules], sort_keys=True, ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode()).hexdigest()[:12]


def validate_project_rules(rules: Sequence[TriageRule], org: Sequence[TriageRule]) -> None:
    """プロジェクトの版に入れるルールの検査。Triage が読むときと、版を作るときの両方で通す。"""
    seen: set[str] = {r.rule_id for r in org}
    learned_started = False
    for rule in rules:
        if rule.layer == "org":
            raise ValueError(f"{rule.rule_id}: プロジェクトの版に org のルールは置けない")
        if rule.rule_id in seen:
            raise ValueError(f"{rule.rule_id}: rule_id が重複している（org との重複を含む）")
        seen.add(rule.rule_id)
        if rule.layer == "learned":
            learned_started = True
        elif learned_started:
            raise ValueError(f"{rule.rule_id}: project のルールは learned より前に置く")


@dataclass(frozen=True)
class RuleHit:
    rule: TriageRule


@dataclass(frozen=True)
class LastWake:
    """ある key で最後に wake と決めたイベント。etag は保存先が付ける（書き戻しの条件）。"""

    event_key: str
    at: datetime
    etag: str | None = None


CollapseStep = Literal["collapse", "claim", "pass"]


def collapsed_rule_id(rule_id: str) -> str:
    """まとめられた判断の rule_id。判断ログと影の評価の表示で、まとめられたことが分かる。"""
    return f"{rule_id}:collapsed"


def collapse_key(collapse: Collapse, event: GatewayEvent) -> str | None:
    """まとめる単位のハッシュ。パスのどれかが値を持たなければ None（まとめない）。"""
    values = [
        [v for v in resolve_path(event.data or {}, path) if v is not None] for path in collapse.key
    ]
    if not all(values):
        return None
    canonical = json.dumps({"paths": collapse.key, "values": values}, ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()[:32]


def collapse_step(
    last: LastWake | None, event_key: str, at: datetime, window: timedelta
) -> CollapseStep:
    """wake と決めたイベントを、直前の wake に対してどうするか。Triage と影の評価が同じ式を通る。

    collapse  直前の wake から窓の中（ちょうど窓の長さも含む）にある。record にまとめる
    claim     起こす。このイベントを「最後の wake」として記録する
    pass      起こす。記録は変えない。自分がすでに記録した（落ちたあとの再処理）か、
              記録より古いイベントが窓の外で遅れて届いた（記録を過去に戻さない）

    窓は最後の wake から数える。まとめられたイベントは窓を延ばさないので、失敗が続いても
    窓の長さごとに1回は起こす。
    """
    if last is None:
        return "claim"
    if last.event_key == event_key:
        return "pass"
    if abs(at - last.at) <= window:
        return "collapse"
    return "claim" if at > last.at else "pass"


def route(event: GatewayEvent, assignments: list[Assignment]) -> list[Assignment]:
    """イベントを担当するプロジェクト。担当がなければ空。1件が複数に届くこともある。

    鍵は送り元で決まる（Assignment）。github は repo、workplace は職場の ID、chat はプロジェクト。
    """
    active = [a for a in assignments if a.status == "active" and a.source == event.source]
    data = event.data or {}
    match event.source:
        case "github":
            repo = github_repo(data)
            if repo is None:
                return []
            return [a for a in active if repo.casefold() in {r.casefold() for r in a.repos}]
        case "workplace":
            workplace = data.get("workplace")
            return [a for a in active if workplace in a.workplaces]
        case "chat":
            project_id = data.get("project_id")
            return [a for a in active if a.project_id == project_id]
    return []


def apply_rules(
    event: GatewayEvent,
    org: Sequence[TriageRule],
    project: Sequence[TriageRule],
    now: datetime,
) -> RuleHit | None:
    """どのルールが決めるか。Triage と影の評価（shadow.py）が同じこの関数を通る。

    層の順は org、project、learned。各層で最初に当たったルールを見る。決まった判断なら、それを返す。
    triage（モデルに回す）なら、org の triage はそこで止め、project の triage は learned の層まで
    進む（学習したルールが、モデルに回していたイベントを引き取るため）。learned が決めなければ、
    最初の triage のルールを返す。期限を過ぎた learned は当たらない。
    """
    layers: list[list[TriageRule]] = [
        list(org),
        [r for r in project if r.layer == "project"],
        [r for r in project if r.layer == "learned" and r.in_force(now)],
    ]
    routed: RuleHit | None = None
    for layer, rules in zip(("org", "project", "learned"), layers, strict=True):
        found = next((r for r in rules if r.matches(event)), None)
        if found is None:
            continue
        if found.action != "triage":
            return RuleHit(found)
        routed = routed or RuleHit(found)
        if layer == "org":
            break
    return routed
