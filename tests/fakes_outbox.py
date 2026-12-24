"""M4 の偽物。チャットと outbox（Cosmos DB）、outbox キュー、Service Bus の受信側。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

from proactive_agent.approvals import Suspension
from proactive_agent.chat import (
    ApprovalCard,
    Author,
    ChatMessage,
    ChatThread,
    is_valid_thread_key,
    thread_id_for,
    title_of,
)
from proactive_agent.outbox import OutboxMessage, RunReceipt


class FakeChat:
    """Cosmos DB の chat と同じく、スレッドもメッセージも「なければ作る」。"""

    def __init__(self) -> None:
        self.threads: dict[tuple[str, str], ChatThread] = {}
        self.messages: dict[tuple[str, str], ChatMessage] = {}

    def add_message(
        self,
        project_id: str,
        thread_key: str,
        *,
        message_id: str,
        author: Author,
        text: str,
        at: datetime,
        run_id: str | None = None,
        approval: ApprovalCard | None = None,
    ) -> bool:
        assert is_valid_thread_key(thread_key)
        thread_id = thread_id_for(project_id, thread_key)
        thread = self.threads.get((project_id, thread_id))
        if thread is None:
            thread = ChatThread(
                id=thread_id,
                project_id=project_id,
                key=thread_key,
                title=title_of(text),
                created_by=author,
                created_at=at,
                last_message_at=at,
            )
        self.threads[(project_id, thread_id)] = thread.model_copy(update={"last_message_at": at})
        if (project_id, message_id) in self.messages:
            return False
        self.messages[(project_id, message_id)] = ChatMessage(
            id=message_id,
            project_id=project_id,
            thread_id=thread_id,
            author=author,
            text=text,
            created_at=at,
            run_id=run_id,
            approval=approval,
        )
        return True

    def get_message(self, project_id: str, message_id: str) -> ChatMessage | None:
        return self.messages.get((project_id, message_id))

    def get_thread(self, project_id: str, thread_id: str) -> ChatThread | None:
        return self.threads.get((project_id, thread_id))

    def recent_threads(self, project_id: str | None, limit: int) -> list[ChatThread]:
        found = [t for t in self.threads.values() if project_id in (None, t.project_id)]
        return sorted(found, key=lambda t: t.last_message_at, reverse=True)[:limit]

    def recent_messages(self, project_id: str, thread_id: str, limit: int) -> list[ChatMessage]:
        found = [
            m
            for m in self.messages.values()
            if m.project_id == project_id and m.thread_id == thread_id
        ]
        return sorted(found, key=lambda m: m.created_at)[-limit:]

    def agent_messages_since(
        self, project_id: str, since: datetime, limit: int
    ) -> list[ChatMessage]:
        found = [
            m
            for m in self.messages.values()
            if m.project_id == project_id and m.author.kind == "agent" and m.created_at >= since
        ]
        return sorted(found, key=lambda m: m.created_at)[-limit:]

    def member_messages_since(
        self, project_id: str, member_id: str, since: datetime, limit: int
    ) -> list[ChatMessage]:
        found = [
            m
            for m in self.messages.values()
            if m.project_id == project_id
            and (m.author.kind, m.author.id) == ("member", member_id)
            and m.created_at >= since
        ]
        return sorted(found, key=lambda m: m.created_at)[-limit:]

    def in_thread(self, project_id: str, thread_key: str) -> list[ChatMessage]:
        return self.recent_messages(project_id, thread_id_for(project_id, thread_key), 1000)


class FakeOutbox:
    """Cosmos DB の outbox。commit_run は全部か無かで、受領証は event_id で引ける。"""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], OutboxMessage] = {}
        self.receipts: dict[str, RunReceipt] = {}
        self.suspensions: dict[tuple[str, str], Suspension] = {}
        self._etags: dict[tuple[str, str], int] = {}
        self.fail_commit = False
        self.fail_lookup = False

    def commit_run(
        self,
        messages: Sequence[OutboxMessage],
        receipt: RunReceipt,
        suspensions: Sequence[Suspension] = (),
    ) -> None:
        """全部か無か。Suspension は etag がなければ create、あれば etag が合うときだけ replace。"""
        if self.fail_commit:
            raise RuntimeError("Cosmos DB に書けない")
        for m in messages:
            assert (m.project_id, m.id) not in self.rows, "batch は同じ id を作れない"
        assert receipt.id not in self.receipts
        for s in suspensions:
            key = (s.project_id, s.id)
            if s.etag is None:
                assert key not in self.suspensions, "batch は同じ id を作れない"
            else:
                stored = self.suspensions.get(key)
                assert stored is not None and stored.etag == s.etag, "etag が合わない"
        for m in messages:
            self.rows[(m.project_id, m.id)] = m
        for s in suspensions:
            key = (s.project_id, s.id)
            self._etags[key] = self._etags.get(key, 0) + 1
            self.suspensions[key] = s.model_copy(update={"etag": f'"{self._etags[key]}"'})
        self.receipts[receipt.id] = receipt

    def get_suspension(self, project_id: str, suspension_id: str) -> Suspension | None:
        return self.suspensions.get((project_id, suspension_id))

    def receipts_for(self, project_id: str, event_ids: Sequence[str]) -> list[RunReceipt]:
        if self.fail_lookup:
            raise RuntimeError("Cosmos DB を引けない")
        return [
            r
            for r in self.receipts.values()
            if r.project_id == project_id and set(r.event_ids) & set(event_ids)
        ]

    def get(self, project_id: str, message_id: str) -> OutboxMessage | None:
        return self.rows.get((project_id, message_id))

    def _update(self, message: OutboxMessage, **changes) -> OutboxMessage:
        updated = self.rows[(message.project_id, message.id)].model_copy(update=changes)
        self.rows[(message.project_id, message.id)] = updated
        return updated

    def begin_attempt(self, message: OutboxMessage) -> OutboxMessage:
        stored = self.rows[(message.project_id, message.id)]
        return self._update(message, attempts=stored.attempts + 1)

    def record_error(self, message: OutboxMessage, error: str) -> None:
        self._update(message, last_error=error)

    def mark_sent(self, message: OutboxMessage, at: datetime) -> None:
        self._update(message, status="sent", sent_at=at, last_error=None)

    def mark_failed(self, message: OutboxMessage, error: str) -> None:
        self._update(message, status="failed", last_error=error)

    def only_row(self) -> OutboxMessage:
        (row,) = self.rows.values()
        return row


class FakeDispatchQueue:
    def __init__(self) -> None:
        self.enqueued: list[tuple[str, str]] = []
        self.fail = False

    def enqueue(self, project_id: str, message_ids: Sequence[str]) -> None:
        if self.fail:
            raise RuntimeError("outbox キューに送れない")
        self.enqueued.extend((project_id, i) for i in message_ids)

    def ids(self) -> list[str]:
        return [i for _, i in self.enqueued]


@dataclass
class FakeMessage:
    """Service Bus のメッセージ。worker と dispatcher のテストで使う。"""

    message_id: str
    body: list[bytes]
    delivery_count: int = 0
    enqueued_time_utc: datetime | None = None


@dataclass
class FakeReceiver:
    """決済の結果（complete / abandon / dead-letter）だけを記録する。"""

    settled: dict[str, str] = field(default_factory=dict)

    def complete_message(self, m: FakeMessage) -> None:
        self.settled[m.message_id] = "complete"

    def abandon_message(self, m: FakeMessage) -> None:
        self.settled[m.message_id] = "abandon"

    def dead_letter_message(self, m: FakeMessage, reason: str, error_description: str = "") -> None:
        self.settled[m.message_id] = f"dead-letter:{reason}"
