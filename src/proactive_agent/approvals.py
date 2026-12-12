"""承認の流れの型と方針（設計書 4.7、18章）。

承認が要る操作（require_approval のツール）をエージェントが呼ぶと、worker は実行せずに Suspension を
作って run を終える。Suspension は Cosmos DB の `outbox`（/project_id）に type="suspension" で置き、
承認カードのメッセージ、run の投稿、受領証と同じ transactional batch で書く。
どのロールが承認できるかは config/approvals.yaml（公開）、ロールを持つ人は `members`（Cosmos DB）。
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from proactive_agent.chat import ApprovalCard

Role = str
Decision = Literal["approve", "reject"]
CallStatus = Literal["pending", "approved", "rejected"]
SuspensionStatus = Literal["waiting", "resumed", "expired"]
# 画面に出す call の状態。pending のまま期限を過ぎたものは expired として見せる
CallState = Literal["pending", "approved", "rejected", "expired"]
DenialReason = Literal["not_member", "missing_role"]

DEFAULT_EXPIRY_HOURS = 72
DEFAULT_RULES_ACTIVATE_ROLE = "leader"


def suspension_id_for(run_id: str) -> str:
    """run ごとに高々1つ（承認待ちのあるターンで run を終える）。同じ run なら同じ ID。"""
    return f"susp-{run_id}"


def mask_actor(actor_id: str) -> str:
    """ログと画面に出す actor_id。oid の全体は出さず、先頭の数文字だけにする。"""
    return f"{actor_id[:4]}…"


# ---- ポリシー（config/approvals.yaml） ----


class _ApprovalsFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    roles: list[Role]
    defaults: dict[str, Role]
    projects: dict[str, dict[str, Role]] = {}
    # ルールの有効化と切り戻しができるロール（M6）。承認が要るツールではない
    rules_activate: Role = DEFAULT_RULES_ACTIVATE_ROLE
    expiry_hours: int = Field(default=DEFAULT_EXPIRY_HOURS, ge=1, le=24 * 7)


@dataclass(frozen=True)
class ApprovalPolicy:
    """承認が要るツールごとの承認者のロール。プロジェクトごとの上書きを持てる。"""

    roles: frozenset[Role]
    defaults: Mapping[str, Role]
    projects: Mapping[str, Mapping[str, Role]]
    expiry: timedelta
    rules_activate: Role = DEFAULT_RULES_ACTIVATE_ROLE

    def role_for(self, project_id: str, tool: str) -> Role:
        return self.projects.get(project_id, {}).get(tool) or self.defaults[tool]


def parse_approvals(raw: dict[str, Any], gated_tools: Iterable[str]) -> ApprovalPolicy:
    """YAML を確かめる。ロールのない承認ツール、未定義のロール、知らないツールは例外にする。"""
    body = _ApprovalsFile.model_validate(raw)
    gated = set(gated_tools)
    roles = set(body.roles)
    if len(roles) != len(body.roles):
        raise ValueError("roles が重複している")
    missing = gated - body.defaults.keys()
    if missing:
        raise ValueError(f"approvals.yaml の defaults に承認者がないツール: {sorted(missing)}")
    placed = list(body.defaults.items()) + [
        (tool, role) for overrides in body.projects.values() for tool, role in overrides.items()
    ]
    for tool, role in placed:
        if tool not in gated:
            raise ValueError(f"{tool} は承認が要るツールではない")
        if role not in roles:
            raise ValueError(f"{tool} の承認者 {role!r} が roles にない")
    if body.rules_activate not in roles:
        raise ValueError(f"rules_activate の {body.rules_activate!r} が roles にない")
    return ApprovalPolicy(
        frozenset(roles),
        dict(body.defaults),
        {project: dict(tools) for project, tools in body.projects.items()},
        timedelta(hours=body.expiry_hours),
        body.rules_activate,
    )


def load_approvals(directory: Path, gated_tools: Iterable[str]) -> ApprovalPolicy:
    with (directory / "approvals.yaml").open(encoding="utf-8") as f:
        loaded = yaml.safe_load(f)
    if not isinstance(loaded, dict):
        raise ValueError("approvals.yaml はマッピングではない")
    return parse_approvals(loaded, gated_tools)


# ---- メンバー ----


class Member(BaseModel):
    """プロジェクトのメンバーとそのロール。管理者が scripts/members.py で登録する。"""

    model_config = ConfigDict(extra="ignore")

    id: str  # Entra のオブジェクト ID（oid）。パーティション内で一意
    project_id: str
    name: str
    roles: list[Role]
    updated_at: datetime


class MemberReader(Protocol):
    def get(self, project_id: str, member_id: str) -> Member | None: ...


# ---- Suspension ----


class Denial(BaseModel):
    """ロールのない人の押下。記録だけで、call の状態は変えない。"""

    event_id: str
    actor_id: str
    decision: Decision
    reason: DenialReason
    at: datetime


class GatedCall(BaseModel):
    call_id: str
    tool: str
    # worker が検証して正規化した引数（JSON）。実行するのはこれそのもので、モデルの要約ではない。
    arguments: str
    approver_role: Role
    thread_key: str  # カードを出したスレッド。拒否の知らせもここに出す
    status: CallStatus = "pending"
    decided_by: str | None = None
    decided_at: datetime | None = None
    # 実行の結果、または却下の理由。再開でモデルに function_call_output として渡す
    output: str | None = None
    denials: list[Denial] = []

    def parsed_arguments(self) -> dict[str, Any]:
        return json.loads(self.arguments)


class Suspension(BaseModel):
    """承認待ちで止まった run。再開は response_id から枝分かれする（previous_response_id）。"""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: str  # "susp-" + run_id
    type: Literal["suspension"] = "suspension"
    project_id: str
    tenant_id: str
    run_id: str
    response_id: str  # 承認待ちの function_call を含む応答。ここから枝分かれして続ける
    ready_outputs: list[dict[str, str]]  # 同じターンで実行済みのツールの function_call_output
    calls: list[GatedCall]
    status: SuspensionStatus = "waiting"
    created_at: datetime
    expires_at: datetime
    # 読んだときの _etag（書き戻しの条件）。新しい Suspension は None で、書くときは create になる
    etag: str | None = Field(default=None, validation_alias="_etag", exclude=True)

    @model_validator(mode="after")
    def _has_calls(self) -> Suspension:
        if not self.calls:
            raise ValueError("承認待ちの call がない Suspension は作れない")
        return self

    def call(self, call_id: str) -> GatedCall | None:
        return next((c for c in self.calls if c.call_id == call_id), None)

    def all_decided(self) -> bool:
        return all(c.status != "pending" for c in self.calls)

    def with_call(self, updated: GatedCall) -> Suspension:
        calls = [updated if c.call_id == updated.call_id else c for c in self.calls]
        return self.model_copy(update={"calls": calls})

    def state_of(self, call: GatedCall, now: datetime) -> CallState:
        """call の状態。決まっていればその結果。pending のまま期限が過ぎていれば expired。

        worker の関所は、期限切れを「承認のイベントを受けたとき」に初めて Suspension に書く。
        画面はそれを待たず、時計で期限切れと見せる（関所の判断と同じ条件）。
        """
        if call.status != "pending":
            return call.status
        if self.status == "expired" or now >= self.expires_at:
            return "expired"
        return "pending"


class SuspensionReader(Protocol):
    def get_suspension(self, project_id: str, suspension_id: str) -> Suspension | None: ...


# ---- 実行器 ----


class GitHubWriter(Protocol):
    """GitHub への書き込み。call_id が同じなら、二度呼んでも書き込みは1回で、同じ出力を返す。"""

    def execute(self, call_id: str, tool: str, arguments: dict[str, Any]) -> str: ...


# ---- カード ----

_TOOL_TITLES = {
    "github_comment": "GitHub の Issue か PR にコメントを書く",
    "github_set_assignees": "GitHub の Issue か PR の担当者を設定する",
}


def tool_title(tool: str) -> str:
    return _TOOL_TITLES.get(tool, tool)


def card_for(suspension: Suspension, call: GatedCall) -> ApprovalCard:
    """カードは、worker が検証して保存した引数から描く。モデルが書いた要約は使わない。"""
    args = call.parsed_arguments()
    return ApprovalCard(
        suspension_id=suspension.id,
        call_id=call.call_id,
        tool=call.tool,
        approver_role=call.approver_role,
        repo=args["repo"],
        number=args["number"],
        body=args.get("body"),
        assignees=args.get("assignees"),
    )


def card_text(card: ApprovalCard, expires_at: datetime) -> str:
    """カードの本文。ボタンの出ない画面でも、何を承認するのかが全文で読める。"""
    lines = [
        f"承認が必要です: {tool_title(card.tool)}",
        f"対象: {card.repo}#{card.number}",
        f"承認できるロール: {card.approver_role}",
        f"期限: {expires_at:%Y-%m-%d %H:%M} UTC",
    ]
    if card.body is not None:
        lines += ["", "本文:", card.body]
    if card.assignees is not None:
        lines += ["", "担当者: " + ", ".join(card.assignees)]
    return "\n".join(lines)
