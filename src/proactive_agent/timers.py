"""Timers の型と、副作用のない判定（設計書 4.4、16章）。

Timer ストア（Cosmos DB の timers）が正本で、Service Bus の scheduled message は
「起こす時計」でしかない。
arm（次に起きる回を scheduled message として inbox に入れること）のたびに乱数の arm_token を振り、
起きたメッセージを worker がストアと照らして、正しい回だけを run に入れる。
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from zoneinfo import ZoneInfo

from cronsim import CronSim, CronSimError
from pydantic import BaseModel, ConfigDict, Field, model_validator

from proactive_agent.events import InboxEvent

TimerKind = Literal["followup", "schedule"]
TimerStatus = Literal["active", "cancelled", "done"]


class Timer(BaseModel):
    """Cosmos DB の timers（/project_id）の1件。etag は読んだときの _etag（書き戻しの条件）。"""

    model_config = ConfigDict(frozen=True, extra="ignore", populate_by_name=True)

    id: str  # timer_id
    tenant_id: str
    project_id: str
    kind: TimerKind
    status: TimerStatus = "active"
    note: str  # 起きたときにエージェントへ渡す説明（brief の指示もここ）
    # schedule だけ
    cron: str | None = None  # 5項目の cron
    timezone: str | None = None  # IANA 名
    include_pending: bool = False  # brief: 未読の保留イベントを run に渡し、終わったら既読にする
    # 回の管理。トークンは arm ごとの乱数
    armed_token: str | None = None  # いま arm している回
    armed_due_at: datetime | None = None
    armed_sequence_number: int | None = None  # scheduled message の取り消しに使う
    fired_token: str | None = None  # 最後に受けた回（再配信を見分ける）
    fired_due_at: datetime | None = None
    fired_at: datetime | None = None  # worker が受けた時刻
    completed_token: str | None = None  # run が終わった回（遅れて届いた写しを捨てる）
    created_by: Literal["config", "agent"]
    created_at: datetime
    etag: str | None = Field(default=None, validation_alias="_etag", exclude=True)

    @model_validator(mode="after")
    def _schedule_has_cron(self) -> Timer:
        if self.kind == "schedule":
            if not self.cron or not self.timezone:
                raise ValueError("schedule には cron と timezone が要る")
            validate_cron(self.cron, self.timezone)
        return self


class TimerConflict(Exception):
    """ストアへの書き込みが、読んだあとの更新とぶつかった（etag が合わない、すでにある）。"""


def new_arm_token() -> str:
    return secrets.token_hex(8)


def timer_event_id(timer_id: str, arm_token: str) -> str:
    """scheduled message の MessageId と event_id。回ごとに別で、重複検出には頼らない。"""
    return f"{timer_id}:{arm_token}"


def validate_cron(cron: str, timezone: str) -> None:
    """cron と IANA 名を確かめる。書き間違いはここで例外にする。"""
    try:
        ZoneInfo(timezone)
        next_occurrence(cron, timezone, datetime.now(UTC))
    except (CronSimError, ValueError, KeyError, OSError) as e:
        raise ValueError(f"cron {cron!r}（{timezone}）が読めない: {e}") from e


def next_occurrence(cron: str, timezone: str, after: datetime) -> datetime:
    """after より後の最初の回を UTC で返す。夏時間で飛んだ時刻は、直後に1回だけ起きる。"""
    if after.tzinfo is None:
        raise ValueError("after はタイムゾーンつきで渡す")
    zone = ZoneInfo(timezone)
    return next(CronSim(cron, after.astimezone(zone))).astimezone(UTC)


# ---- 起きた回の判定 ----


@dataclass(frozen=True)
class Fire:
    """新しい回。fired_* を記録して run に入れる。"""


@dataclass(frozen=True)
class Redelivery:
    """同じ回の再配信。ストアは変えずに run に入れる（前の run は complete 前に落ちた）。"""


@dataclass(frozen=True)
class Discard:
    """run に入れない。メッセージは complete する。"""

    reason: str


def reconcile(timer: Timer | None, event: InboxEvent) -> Fire | Redelivery | Discard:
    """起きた回をストアの状態と照らす。副作用はない。"""
    if timer is None:
        return Discard("timer がストアにない")
    if timer.status != "active":
        return Discard(f"timer は {timer.status}")
    token = event.arm_token
    if token == timer.completed_token:
        return Discard("終わった回の写し")
    if token == timer.fired_token:
        return Redelivery()
    if token == timer.armed_token:
        return Fire()
    return Discard("古い回（armed_token と合わない）")
