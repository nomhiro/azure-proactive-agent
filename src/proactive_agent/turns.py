"""hosted agent の Responses 応答を、worker が次にすることの型にする。

応答の `status` は、worker に返す関数呼び出しがあっても `completed` のままになる（設計書 4.9）。
そのため、同じ応答の中に、組になる `function_call_output` がない `function_call` があるかどうかで、
worker の番かどうかを決める。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class AgentResponseError(Exception):
    """応答が failed や incomplete だった。やり直せば直るかもしれない。"""


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    name: str
    arguments: str  # モデルが作った JSON 文字列。検証は実行する側がする


@dataclass(frozen=True)
class Final:
    text: str
    session_id: str | None
    response_id: str | None = None


@dataclass(frozen=True)
class NeedsTools:
    calls: tuple[ToolCall, ...]
    session_id: str | None
    # この応答の ID。承認待ちで止めた run は、ここから枝分かれして続ける（previous_response_id）
    response_id: str | None = None


AgentTurn = Final | NeedsTools


def pending_calls(output: list[dict[str, Any]]) -> tuple[ToolCall, ...]:
    """組になる function_call_output がない function_call を、出てきた順に返す。"""
    answered = {item["call_id"] for item in output if item.get("type") == "function_call_output"}
    return tuple(
        ToolCall(item["call_id"], item["name"], item.get("arguments") or "{}")
        for item in output
        if item.get("type") == "function_call" and item["call_id"] not in answered
    )


def parse_turn(response: dict[str, Any]) -> AgentTurn:
    status = response.get("status")
    if status != "completed":
        raise AgentResponseError(f"応答の status が {status!r}: {response.get('error')!r}")
    session_id = response.get("agent_session_id")
    response_id = response.get("id")
    output = response.get("output") or []
    calls = pending_calls(output)
    if calls:
        return NeedsTools(calls, session_id, response_id)
    text = "".join(
        part.get("text", "")
        for item in output
        if item.get("type") == "message"
        for part in item.get("content") or []
        if part.get("type") == "output_text"
    )
    return Final(text, session_id, response_id)
