"""承認の関所（設計書 4.7、18章）。承認の結果（kind=approval_result）を1件処理する。

関所は worker に1つだけ置く。実行する者が最後に確かめれば、チャットアプリ、運用コンソール、将来の
Teams のどの経路から来ても漏れない。確かめるのは「actor_id が指す人が、その call の承認者のロールを
持つか」だけで、actor_id が本物かどうかは送る側が保証する（4.7 の信頼の境界）。

1. Suspension と call を引く。call が pending でなければ何もしない（二度押し、別のイベントでの再送）
2. 期限が切れていたら拒否する
3. メンバー表にいない、またはロールがなければ、拒否を記録してスレッドに知らせる。
   エージェントは呼ばない
4. 通れば、承認なら GitHubWriter で実行（call_id が冪等キー）、却下なら却下の出力を作る。
   ターンの承認待ちが全部決まったら、中断した応答から枝分かれして続ける
結果の書き込み（投稿、Suspension の更新、受領証）は、呼び出し側（worker）が1回のバッチで行う。
実行はそのバッチの前にある。バッチの前に落ちても、やり直しの実行は「すでにある」になり、
同じ出力で続く。
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from proactive_agent.approvals import (
    Denial,
    DenialReason,
    GatedCall,
    GitHubWriter,
    MemberReader,
    Suspension,
    SuspensionReader,
    mask_actor,
)
from proactive_agent.events import InboxEvent
from proactive_agent.run import RunResult
from proactive_agent.tools import Post

log = logging.getLogger(__name__)

# 承認が出そろった Suspension を再開する関数（worker が agent と memory を束ねて渡す）
ResumeFn = Callable[[Suspension, Sequence[dict[str, str]], InboxEvent], RunResult]


@dataclass(frozen=True)
class GateOutcome:
    """1件の承認の結果。書き込むものだけを持つ。"""

    posts: tuple[Post, ...] = ()  # スレッドへの知らせ、再開した run の投稿
    updated: tuple[Suspension, ...] = ()  # 置き換える Suspension
    resumed: RunResult | None = None  # エージェントを呼んだとき（呼ばなければ None）


IGNORED = GateOutcome()

_TOOL_NAMES = {
    "github_comment": "GitHub へのコメント",
    "github_set_assignees": "GitHub の担当者の設定",
}


def _output(call: GatedCall) -> dict[str, str]:
    assert call.output is not None
    return {"type": "function_call_output", "call_id": call.call_id, "output": call.output}


def process_approval(
    event: InboxEvent,
    *,
    suspensions: SuspensionReader,
    members: MemberReader,
    github: GitHubWriter,
    resume: ResumeFn,
    now: datetime,
) -> GateOutcome:
    assert event.suspension_id and event.call_id and event.decision and event.actor_id
    who = mask_actor(event.actor_id)
    suspension = suspensions.get_suspension(event.project_id, event.suspension_id)
    call = suspension.call(event.call_id) if suspension else None
    if suspension is None or call is None:
        log.warning(
            "承認を無視: suspension=%s call=%s がない event=%s actor=%s",
            event.suspension_id,
            event.call_id,
            event.event_id,
            who,
        )
        return IGNORED
    if call.status != "pending":
        log.info(
            "承認を無視: call=%s は pending でない（status=%s）。何も実行しない "
            "suspension=%s event=%s actor=%s decision=%s",
            call.call_id,
            call.status,
            suspension.id,
            event.event_id,
            who,
            event.decision,
        )
        return IGNORED
    title = _TOOL_NAMES.get(call.tool, call.tool)
    if suspension.status == "expired" or now >= suspension.expires_at:
        log.info(
            "承認を拒否: 期限切れ（%s）。実行しない call=%s event=%s actor=%s",
            suspension.expires_at.isoformat(timespec="seconds"),
            call.call_id,
            event.event_id,
            who,
        )
        expired = (
            suspension.model_copy(update={"status": "expired"})
            if suspension.status == "waiting"
            else suspension
        )
        notice = (
            f"承認できません: 「{title}」の承認の期限が切れています。必要なら頼み直してください。"
        )
        return GateOutcome((Post(call.thread_key, notice),), (expired,))

    reason = _denial_reason(event, call, members)
    if reason is not None:
        log.info(
            "承認を拒否: %s。エージェントは呼ばない・実行しない call=%s role=%s event=%s actor=%s "
            "decision=%s",
            reason,
            call.call_id,
            call.approver_role,
            event.event_id,
            who,
            event.decision,
        )
        denial = Denial(
            event_id=event.event_id,
            actor_id=event.actor_id,
            decision=event.decision,
            reason=reason,
            at=now,
        )
        denied = call.model_copy(update={"denials": [*call.denials, denial]})
        notice = (
            f"承認できません: 「{title}」の承認は {call.approver_role} のロールを持つ人だけが"
            + (
                "できます。あなたはこのプロジェクトのメンバーとして登録されていません。"
                if reason == "not_member"
                else "できます。あなたにはそのロールがありません。"
            )
        )
        return GateOutcome((Post(call.thread_key, notice),), (suspension.with_call(denied),))

    decided = _decide(event, call, github, now)
    suspension = suspension.with_call(decided)
    if not suspension.all_decided():
        log.info(
            "承認を記録: call=%s %s。ほかの承認待ちが残っているので再開しない suspension=%s",
            call.call_id,
            decided.status,
            suspension.id,
        )
        return GateOutcome((), (suspension,))
    outputs = [*suspension.ready_outputs, *(_output(c) for c in suspension.calls)]
    log.info(
        "承認が出そろった。中断した応答 %s から再開する suspension=%s",
        suspension.response_id,
        suspension.id,
    )
    result = resume(suspension, outputs, event)
    resumed = suspension.model_copy(update={"status": "resumed"})
    return GateOutcome(result.posts, (resumed,), result)


def _denial_reason(
    event: InboxEvent, call: GatedCall, members: MemberReader
) -> DenialReason | None:
    assert event.actor_id
    member = members.get(event.project_id, event.actor_id)
    if member is None:
        return "not_member"
    if call.approver_role not in member.roles:
        return "missing_role"
    return None


def _decide(event: InboxEvent, call: GatedCall, github: GitHubWriter, now: datetime) -> GatedCall:
    assert event.actor_id
    if event.decision == "approve":
        # 実行はバッチの前。call_id が冪等キーなので、やり直しても書き込みは1回で出力は同じ。
        result = github.execute(call.call_id, call.tool, call.parsed_arguments())
        log.info(
            "承認を受理して実行した call=%s tool=%s event=%s actor=%s",
            call.call_id,
            call.tool,
            event.event_id,
            mask_actor(event.actor_id),
        )
        output = (
            f"{result} Tell the members the result with post_message in "
            f"thread_key={call.thread_key}."
        )
        status = "approved"
    else:
        log.info(
            "却下を受理した（実行しない）call=%s tool=%s event=%s actor=%s",
            call.call_id,
            call.tool,
            event.event_id,
            mask_actor(event.actor_id),
        )
        output = (
            f"Rejected: a person with the {call.approver_role} role rejected this operation, "
            "so it was NOT executed. Do not retry it on your own. Tell the members it was "
            f"rejected with post_message in thread_key={call.thread_key}."
        )
        status = "rejected"
    return call.model_copy(
        update={"status": status, "decided_by": event.actor_id, "decided_at": now, "output": output}
    )
