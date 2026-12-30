"""config/schedules.yaml。プロジェクトごとの周期の仕事（朝の brief など）を Git で持つ。

プロジェクトのタイムゾーンは、brief の cron の解釈と、エージェントに渡す現在時刻の両方に使う。
Timer ストアへの反映は `scripts/timers_sync.py`（冪等）が行う。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, ConfigDict, field_validator

from proactive_agent.asking import AskRule
from proactive_agent.memory import MemoryScope
from proactive_agent.timers import validate_cron

SCHEDULES_FILE = "schedules.yaml"
# チャットの書き込みでエージェントを起こす範囲（設計書 21.16 の 3）。all は全部（M4 からの動き）、
# mention はエージェントあて（@agent、またはエージェントが始めたスレッドへの返事）だけ。
ChatWake = Literal["all", "mention"]
_SCHEDULE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")


class ScheduleConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schedule_id: str
    cron: str
    include_pending: bool = False
    note: str

    @field_validator("schedule_id")
    @classmethod
    def _id_is_simple(cls, value: str) -> str:
        if not _SCHEDULE_ID.fullmatch(value):
            raise ValueError("schedule_id は小文字の英数字とハイフン")
        return value


class ProjectSchedules(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str
    timezone: str
    chat_wake: ChatWake = "all"
    # 模擬の職場のプロジェクト。模擬の job の ID が /sim/... で書き込める所はここだけ（21.16 の 2）
    sim: bool = False
    # 質問の数と時刻に決まりがあるメンバー。質問は ask_member だけで書かせる（21.19 の 12-30）
    asking: list[AskRule] = []
    schedules: list[ScheduleConfig] = []


class _SchedulesFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    projects: dict[str, ProjectSchedules] = {}


@dataclass(frozen=True)
class ScheduleSpec:
    """Timer ストアに置きたい周期の仕事1件。"""

    tenant_id: str
    project_id: str
    schedule_id: str
    cron: str
    timezone: str
    include_pending: bool
    note: str

    @property
    def timer_id(self) -> str:
        return f"sched-{self.schedule_id}"


@dataclass(frozen=True)
class Schedules:
    specs: list[ScheduleSpec]
    timezones: dict[str, str]  # project_id -> IANA 名
    tenants: dict[str, str] = field(
        default_factory=dict
    )  # project_id -> tenant_id（周期のないものも）
    chat_wake: dict[str, ChatWake] = field(default_factory=dict)  # 書いていないものは all
    sim_projects: frozenset[str] = frozenset()
    asking: dict[str, tuple[AskRule, ...]] = field(default_factory=dict)  # 決まりのあるものだけ

    def timezone_of(self, project_id: str) -> ZoneInfo:
        """プロジェクトのタイムゾーン。登録がなければ UTC。"""
        return ZoneInfo(self.timezones.get(project_id, "UTC"))


def load_schedules(directory: Path) -> Schedules:
    path = directory / SCHEDULES_FILE
    with path.open(encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    body = _SchedulesFile.model_validate(raw)
    specs: list[ScheduleSpec] = []
    for project_id, project in body.projects.items():
        MemoryScope(project.tenant_id, project_id)  # memory の名前に使える ID かを確かめる
        ZoneInfo(
            project.timezone
        )  # スケジュールのないプロジェクトでも、名前の誤りは読み込みで落とす
        for s in project.schedules:
            validate_cron(s.cron, project.timezone)
            specs.append(
                ScheduleSpec(
                    project.tenant_id,
                    project_id,
                    s.schedule_id,
                    s.cron,
                    project.timezone,
                    s.include_pending,
                    s.note,
                )
            )
    ids = [(s.project_id, s.schedule_id) for s in specs]
    if len(ids) != len(set(ids)):
        raise ValueError("同じプロジェクトに同じ schedule_id がある")
    return Schedules(
        specs,
        {pid: p.timezone for pid, p in body.projects.items()},
        {pid: p.tenant_id for pid, p in body.projects.items()},
        {pid: p.chat_wake for pid, p in body.projects.items()},
        frozenset(pid for pid, p in body.projects.items() if p.sim),
        {pid: tuple(p.asking) for pid, p in body.projects.items() if p.asking},
    )
