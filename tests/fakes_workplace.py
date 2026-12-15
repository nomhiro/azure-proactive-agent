"""模擬の職場の記録を読む道具（workplace_read.py）の偽物。FakeWorkplace に読み口を足す。"""

from datetime import datetime
from typing import Any

from fakes import FakeWorkplace
from proactive_agent.workplace import WorkplaceRecord


class ReadableWorkplace(FakeWorkplace):
    """Cosmos DB の workplace と同じく、職場（パーティション）の中だけを読む。新しい順。"""

    def __init__(self) -> None:
        super().__init__()
        self.reads: list[tuple[str, str]] = []  # 読んだ回数の記録（読まれなかったことの証拠）

    def get(self, workplace: str, record_id: str) -> WorkplaceRecord | None:
        self.reads.append((workplace, record_id))
        return self.docs.get((workplace, record_id))

    def list_kind(self, workplace: str, kind: str, limit: int) -> list[WorkplaceRecord]:
        self.reads.append((workplace, kind))
        found = [r for (w, _), r in self.docs.items() if w == workplace and r.kind == kind]
        return sorted(found, key=lambda r: r.event_time, reverse=True)[:limit]

    def put(
        self, workplace: str, kind: str, record: dict[str, Any], at: datetime
    ) -> WorkplaceRecord:
        rec = WorkplaceRecord(
            id=record["id"],
            workplace=workplace,
            kind=kind,
            record=record,
            event_key=f"{workplace}/{record['id']}@{at.isoformat()}",
            event_time=at,
        )
        self.upsert(rec)
        return rec
