"""タイムライン。判断ログ（decisions）と run の記録（runs）を event_key で突き合わせる。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from proactive_agent.chat import ChatMessage, ChatThread
from proactive_agent.outbox import OutboxMessage
from proactive_agent.store import RunRecord
from proactive_agent.timers import Timer
from proactive_agent.triage import TriageDecision


class TimelineSource(Protocol):
    def recent_decisions(self, limit: int) -> list[TriageDecision]: ...

    def runs_for(self, event_keys: Sequence[str]) -> list[RunRecord]: ...

    def all_timers(self) -> list[Timer]: ...

    def recent_runs(self, limit: int) -> list[RunRecord]: ...

    def recent_outbox(self, limit: int) -> list[OutboxMessage]: ...

    def recent_threads(self, limit: int) -> list[ChatThread]: ...

    def thread_messages(self, project_id: str, thread_id: str, limit: int) -> list[ChatMessage]: ...


@dataclass
class TimelineRow:
    """1つのイベント（event_key）の、これまでの判断と、それが起こした run。"""

    event_key: str
    event_type: str
    subject: str | None
    last_at: datetime
    decisions: list[TriageDecision] = field(default_factory=list)
    runs: list[RunRecord] = field(default_factory=list)


def build_timeline(source: TimelineSource, limit: int = 30) -> list[TimelineRow]:
    rows: dict[str, TimelineRow] = {}
    for d in source.recent_decisions(limit):
        row = rows.setdefault(
            d.event_key, TimelineRow(d.event_key, d.event_type, d.subject, d.decided_at)
        )
        row.decisions.append(d)
        row.last_at = max(row.last_at, d.decided_at)
    for run in source.runs_for(list(rows)):
        for key in run.event_keys:
            if key in rows:
                rows[key].runs.append(run)
    for row in rows.values():
        row.decisions.sort(key=lambda d: d.decided_at)
    return sorted(rows.values(), key=lambda r: r.last_at, reverse=True)
