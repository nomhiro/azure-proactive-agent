"""worker 側ツールの表。分岐ではなく、名前で引く表にする。

ハンドラーには ToolContext（memory、タイマー、チャットの読み口、投稿の入れ物）を渡す。
ツールが触れるものを、渡したものだけにする。
権限ポリシー（allow / require_approval）は M5 で、この表に列を足す。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from proactive_agent.chat import ChatReader, is_valid_thread_key
from proactive_agent.memory import Memory, MemoryAccessError, MemoryScope
from proactive_agent.timer_service import TimerError, TimerService
from proactive_agent.tool_schemas import TOOL_SCHEMAS
from proactive_agent.turns import ToolCall

MAX_POSTS_PER_RUN = 10
MAX_POST_CHARS = 4000
DEFAULT_THREAD_LIST = 10
MAX_THREAD_LIST = 30


class ToolArgumentError(Exception):
    """モデルが渡した引数が定義に合わない。モデルに理由を返して直させる。"""


@dataclass(frozen=True)
class Post:
    thread_key: str
    text: str


@dataclass
class PostBuffer:
    """run の間に溜める投稿。run が成功したときだけ、worker が outbox に書く。"""

    posts: list[Post] = field(default_factory=list)

    def add(self, thread_key: str, text: str) -> None:
        if not is_valid_thread_key(thread_key):
            raise ToolArgumentError(
                "thread_key は小文字の英数字とハイフンの 1 から 64 文字で、英数字で始める"
                "（例: ci-checkout-web-main）"
            )
        text = text.strip()
        if not text or len(text) > MAX_POST_CHARS:
            raise ToolArgumentError(f"text は 1 から {MAX_POST_CHARS} 文字")
        if len(self.posts) >= MAX_POSTS_PER_RUN:
            raise ToolArgumentError(f"1 回の run で投稿できるのは {MAX_POSTS_PER_RUN} 件まで")
        self.posts.append(Post(thread_key, text))


@dataclass(frozen=True)
class ToolContext:
    """1回の run の間、ツールが使えるもの。範囲（テナントとプロジェクト）は memory が持つ。"""

    memory: Memory
    timers: TimerService
    chat: ChatReader
    posts: PostBuffer

    @property
    def scope(self) -> MemoryScope:
        return self.memory.scope


Handler = Callable[[ToolContext, dict[str, Any]], str]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    schema: dict[str, Any]
    handler: Handler


def _string_arg(args: dict[str, Any], key: str, *, default: str | None = None) -> str:
    value = args.get(key, default)
    if not isinstance(value, str):
        raise ToolArgumentError(f"{key} は文字列で指定する")
    return value


def _memory_read(ctx: ToolContext, args: dict[str, Any]) -> str:
    path = _string_arg(args, "path")
    content = ctx.memory.read(path)
    if content is None:
        raise ToolArgumentError(f"{path} はない")
    return content


def _memory_list(ctx: ToolContext, args: dict[str, Any]) -> str:
    return json.dumps(ctx.memory.list(_string_arg(args, "prefix", default="")))


def _memory_write(ctx: ToolContext, args: dict[str, Any]) -> str:
    path = _string_arg(args, "path")
    ctx.memory.write(path, _string_arg(args, "content"))
    return f"{path} を書いた"


def _followup_set(ctx: ToolContext, args: dict[str, Any]) -> str:
    try:
        due_at = datetime.fromisoformat(_string_arg(args, "due_at"))
    except ValueError as e:
        raise ToolArgumentError("due_at が ISO 8601 の日時として読めない") from e
    timer = ctx.timers.set_followup(
        ctx.scope.tenant_id, ctx.scope.project_id, due_at, _string_arg(args, "note")
    )
    return json.dumps({"timer_id": timer.id, "due_at": _iso(timer.armed_due_at)})


def _followup_cancel(ctx: ToolContext, args: dict[str, Any]) -> str:
    timer_id = _string_arg(args, "timer_id")
    ctx.timers.cancel_followup(ctx.scope.project_id, timer_id)
    return f"{timer_id} を取り消した"


def _followup_list(ctx: ToolContext, args: dict[str, Any]) -> str:
    return json.dumps(
        [
            {"timer_id": t.id, "due_at": _iso(t.armed_due_at), "note": t.note}
            for t in ctx.timers.list_followups(ctx.scope.project_id)
        ],
        ensure_ascii=False,
    )


def _post_message(ctx: ToolContext, args: dict[str, Any]) -> str:
    ctx.posts.add(_string_arg(args, "thread_key"), _string_arg(args, "text"))
    return f"キューに入れた（この run で {len(ctx.posts.posts)} 件目。run が成功したあとに届く）"


def _list_threads(ctx: ToolContext, args: dict[str, Any]) -> str:
    limit = args.get("limit", DEFAULT_THREAD_LIST)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_THREAD_LIST:
        raise ToolArgumentError(f"limit は 1 から {MAX_THREAD_LIST} の整数で指定する")
    threads = ctx.chat.recent_threads(ctx.scope.project_id, limit)
    return json.dumps(
        [
            {"key": t.key, "title": t.title, "last_message_at": _iso(t.last_message_at)}
            for t in threads
        ],
        ensure_ascii=False,
    )


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat(timespec="seconds") if value else None


_HANDLERS: dict[str, Handler] = {
    "memory_read": _memory_read,
    "memory_list": _memory_list,
    "memory_write": _memory_write,
    "followup_set": _followup_set,
    "followup_cancel": _followup_cancel,
    "followup_list": _followup_list,
    "post_message": _post_message,
    "list_threads": _list_threads,
}

TOOLS: dict[str, ToolSpec] = {
    name: ToolSpec(name, TOOL_SCHEMAS[name], handler) for name, handler in _HANDLERS.items()
}


def execute(call: ToolCall, ctx: ToolContext) -> str:
    """ツールを実行して、function_call_output に入れる文字列を返す。

    モデルの入力が悪いときの失敗は、理由を文字列にして返し、モデルに直させる。
    Blob や Cosmos DB に届かないなどの失敗は例外のまま上げる（run をやり直す）。
    """
    spec = TOOLS.get(call.name)
    if spec is None:
        return f"Error: 未知のツール {call.name}"
    try:
        args = json.loads(call.arguments)
        if not isinstance(args, dict):
            raise ToolArgumentError("引数は JSON のオブジェクトで指定する")
        return spec.handler(ctx, args)
    except json.JSONDecodeError:
        return "Error: 引数が JSON として読めない"
    except (ToolArgumentError, MemoryAccessError, TimerError) as e:
        return f"Error: {e}"
