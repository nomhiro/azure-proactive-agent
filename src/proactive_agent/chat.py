"""チャットの中身（設計書 17章）。専用のチャットアプリ（M4 の単位 b）と、dispatcher のチャット
アダプターが、同じこのモジュールを通して Cosmos DB の `chat`（/project_id）を読み書きする。

- スレッドは `key` を持つ。`thread_id` は project_id と key から決まる（対応表は要らない）。
  最初のメッセージがスレッドを作る。
- どの書き込みも id が決まっていて、「なければ作る」だけをする。書く側が落ちて再配信されても、
  メッセージは二重にならない。
- worker の都合（run、outbox）は持ち込まない。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from azure.cosmos import ContainerProxy
from azure.cosmos.exceptions import CosmosResourceExistsError, CosmosResourceNotFoundError
from pydantic import BaseModel, ConfigDict, TypeAdapter

CHAT = "chat"
THREAD_KEY_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
TITLE_MAX_CHARS = 80


def is_valid_thread_key(key: str) -> bool:
    return THREAD_KEY_PATTERN.fullmatch(key) is not None


def thread_id_for(project_id: str, key: str) -> str:
    """スレッドの ID。同じ話題（key）なら、いつ誰が書いても同じ ID になる。"""
    digest = hashlib.sha256(f"{project_id}\n{key}".encode()).hexdigest()
    return f"th-{digest[:16]}"


class Author(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Literal["agent", "member"]
    id: str  # member は Entra の object ID、agent は "agent"
    name: str


AGENT_AUTHOR = Author(kind="agent", id="agent", name="agent")


class ChatThread(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str  # thread_id
    type: Literal["thread"] = "thread"
    project_id: str
    key: str
    title: str  # 最初のメッセージの1行目（切り詰め）
    created_by: Author
    created_at: datetime
    last_message_at: datetime


class ApprovalCard(BaseModel):
    """承認カード。メッセージに付き、チャットの画面がボタンつきのカードにする。

    中身は worker が検証して保存した引数から描く（モデルが書いた要約ではない）。
    承認の状態（待ち、承認済み、却下）はカードに持たず、Suspension を読んで出す。
    """

    model_config = ConfigDict(frozen=True)

    suspension_id: str
    call_id: str
    tool: str
    approver_role: str
    repo: str
    number: int
    body: str | None = None  # github_comment の本文（全文）
    assignees: list[str] | None = None  # github_set_assignees の担当者


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str  # agent は outbox の message_id、member は "cm-<uuid>"
    type: Literal["message"] = "message"
    project_id: str
    thread_id: str
    author: Author
    text: str
    created_at: datetime
    run_id: str | None = None
    approval: ApprovalCard | None = None  # 承認カードのメッセージだけ


class ChatReader(Protocol):
    """worker が読むだけの口。run のプロンプトと、list_threads、read_thread のツールが使う。"""

    def get_thread(self, project_id: str, thread_id: str) -> ChatThread | None: ...

    def recent_threads(self, project_id: str | None, limit: int) -> list[ChatThread]: ...

    def recent_messages(self, project_id: str, thread_id: str, limit: int) -> list[ChatMessage]: ...

    def get_message(self, project_id: str, message_id: str) -> ChatMessage | None: ...

    def agent_messages_since(
        self, project_id: str, since: datetime, limit: int
    ) -> list[ChatMessage]: ...

    def member_messages_since(
        self, project_id: str, member_id: str, since: datetime, limit: int
    ) -> list[ChatMessage]: ...


# 本文の @agent。直前が英数字や @（メールアドレス）、直後が英数字や - （@agent-x）のときは数えない
AGENT_MENTION = re.compile(r"(?<![A-Za-z0-9_@])@agent(?![A-Za-z0-9_-])", re.IGNORECASE)


def message_rows(messages: Sequence[ChatMessage]) -> list[dict[str, str]]:
    """エージェントに見せるスレッドの書き込み。

    id は、勘所メモなどの「出どころ」に書けるように渡す（設計書 21.8）。
    """
    return [
        {
            "id": m.id,
            "author": m.author.name,
            "author_kind": m.author.kind,
            "at": m.created_at.astimezone(UTC).isoformat(timespec="seconds"),
            "text": m.text,
        }
        for m in messages
    ]


def title_of(text: str) -> str:
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return first[:TITLE_MAX_CHARS]


def _dump(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(mode="json")


def _dump_time(at: datetime) -> str:
    """_dump が created_at を書くのと同じ形（pydantic の JSON の datetime）。"""
    return TypeAdapter(datetime).dump_python(at.astimezone(UTC), mode="json")


class CosmosChatStore:
    def __init__(self, container: ContainerProxy) -> None:
        self._container = container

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
        """スレッドとメッセージを「なければ作る」。メッセージを新しく作ったときだけ True。

        どの段で落ちても、同じ引数でもう一度呼べば続きから進む（id が決まっているため）。
        """
        if not is_valid_thread_key(thread_key):
            raise ValueError(f"thread_key {thread_key!r} は ^[a-z0-9][a-z0-9-]{{0,63}}$ に合わない")
        thread_id = thread_id_for(project_id, thread_key)
        thread = ChatThread(
            id=thread_id,
            project_id=project_id,
            key=thread_key,
            title=title_of(text),
            created_by=author,
            created_at=at,
            last_message_at=at,
        )
        thread_doc = _dump(thread)
        try:
            self._container.create_item(thread_doc)
        except CosmosResourceExistsError:
            pass
        message = ChatMessage(
            id=message_id,
            project_id=project_id,
            thread_id=thread_id,
            author=author,
            text=text,
            created_at=at,
            run_id=run_id,
            approval=approval,
        )
        try:
            self._container.create_item(_dump(message))
            created = True
        except CosmosResourceExistsError:
            created = False
        # 同じ値を何度書いてもよい。メッセージを作ってから落ちた場合の、書き忘れを直す。
        self._container.patch_item(
            thread_id,
            partition_key=project_id,
            patch_operations=[
                {"op": "set", "path": "/last_message_at", "value": thread_doc["last_message_at"]}
            ],
        )
        return created

    def get_message(self, project_id: str, message_id: str) -> ChatMessage | None:
        try:
            return ChatMessage.model_validate(
                self._container.read_item(message_id, partition_key=project_id)
            )
        except CosmosResourceNotFoundError:
            return None

    def get_thread(self, project_id: str, thread_id: str) -> ChatThread | None:
        try:
            return ChatThread.model_validate(
                self._container.read_item(thread_id, partition_key=project_id)
            )
        except CosmosResourceNotFoundError:
            return None

    def recent_threads(self, project_id: str | None, limit: int) -> list[ChatThread]:
        """最後の書き込みが新しい順。project_id が None なら全プロジェクト（コンソール用）。"""
        query = "SELECT * FROM c WHERE c.type = 'thread' "
        params: list[dict[str, Any]] = [{"name": "@limit", "value": limit}]
        options: dict[str, Any]
        if project_id is None:
            options = {"enable_cross_partition_query": True}
        else:
            query += "AND c.project_id = @project "
            params.append({"name": "@project", "value": project_id})
            options = {"partition_key": project_id}
        items = self._container.query_items(
            query + "ORDER BY c.last_message_at DESC OFFSET 0 LIMIT @limit",
            parameters=params,
            **options,
        )
        return [ChatThread.model_validate(i) for i in items]

    def recent_messages(self, project_id: str, thread_id: str, limit: int) -> list[ChatMessage]:
        """スレッドの最近のメッセージ。古い順に返す。"""
        items = self._container.query_items(
            "SELECT * FROM c WHERE c.type = 'message' AND c.thread_id = @thread "
            "ORDER BY c.created_at DESC OFFSET 0 LIMIT @limit",
            parameters=[
                {"name": "@thread", "value": thread_id},
                {"name": "@limit", "value": limit},
            ],
            partition_key=project_id,
        )
        return [ChatMessage.model_validate(i) for i in reversed(list(items))]

    def agent_messages_since(
        self, project_id: str, since: datetime, limit: int
    ) -> list[ChatMessage]:
        """エージェントが since 以降に書いたメッセージ。全スレッド、古い順。

        created_at は JSON の ISO 8601（UTC、末尾 Z）で入っているので、文字列で比べられる。
        """
        return self._messages_since(project_id, "c.author.kind = 'agent'", [], since, limit)

    def member_messages_since(
        self, project_id: str, member_id: str, since: datetime, limit: int
    ) -> list[ChatMessage]:
        """そのメンバーが since 以降に書いたメッセージ。全スレッド、古い順。"""
        return self._messages_since(
            project_id,
            "c.author.kind = 'member' AND c.author.id = @member",
            [{"name": "@member", "value": member_id}],
            since,
            limit,
        )

    def _messages_since(
        self,
        project_id: str,
        author_filter: str,
        author_parameters: list[dict[str, Any]],
        since: datetime,
        limit: int,
    ) -> list[ChatMessage]:
        items = self._container.query_items(
            f"SELECT * FROM c WHERE c.type = 'message' AND {author_filter} "
            "AND c.created_at >= @since ORDER BY c.created_at DESC OFFSET 0 LIMIT @limit",
            parameters=[
                *author_parameters,
                {"name": "@since", "value": _dump_time(since)},
                {"name": "@limit", "value": limit},
            ],
            partition_key=project_id,
        )
        return [ChatMessage.model_validate(i) for i in reversed(list(items))]
