"""承認カードの表示用の形（設計書 18章）。チャットの画面（HTML と JSON）がこれを描く。

中身は Suspension に保存された引数から作る（実行されるのと同じもの）。メッセージに付いた
`ApprovalCard` は、Suspension を読めないときの控えにだけ使い、その場合はボタンを出さない。
状態は呼び出しのたびに Suspension から読むので、5 秒ごとの更新で変わる。
他の人の ID（decided_by、denials の actor_id）は出さない。出すのは「自分の押下の拒否」だけ。
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from proactive_agent.approvals import (
    CallState,
    DenialReason,
    Suspension,
    card_for,
    tool_title,
)
from proactive_agent.chat import ApprovalCard

# unknown は、Suspension を読めない（なくなった、読み出しの失敗）。押せない。
CardState = CallState | Literal["unknown"]


class ApprovalView(BaseModel):
    suspension_id: str
    call_id: str
    tool: str
    title: str
    approver_role: str
    repo: str
    number: int
    body: str | None = None
    assignees: list[str] | None = None
    state: CardState
    expires_at: datetime | None = None
    denied: int = 0  # ロールのない人の押下の回数（記録だけで、call は pending のまま）
    my_denial: DenialReason | None = None  # 自分の押下が拒否された最後の理由

    @property
    def signature(self) -> str:
        """画面のボタンと状態の部分を、作り直すかどうかを決める値（chat.js も同じ式で作る）。"""
        return f"{self.state}|{self.denied}|{self.my_denial or ''}"


def approval_view(
    card: ApprovalCard, suspension: Suspension | None, member_id: str, now: datetime
) -> ApprovalView:
    call = suspension.call(card.call_id) if suspension else None
    if suspension is None or call is None:
        return ApprovalView(
            **card.model_dump(),
            title=tool_title(card.tool),
            state="unknown",
        )
    stored = card_for(suspension, call)
    mine = [d for d in call.denials if d.actor_id == member_id]
    return ApprovalView(
        **stored.model_dump(),
        title=tool_title(call.tool),
        state=suspension.state_of(call, now),
        expires_at=suspension.expires_at,
        denied=len(call.denials),
        my_denial=mine[-1].reason if mine else None,
    )
