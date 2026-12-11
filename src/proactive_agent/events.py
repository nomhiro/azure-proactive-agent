"""inbox に入るイベントの型（設計書 6章）。Service Bus のメッセージ本文はこの JSON。"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator

EventKind = Literal["source", "timer", "member_message", "approval_result"]
Urgency = Literal["high", "normal", "low"]


class InboxEvent(BaseModel):
    """inbox の1件。SessionId には project_id を入れる。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    event_id: str  # 冪等キー。同じ ID は二度処理しない
    tenant_id: str
    project_id: str
    kind: EventKind
    actor_id: str | None = None
    source: str
    session_id: str | None = None
    event_key: str | None = None
    urgency: Urgency = "normal"
    received_at: datetime
    # 設計書 6章にない項目。M1 には GatewayEvent の保管先（M2）がないので、
    # エージェントに渡す本文（メンバーの依頼や、イベントの要約）をここに持つ。
    text: str | None = None
    # kind=timer のときだけ。どのタイマーの、どの回（arm_token）で、いつ起きる予定だったか。
    timer_id: str | None = None
    arm_token: str | None = None
    due_at: datetime | None = None

    @model_validator(mode="after")
    def _timer_fields_match_kind(self) -> InboxEvent:
        has_timer = (self.timer_id, self.arm_token, self.due_at)
        if self.kind == "timer" and not all(has_timer):
            raise ValueError("kind=timer には timer_id、arm_token、due_at が要る")
        if self.kind != "timer" and any(v is not None for v in has_timer):
            raise ValueError("timer_id、arm_token、due_at は kind=timer のときだけ使う")
        return self


def run_id_for(events: Iterable[InboxEvent]) -> str:
    """イベント ID の集合から決める run ID。同じ束なら必ず同じ値になる（設計書 7章）。"""
    ids = sorted({e.event_id for e in events})
    return hashlib.sha256("\n".join(ids).encode()).hexdigest()[:16]
