"""run（または承認の処理）の結果を outbox に書く。worker が使う（設計書 4.8、18章）。

1回のトランザクションに入れるもの:
- run の投稿（OutboxMessage）
- 新しく承認待ちになったときは、その承認カードのメッセージと Suspension
- 状態が変わった Suspension（承認の記録、拒否の記録、resumed）
- 受領証（このイベントを処理済みにする）
どれかが落ちれば全部が落ちる。カードのない Suspension や、受領証だけがある状態は残らない。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from proactive_agent.approvals import (
    ApprovalPolicy,
    Suspension,
    card_for,
    card_text,
    suspension_id_for,
)
from proactive_agent.outbox import OutboxMessage, RunReceipt, message_id_for, receipt_id_for
from proactive_agent.run import RunResult
from proactive_agent.tools import Post


class OutboxWriter(Protocol):
    def commit_run(
        self,
        messages: Sequence[OutboxMessage],
        receipt: RunReceipt,
        suspensions: Sequence[Suspension] = (),
    ) -> None: ...


@dataclass(frozen=True)
class Commit:
    run_id: str
    tenant_id: str
    project_id: str
    event_ids: Sequence[str]
    posts: Sequence[Post]
    created: Suspension | None = None  # 新しく承認待ちになったもの（カードを出す）
    updated: Sequence[Suspension] = ()  # 読んだものを変えて置き換えるもの


def new_suspension(
    result: RunResult, tenant_id: str, project_id: str, policy: ApprovalPolicy, now: datetime
) -> Suspension | None:
    """承認待ちで中断した run の Suspension。中断していなければ None。"""
    if result.suspended is None:
        return None
    return Suspension(
        id=suspension_id_for(result.run_id),
        project_id=project_id,
        tenant_id=tenant_id,
        run_id=result.run_id,
        response_id=result.suspended.response_id,
        ready_outputs=list(result.suspended.ready_outputs),
        calls=list(result.suspended.calls),
        created_at=now,
        expires_at=now + policy.expiry,
    )


def commit_outcome(outbox: OutboxWriter, commit: Commit, now: datetime) -> list[str]:
    """投稿、承認カード、Suspension、受領証を1回で書く。outbox の行の ID を返す。"""
    messages = [
        OutboxMessage(
            id=message_id_for(commit.run_id, seq),
            tenant_id=commit.tenant_id,
            project_id=commit.project_id,
            run_id=commit.run_id,
            seq=seq,
            channel="chat",
            thread_key=post.thread_key,
            text=post.text,
            created_at=now,
        )
        for seq, post in enumerate(commit.posts, start=1)
    ]
    if commit.created is not None:
        for call in commit.created.calls:
            seq = len(messages) + 1
            card = card_for(commit.created, call)
            messages.append(
                OutboxMessage(
                    id=message_id_for(commit.run_id, seq),
                    tenant_id=commit.tenant_id,
                    project_id=commit.project_id,
                    run_id=commit.run_id,
                    seq=seq,
                    channel="chat",
                    thread_key=call.thread_key,
                    text=card_text(card, commit.created.expires_at),
                    approval=card,
                    created_at=now,
                )
            )
    receipt = RunReceipt(
        id=receipt_id_for(commit.run_id),
        project_id=commit.project_id,
        run_id=commit.run_id,
        event_ids=sorted(set(commit.event_ids)),
        outbox_ids=[m.id for m in messages],
        created_at=now,
    )
    suspensions = [*commit.updated, *([commit.created] if commit.created else [])]
    outbox.commit_run(messages, receipt, suspensions)
    return receipt.outbox_ids
