"""ルールと、担当割り当てによるルーティング（設計書 4.2）。純粋関数だけを置く。

ルールは組織の必須ルールを先に、プロジェクトのルールを後に評価し、最初に当たったものを採る。
上の層に当たったイベントは、下の層のルールで書き換えられない。
"""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, model_validator

from proactive_agent.events import Urgency
from proactive_agent.gateway import GatewayEvent, github_repo, resolve_path

Scalar = str | bool | int | float
RuleAction = Literal["wake", "record", "ignore", "triage"]  # triage = モデルに回す


class Assignment(BaseModel):
    """どのイベントをどのプロジェクトが担当するか。M2 は管理者が登録した有効なものだけ（D10）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    assignment_id: str
    tenant_id: str
    project_id: str
    source: str
    repos: list[str]  # GitHub の担当は repo 単位（12.2）。"contoso/checkout-api"
    created_by: Literal["admin"] = "admin"
    status: Literal["active"] = "active"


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


class TriageRule(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    rule_id: str
    layer: Literal["org", "project"]  # learned は M6
    match: RuleMatch
    action: RuleAction
    urgency: Urgency = "normal"

    def matches(self, event: GatewayEvent) -> bool:
        return fnmatchcase(event.type, self.match.type) and all(
            c.holds(event.data or {}) for c in self.match.where
        )


class RuleSet(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    version: str  # 正規化した内容のハッシュ。判断ログに残す
    org: list[TriageRule]
    projects: dict[str, list[TriageRule]]


@dataclass(frozen=True)
class RuleHit:
    rule: TriageRule


def route(event: GatewayEvent, assignments: list[Assignment]) -> list[Assignment]:
    """イベントを担当するプロジェクト。担当がなければ空。1件が複数に届くこともある。"""
    repo = github_repo(event.data or {})
    if repo is None:
        return []
    return [
        a
        for a in assignments
        if a.status == "active"
        and a.source == event.source
        and repo.casefold() in {r.casefold() for r in a.repos}
    ]


def apply_rules(event: GatewayEvent, project_id: str, ruleset: RuleSet) -> RuleHit | None:
    for rule in [*ruleset.org, *ruleset.projects.get(project_id, [])]:
        if rule.matches(event):
            return RuleHit(rule)
    return None
