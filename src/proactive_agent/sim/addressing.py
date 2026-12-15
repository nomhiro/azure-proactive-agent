"""エージェントの書き込みの宛先と、質問らしさ、勘所メモの形。エンジンと sim_check が同じ規則を使う。

チャットの書き込みには宛先の項目がない（`/sim` の channel は id、kind、name、text、
created_at だけ）。
そこで次の規則にする。

1. 本文の `@<handle>` が、そのペルソナあて（handle は Persona.handles。例 `@岡村`、`@班長`）。
2. `@` がなければ、そのスレッドを始めたペルソナあて（そのペルソナのスレッドへの返事）。
3. どちらもなければ、誰あてでもない（全員に向けた書き込み）。
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from proactive_agent.sim.model import ChannelThread, Persona

# 「ご確認ください」のような依頼は質問に数えない（言い直しの連絡の言い回しなので）
_QUESTION_WORDS = ("?", "？", "教えて", "でしょうか", "ですか", "ますか")

MEMO_HEADER = "【勘所メモ（下書き）】"
_SOURCE_LINE = re.compile(r"^出どころ[:：]\s*(.*)$", re.MULTILINE)
_SOURCE_SPLIT = re.compile(r"[,、，\s]+")


def looks_like_question(text: str) -> bool:
    return any(word in text for word in _QUESTION_WORDS)


def addressees(text: str, thread: ChannelThread, personas: Sequence[Persona]) -> tuple[str, ...]:
    mentioned = tuple(p.id for p in personas if any(f"@{handle}" in text for handle in p.handles))
    if mentioned:
        return mentioned
    starter = thread.messages[0] if thread.messages else None
    if starter is not None and starter.kind == "member":
        owner = next((p for p in personas if p.name == starter.name), None)
        if owner is not None:
            return (owner.id,)
    return ()


def is_memo(text: str) -> bool:
    return text.lstrip().startswith(MEMO_HEADER)


def cited_sources(text: str) -> tuple[str, ...]:
    """勘所メモの `出どころ:` の行に書かれた id（メッセージの id か記録の id）。"""
    found: list[str] = []
    for line in _SOURCE_LINE.findall(text):
        found.extend(s for s in _SOURCE_SPLIT.split(line.strip()) if s)
    return tuple(found)


def without_sources(text: str) -> str:
    """出どころの行を除いた本文。話題の語を数えるときに使う（引用の id を話題に数えない）。"""
    return _SOURCE_LINE.sub("", text)
