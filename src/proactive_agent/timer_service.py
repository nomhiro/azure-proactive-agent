"""Timers の操作（設計書 4.4、16章）。ストアと Service Bus の2つを、決まった順序で使う。

- arm は「scheduled message を入れてから、ストアに armed_token を書く」の順。書く前に落ちても、
  入れたメッセージは armed_token と合わずに worker が捨てるので、やり直せる。
- 起きた回の判定（reconcile）は run の前、run が終わったら complete。どちらも冪等で、
  worker が途中で落ちても、再配信された同じメッセージで続きから進む。
- 取り消しは「ストアを cancelled にしてから、scheduled message を取り消す」の順。
  取り消しに失敗しても、起きたメッセージはストアとの照合で捨てられる。
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from proactive_agent.events import InboxEvent
from proactive_agent.schedules import ScheduleSpec
from proactive_agent.timers import (
    Discard,
    Fire,
    Redelivery,
    Timer,
    TimerConflict,
    TimerKind,
    new_arm_token,
    next_occurrence,
    reconcile,
    timer_event_id,
)

log = logging.getLogger(__name__)

MIN_FOLLOWUP_DELAY = timedelta(minutes=1)
MAX_FOLLOWUP_DELAY = timedelta(days=30)
MAX_ACTIVE_FOLLOWUPS = 20  # 1プロジェクトの active なフォローアップの数
MAX_NOTE_CHARS = 1000
# sync が「arm が失われた」と見なすまでの猶予。予定時刻を過ぎていても、worker が起きて
# 処理している最中は作り直さない（作り直すと、いま届く回がトークン違いで捨てられる）。
LOST_ARM_GRACE = timedelta(minutes=10)
MAX_UPDATE_ATTEMPTS = 5


class TimerError(Exception):
    """モデルの指定が受け付けられない。理由をモデルに返して直させる。"""


class TimerStore(Protocol):
    def get(self, project_id: str, timer_id: str) -> Timer | None: ...

    def create(self, timer: Timer) -> Timer:
        """すでに同じ id があれば TimerConflict。"""
        ...

    def replace(self, timer: Timer) -> Timer:
        """timer.etag が合うときだけ置き換える。合わなければ TimerConflict。"""
        ...

    def list_for_project(self, project_id: str, kind: TimerKind) -> list[Timer]: ...

    def list_config_schedules(self) -> list[Timer]: ...


class InboxScheduler(Protocol):
    def schedule(self, event: InboxEvent, due_at: datetime) -> int:
        """due_at に inbox へ届く scheduled message を入れ、sequence number を返す。"""
        ...

    def cancel(self, sequence_number: int) -> None: ...


@dataclass(frozen=True)
class Admitted:
    """run に入れるタイマーの回。timer は、起きた回を記録したあとの状態。"""

    timer: Timer
    event: InboxEvent


class TimerService:
    def __init__(
        self,
        store: TimerStore,
        scheduler: InboxScheduler,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._store = store
        self._scheduler = scheduler
        self._clock = clock

    # ---- フォローアップ（エージェントのツール） ----

    def set_followup(self, tenant_id: str, project_id: str, due_at: datetime, note: str) -> Timer:
        now = self._clock()
        if due_at.tzinfo is None:
            raise TimerError(
                "due_at にはタイムゾーンのオフセットを付ける（例: 2026-12-12T09:00:00+09:00）"
            )
        due_at = due_at.astimezone(UTC)
        if due_at < now + MIN_FOLLOWUP_DELAY:
            raise TimerError(
                f"due_at は今から {int(MIN_FOLLOWUP_DELAY.total_seconds() // 60)} 分より先にする"
            )
        if due_at > now + MAX_FOLLOWUP_DELAY:
            raise TimerError(f"due_at は今から {MAX_FOLLOWUP_DELAY.days} 日以内にする")
        note = note.strip()
        if not note or len(note) > MAX_NOTE_CHARS:
            raise TimerError(f"note は1から {MAX_NOTE_CHARS} 文字")
        active = [t for t in self._store.list_for_project(project_id, "followup") if _is_active(t)]
        if len(active) >= MAX_ACTIVE_FOLLOWUPS:
            raise TimerError(
                f"active なフォローアップが上限 {MAX_ACTIVE_FOLLOWUPS} 件に達している。"
                "不要なものを followup_cancel で取り消す"
            )
        timer = Timer(
            id=f"fu-{secrets.token_hex(6)}",
            tenant_id=tenant_id,
            project_id=project_id,
            kind="followup",
            note=note,
            created_by="agent",
            created_at=now,
        )
        armed = self._arm(timer, due_at)
        return self._write_armed(armed, self._store.create)

    def cancel_followup(self, project_id: str, timer_id: str) -> Timer:
        timer = self._store.get(project_id, timer_id)
        if timer is None or timer.kind != "followup":
            raise TimerError(f"フォローアップ {timer_id} はない")
        if timer.status != "active":
            raise TimerError(f"フォローアップ {timer_id} はすでに {timer.status}")
        if timer.fired_token is not None:
            # 起きた回の run の中で自分を取り消すと、done のはずが cancelled になる。
            raise TimerError(
                f"フォローアップ {timer_id} はすでに起きている（この run の終わりに閉じる）"
            )
        before, after = self._update(project_id, timer_id, _cancelled)
        self._cancel_quietly(before.armed_sequence_number)
        return after

    def list_followups(self, project_id: str) -> list[Timer]:
        found = [t for t in self._store.list_for_project(project_id, "followup") if _is_active(t)]
        return sorted(found, key=lambda t: t.armed_due_at or t.created_at)

    # ---- worker（run の前と後） ----

    def admit(self, event: InboxEvent) -> Admitted | Discard:
        """起きたメッセージをストアと照らす。Fire なら回を記録し、schedule は次の回を arm する。"""
        assert event.timer_id is not None and event.due_at is not None
        timer = self._store.get(event.project_id, event.timer_id)
        verdict = reconcile(timer, event)
        if isinstance(verdict, Discard):
            return verdict
        assert timer is not None
        if isinstance(verdict, Redelivery):
            return Admitted(timer, event)
        assert isinstance(verdict, Fire)
        return Admitted(self._fire(timer, event), event)

    def complete(self, admitted: Sequence[Admitted]) -> None:
        """run が終わった回を記録する。フォローアップは done になる。何度呼んでもよい。"""
        last_token: dict[tuple[str, str], str] = {}
        for a in admitted:
            assert a.event.arm_token is not None
            last_token[(a.timer.project_id, a.timer.id)] = a.event.arm_token
        for (project_id, timer_id), token in last_token.items():
            self._update(project_id, timer_id, lambda t, token=token: _completed(t, token))

    def _fire(self, timer: Timer, event: InboxEvent) -> Timer:
        now = self._clock()
        assert event.due_at is not None
        fired = timer.model_copy(
            update={"fired_token": event.arm_token, "fired_due_at": event.due_at, "fired_at": now}
        )
        if timer.kind == "followup":
            cleared = fired.model_copy(
                update={"armed_token": None, "armed_due_at": None, "armed_sequence_number": None}
            )
            return self._store.replace(cleared)
        # 止まっていた間の回は飛ばし、いまより後の最初の回を arm する（一度に流さない）。
        assert timer.cron and timer.timezone
        due = next_occurrence(timer.cron, timer.timezone, max(now, event.due_at))
        return self._write_armed(self._arm(fired, due), self._store.replace)

    # ---- sync（config/schedules.yaml をストアに合わせる） ----

    def sync(self, specs: Sequence[ScheduleSpec]) -> list[str]:
        """config の schedule を Timer ストアに反映する。冪等で、何をしたかを文で返す。"""
        now = self._clock()
        report: list[str] = []
        wanted = {(s.project_id, s.timer_id) for s in specs}
        for spec in specs:
            report.append(self._sync_one(spec, now))
        for stored in self._store.list_config_schedules():
            if (stored.project_id, stored.id) in wanted or stored.status != "active":
                continue
            before, _ = self._update(stored.project_id, stored.id, _cancelled)
            self._cancel_quietly(before.armed_sequence_number)
            report.append(f"{stored.project_id}/{stored.id}: config にないので cancelled にした")
        return report

    def _sync_one(self, spec: ScheduleSpec, now: datetime) -> str:
        label = f"{spec.project_id}/{spec.timer_id}"
        stored = self._store.get(spec.project_id, spec.timer_id)
        base = Timer(
            id=spec.timer_id,
            tenant_id=spec.tenant_id,
            project_id=spec.project_id,
            kind="schedule",
            note=spec.note,
            cron=spec.cron,
            timezone=spec.timezone,
            include_pending=spec.include_pending,
            created_by="config",
            created_at=now,
        )
        if stored is None:
            armed = self._arm(base, next_occurrence(spec.cron, spec.timezone, now))
            created = self._write_armed(armed, self._store.create)
            return f"{label}: 作って arm した（次は {created.armed_due_at:%Y-%m-%d %H:%M} UTC）"

        edited = stored.model_copy(
            update={
                "note": spec.note,
                "cron": spec.cron,
                "timezone": spec.timezone,
                "include_pending": spec.include_pending,
                "status": "active",
            }
        )
        if _needs_rearm(stored, spec, now):
            due = next_occurrence(spec.cron, spec.timezone, now)
            written = self._write_armed(self._arm(edited, due), self._store.replace)
            self._cancel_quietly(stored.armed_sequence_number)
            return f"{label}: arm し直した（次は {written.armed_due_at:%Y-%m-%d %H:%M} UTC）"
        if edited != stored:
            self._store.replace(edited)
            return f"{label}: note などを更新した（arm はそのまま）"
        return f"{label}: 変更なし（次は {stored.armed_due_at:%Y-%m-%d %H:%M} UTC）"

    # ---- arm の共通部分 ----

    def _arm(self, timer: Timer, due_at: datetime) -> Timer:
        """scheduled message を inbox に入れ、armed_* を埋めた Timer を返す（まだ書かない）。"""
        token = new_arm_token()
        event = InboxEvent(
            event_id=timer_event_id(timer.id, token),
            tenant_id=timer.tenant_id,
            project_id=timer.project_id,
            kind="timer",
            source=f"timer.{timer.kind}",
            received_at=due_at,
            text=timer.note,
            timer_id=timer.id,
            arm_token=token,
            due_at=due_at,
        )
        sequence_number = self._scheduler.schedule(event, due_at)
        log.info("arm timer=%s due=%s token=%s seq=%d", timer.id, due_at, token, sequence_number)
        return timer.model_copy(
            update={
                "armed_token": token,
                "armed_due_at": due_at,
                "armed_sequence_number": sequence_number,
            }
        )

    def _write_armed(self, armed: Timer, write: Callable[[Timer], Timer]) -> Timer:
        """arm した Timer を書く。ぶつかったら、いま入れた scheduled message を取り消す。"""
        try:
            return write(armed)
        except TimerConflict:
            self._cancel_quietly(armed.armed_sequence_number)
            raise

    def _update(
        self, project_id: str, timer_id: str, change: Callable[[Timer], Timer]
    ) -> tuple[Timer, Timer]:
        """読んで、変えて、etag つきで書く。ぶつかったら読み直す。(変える前, 変えた後) を返す。"""
        for attempt in range(MAX_UPDATE_ATTEMPTS):
            current = self._store.get(project_id, timer_id)
            if current is None:
                raise TimerConflict(f"timer {timer_id} がない")
            changed = change(current)
            if changed == current:
                return current, current
            try:
                return current, self._store.replace(changed)
            except TimerConflict:
                log.info("timer %s の更新がぶつかった（%d 回目）", timer_id, attempt + 1)
        raise TimerConflict(f"timer {timer_id} を {MAX_UPDATE_ATTEMPTS} 回やっても更新できない")

    def _cancel_quietly(self, sequence_number: int | None) -> None:
        """scheduled message の取り消し。失敗しても、届いた回はストアとの照合で捨てられる。"""
        if sequence_number is None:
            return
        try:
            self._scheduler.cancel(sequence_number)
        except Exception:
            log.warning("scheduled message %d を取り消せなかった", sequence_number, exc_info=True)


def _is_active(timer: Timer) -> bool:
    return timer.status == "active"


def _cancelled(timer: Timer) -> Timer:
    if timer.status != "active":
        return timer
    return timer.model_copy(
        update={
            "status": "cancelled",
            "armed_token": None,
            "armed_due_at": None,
            "armed_sequence_number": None,
        }
    )


def _completed(timer: Timer, token: str) -> Timer:
    done = timer.model_copy(update={"completed_token": token})
    if timer.kind == "followup" and timer.status == "active":
        done = done.model_copy(update={"status": "done"})
    return done


def _needs_rearm(stored: Timer, spec: ScheduleSpec, now: datetime) -> bool:
    if stored.status != "active" or stored.armed_token is None or stored.armed_due_at is None:
        return True
    if (stored.cron, stored.timezone) != (spec.cron, spec.timezone):
        return True
    return stored.armed_due_at < now - LOST_ARM_GRACE
