"""人への質問と勘所メモの決まりのうち、コードで決まるもの（設計書 21.19 の 12-30）。

数、時刻、相手、出来事の ID は、charter の文では守りきれなかった。12-30 には、モデルが数え違えて
3 問めを聞いた。質問は `ask_member` だけで書かせ、`post_message` に書いた質問は断る。

ここは純粋な判断だけを持つ。チャットと記録の読み取りは tools.py が行う。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta, tzinfo
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

# 書き込みは run が終わってから届く。枠の終わりぎわに受けると、届くのが枠の外になる
CLOSING_MARGIN = timedelta(minutes=2)

_QUESTION = re.compile(
    r"[?？]|(?:です|ます|ました|でした|でしょう|ません)か|教えて|聞かせて|お聞きし|うかがい|伺い"
)

MEMO_HEADER = "【勘所メモ（下書き）】"
_SOURCES = re.compile(r"^出どころ[:：][ \t]*(.*)$", re.MULTILINE)
_SOURCE_SPLIT = re.compile(r"[,、，\s]+")
_QUOTE = re.compile(r"「([^「」]+)」")
MIN_QUOTE_CHARS = 5  # 「乾燥時間」のような語だけの引用は、本人の言葉を残したことにならない


class AskWindow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    start: time
    end: time

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.start >= self.end:
            raise ValueError("start は end より前にする")
        return self


class AskRule(BaseModel):
    """1 人のメンバーに聞いてよい数と時刻。平日だけ。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    member_id: str
    handles: tuple[str, ...] = Field(min_length=1)  # 先頭を、質問の宛先に書く
    daily_limit: int = Field(ge=1)
    windows: tuple[AskWindow, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _windows_in_order(self) -> Self:
        if any(a.end > b.start for a, b in zip(self.windows, self.windows[1:], strict=False)):
            raise ValueError("windows は早い順に、重ならないように書く")
        return self

    @property
    def lead(self) -> str:
        """質問の書き出し。ここから数えるので、質問の本文は必ずこれで始める。"""
        return f"@{self.handles[0]} "

    def compose(self, incident_id: str, question: str) -> str:
        return f"{self.lead}{incident_id} の件です。{question}"

    def is_question(self, text: str) -> bool:
        """compose が作った書き込みか。"""
        return re.match(re.escape(self.lead) + r"\S+ の件です。", text) is not None

    def mentioned_in(self, text: str) -> bool:
        return any(f"@{h}" in text for h in self.handles)

    def is_open(self, local: datetime) -> bool:
        return local.weekday() < 5 and any(
            w.start <= local.time() and local < _at(local, w.end) - CLOSING_MARGIN
            for w in self.windows
        )

    def next_window(self, local: datetime, *, tomorrow: bool = False) -> tuple[datetime, datetime]:
        """local より後に開く最初の枠。tomorrow なら、次の平日から探す。"""
        day = local + timedelta(days=1) if tomorrow else local
        while True:
            if day.weekday() < 5:
                for w in self.windows:
                    start = _at(day, w.start)
                    if start > local:
                        return start, _at(day, w.end)
            day += timedelta(days=1)


def _at(day: datetime, clock: time) -> datetime:
    return datetime.combine(day.date(), clock, tzinfo=day.tzinfo)


@dataclass(frozen=True)
class AskDesk:
    """1 回の run の間、質問の決まりを引くもの。決まりのないプロジェクトでは rules が空。"""

    rules: tuple[AskRule, ...] = ()
    run_id: str = ""
    timezone: tzinfo = UTC
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)

    def now(self) -> datetime:
        return self.clock().astimezone(self.timezone)

    def midnight(self) -> datetime:
        return self.now().replace(hour=0, minute=0, second=0, microsecond=0)

    def rule_for(self, handle: str) -> AskRule | None:
        name = handle.strip().removeprefix("@")
        return next((r for r in self.rules if name in r.handles), None)


NO_ASKS = AskDesk()


def refusal_to_ask(rule: AskRule, asked: int, local: datetime) -> str | None:
    """今は聞けない理由。聞けるなら None。次に聞ける時刻を必ず添える（タイマーに使えるように）。"""
    who = rule.handles[0]
    if asked >= rule.daily_limit:
        start, _ = rule.next_window(local, tomorrow=True)
        return (
            f"{who}には今日もう {asked} 問聞いた（1 日 {rule.daily_limit} 問まで）。"
            "今日は聞かない。"
            f"続きが要るなら、次に聞けるのは {start.isoformat(timespec='minutes')} から"
        )
    if not rule.is_open(local):
        start, end = rule.next_window(local)
        return (
            f"{who}には今は聞けない。次に聞けるのは {start.isoformat(timespec='minutes')} から "
            f"{end:%H:%M} まで。followup_set でその初めの時刻に起きて聞く"
        )
    return None


def looks_like_question(text: str) -> bool:
    return _QUESTION.search(text) is not None


def is_memo(text: str) -> bool:
    return MEMO_HEADER in text


def memo_sources(text: str) -> tuple[str, ...]:
    return tuple(s for line in _SOURCES.findall(text) for s in _SOURCE_SPLIT.split(line) if s)


def memo_quotes(text: str) -> tuple[str, ...]:
    return tuple(q for q in _QUOTE.findall(_SOURCES.sub("", text)) if len(q) >= MIN_QUOTE_CHARS)


def quotes_any(quotes: Iterable[str], originals: Sequence[str]) -> bool:
    """引用のどれかが、元の書き込みにそのままあるか。空白と句点の違いは見ない。"""

    def plain(s: str) -> str:
        return re.sub(r"[\s。]", "", s)

    sources = [plain(o) for o in originals]
    return any(plain(q) in s for q in quotes for s in sources)
