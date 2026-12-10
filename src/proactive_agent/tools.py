"""worker 側ツールの表。分岐ではなく、名前で引く表にする。

権限ポリシー（allow / require_approval）は M5 で、この表に列を足す。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from proactive_agent.memory import Memory, MemoryAccessError
from proactive_agent.tool_schemas import TOOL_SCHEMAS
from proactive_agent.turns import ToolCall

Handler = Callable[[Memory, dict[str, Any]], str]


class ToolArgumentError(Exception):
    """モデルが渡した引数が定義に合わない。モデルに理由を返して直させる。"""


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


def _memory_read(memory: Memory, args: dict[str, Any]) -> str:
    path = _string_arg(args, "path")
    content = memory.read(path)
    if content is None:
        raise ToolArgumentError(f"{path} はない")
    return content


def _memory_list(memory: Memory, args: dict[str, Any]) -> str:
    return json.dumps(memory.list(_string_arg(args, "prefix", default="")))


def _memory_write(memory: Memory, args: dict[str, Any]) -> str:
    path = _string_arg(args, "path")
    memory.write(path, _string_arg(args, "content"))
    return f"{path} を書いた"


_HANDLERS: dict[str, Handler] = {
    "memory_read": _memory_read,
    "memory_list": _memory_list,
    "memory_write": _memory_write,
}

TOOLS: dict[str, ToolSpec] = {
    name: ToolSpec(name, TOOL_SCHEMAS[name], handler) for name, handler in _HANDLERS.items()
}


def execute(call: ToolCall, memory: Memory) -> str:
    """ツールを実行して、function_call_output に入れる文字列を返す。

    モデルの入力が悪いときの失敗は、理由を文字列にして返し、モデルに直させる。
    Blob に届かないなどの失敗は例外のまま上げる（run をやり直す）。
    """
    spec = TOOLS.get(call.name)
    if spec is None:
        return f"Error: 未知のツール {call.name}"
    try:
        args = json.loads(call.arguments)
        if not isinstance(args, dict):
            raise ToolArgumentError("引数は JSON のオブジェクトで指定する")
        return spec.handler(memory, args)
    except json.JSONDecodeError:
        return "Error: 引数が JSON として読めない"
    except (ToolArgumentError, MemoryAccessError) as e:
        return f"Error: {e}"
