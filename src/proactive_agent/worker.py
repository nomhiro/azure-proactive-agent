"""worker。inbox（Service Bus の session つきキュー）から run を動かす（設計書 4.3、4.9）。

1. 次の session（= 次のプロジェクト）のロックを取る。持つ間は同じプロジェクトの run が他に走らない
2. その時点で溜まっているメッセージを空になるまで受信する
3. タイマーのメッセージは Timer ストアと照らし、正しい回だけを残す（古い回、取り消しは捨てる）
4. run の前に outbox の受領証を引く。受領証にある event は処理済みなので、エージェントを呼ばずに
   配信の依頼だけを送り直して complete する（17章）
5. 承認の結果（kind=approval_result）は run_batch に混ぜず、届いた順に1件ずつ関所（gate.py）に通す。
   それぞれに受領証を書く（18章）
6. 残りを1回の run_batch に渡す。brief（include_pending のタイマー）なら未読の保留イベントも渡す
7. 成功したら brief の既読、outbox の行と受領証と承認待ち（1つのトランザクション）、配信の依頼、
   回の完了の順に記録して、全部 complete する。承認待ちで中断した run も成功の一種。
   失敗したら abandon して、同じイベントでやり直す

状態の持ち主は Service Bus のロック1つにしてある。worker が落ちるとロックが切れ、
同じメッセージが delivery_count を増やして再配信される。run は途中からではなく最初からやり直す。
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol

from azure.core.credentials import TokenCredential
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient
from azure.servicebus import (
    NEXT_AVAILABLE_SESSION,
    AutoLockRenewer,
    ServiceBusClient,
    ServiceBusReceivedMessage,
    ServiceBusReceiver,
)
from azure.servicebus.exceptions import OperationTimeoutError, ServiceBusError
from azure.storage.blob import BlobServiceClient
from pydantic import ValidationError

from proactive_agent.agent_client import HostedAgentClient
from proactive_agent.approvals import (
    ApprovalPolicy,
    GitHubWriter,
    MemberReader,
    Suspension,
    load_approvals,
)
from proactive_agent.chat import ChatReader
from proactive_agent.commit import Commit, commit_outcome, new_suspension
from proactive_agent.config import (
    INBOX_QUEUE,
    CosmosSettings,
    Settings,
    configure_logging,
    load_azd_env,
)
from proactive_agent.events import InboxEvent, run_id_for
from proactive_agent.gate import GateOutcome, process_approval
from proactive_agent.github_app import APP_IDS_FILE, AppKind, load_ids_file, read_key
from proactive_agent.github_client import GitHubClient, make_client, new_http
from proactive_agent.github_live import LiveGitHubWriter, bot_login_of
from proactive_agent.github_read import GitHubReader
from proactive_agent.github_target import (
    NO_GITHUB,
    GitHubScope,
    RoutingGitHubWriter,
    scopes_by_project,
)
from proactive_agent.inbox_scheduler import ServiceBusInboxScheduler
from proactive_agent.memory import BlobStore, MemoryStore
from proactive_agent.outbox import OutboxMessage, RunReceipt, ServiceBusDispatchQueue
from proactive_agent.registry import config_dir_from_env, load_config
from proactive_agent.run import (
    AgentPort,
    InvalidBatch,
    PendingBrief,
    RunLimitExceeded,
    RunResult,
    resume_run,
    run_batch,
)
from proactive_agent.schedules import Schedules, load_schedules
from proactive_agent.store import Containers, RunRecord
from proactive_agent.timer_service import Admitted, TimerService
from proactive_agent.timers import Discard
from proactive_agent.tools import GATED_TOOLS
from proactive_agent.triage import PendingEvent
from proactive_agent.workplace_read import WorkplaceReader, workplace_readers_by_project

log = logging.getLogger(__name__)

SESSION_WAIT_SECONDS = 30  # 空いている session を待つ時間
DRAIN_WAIT_SECONDS = 2  # 受信が空になったと見なすまでの待ち
MAX_MESSAGES_PER_RUN = 100
FAILURE_BACKOFF_SECONDS = 10
BRIEF_PENDING_LIMIT = 50  # brief の1回に渡す保留イベントの上限
FINAL_TEXT_MAX_CHARS = 20_000

Received = tuple[ServiceBusReceivedMessage, InboxEvent]


class RunLog(Protocol):
    def record(self, run: RunRecord) -> None: ...


class OutboxLog(Protocol):
    def receipts_for(self, project_id: str, event_ids: Sequence[str]) -> list[RunReceipt]: ...

    def commit_run(
        self,
        messages: Sequence[OutboxMessage],
        receipt: RunReceipt,
        suspensions: Sequence[Suspension] = (),
    ) -> None: ...

    def get_suspension(self, project_id: str, suspension_id: str) -> Suspension | None: ...


class DispatchQueue(Protocol):
    def enqueue(self, project_id: str, message_ids: Sequence[str]) -> None: ...


class PendingReader(Protocol):
    def unread_for_brief(
        self, project_id: str, brief_event_id: str, limit: int
    ) -> list[PendingEvent]: ...

    def mark_read(
        self, items: Sequence[PendingEvent], brief_event_id: str, at: datetime
    ) -> None: ...


@dataclass(frozen=True)
class WorkerDeps:
    """worker が run のために持つもの。"""

    store: MemoryStore
    agent: AgentPort
    runs: RunLog
    timers: TimerService
    pending: PendingReader
    schedules: Schedules
    outbox: OutboxLog
    dispatch: DispatchQueue
    chat: ChatReader
    policy: ApprovalPolicy
    members: MemberReader
    github: GitHubWriter
    # project_id -> GitHub の範囲（担当の repo、sim か live か、許可したログイン）
    github_scopes: Mapping[str, GitHubScope]
    # live の GitHub を読むもの。設定がないときは None（live の担当は、読み取りのツールを断る）
    github_reader: GitHubReader | None = None
    # project_id -> 模擬の職場の記録の読み手。担当に workplace があるプロジェクトだけにある
    workplace_readers: Mapping[str, WorkplaceReader] = field(default_factory=dict)
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)


class PoisonMessage(Exception):
    """読めないメッセージ。何度やり直しても同じなので dead-letter にする。"""


def parse_event(body: bytes, session_id: str) -> InboxEvent:
    try:
        event = InboxEvent.model_validate_json(body)
    except ValidationError as e:
        raise PoisonMessage(f"InboxEvent として読めない: {e.error_count()} 件の誤り") from e
    if event.project_id != session_id:
        raise PoisonMessage(f"project_id {event.project_id} が session {session_id} と違う")
    return event


def drain(receiver: ServiceBusReceiver) -> list[ServiceBusReceivedMessage]:
    """空の受信が返るまで、短い受信を繰り返す。run に渡す束の大きさには上限を置く。"""
    messages: list[ServiceBusReceivedMessage] = []
    while len(messages) < MAX_MESSAGES_PER_RUN:
        received = receiver.receive_messages(
            max_message_count=MAX_MESSAGES_PER_RUN - len(messages),
            max_wait_time=DRAIN_WAIT_SECONDS,
        )
        if not received:
            break
        messages.extend(received)
    return messages


def serve_one_session(
    client: ServiceBusClient, deps: WorkerDeps, *, run_max_seconds: float
) -> None:
    """次の session を1つ受け取って処理する。空いている session がなければ何もしない。"""
    renewer = AutoLockRenewer(max_lock_renewal_duration=run_max_seconds)
    try:
        # NEXT_AVAILABLE_SESSION のとき、auto_lock_renewer は session のロックに効く。
        with client.get_queue_receiver(
            INBOX_QUEUE,
            session_id=NEXT_AVAILABLE_SESSION,
            max_wait_time=SESSION_WAIT_SECONDS,
            auto_lock_renewer=renewer,
        ) as receiver:
            session_id = receiver.session.session_id
            messages = drain(receiver)
            if messages:
                _handle(receiver, session_id, messages, deps)
    except OperationTimeoutError:
        pass  # 空いている session がない
    finally:
        renewer.close()


def _handle(
    receiver: ServiceBusReceiver,
    session_id: str,
    messages: Sequence[ServiceBusReceivedMessage],
    deps: WorkerDeps,
) -> None:
    for m in messages:
        log.info(
            "受信 session=%s message_id=%s delivery_count=%d enqueued=%s",
            session_id,
            m.message_id,
            m.delivery_count,
            m.enqueued_time_utc,
        )
    good: list[Received] = []
    for m in messages:
        try:
            good.append((m, parse_event(b"".join(m.body), session_id)))
        except PoisonMessage as e:
            log.error("dead-letter message_id=%s: %s", m.message_id, e)
            receiver.dead_letter_message(m, reason="PoisonMessage", error_description=str(e))
    if not good:
        return

    try:
        runnable, admitted, discarded = _admit_timer_events(good, deps)
    except Exception:
        log.exception(
            "session %s: タイマーの照合に失敗した。abandon して再配信に任せる", session_id
        )
        for m, _ in good:
            receiver.abandon_message(m)
        time.sleep(FAILURE_BACKOFF_SECONDS)
        return
    for m in discarded:
        receiver.complete_message(m)  # 古い回と取り消しは、run に入れずに捨てる
    if not runnable:
        return

    try:
        runnable, admitted, handled = _skip_handled(runnable, admitted, session_id, deps)
    except Exception:
        # 受領証を引けないまま run すると、処理済みのイベントを二重に投稿するおそれがある。
        log.exception("session %s: 受領証の確認に失敗した。abandon して再配信に任せる", session_id)
        for m, _ in runnable:
            receiver.abandon_message(m)
        time.sleep(FAILURE_BACKOFF_SECONDS)
        return
    for m in handled:
        receiver.complete_message(m)
    if not runnable:
        return

    # 承認の結果は run に混ぜない。届いた順に1件ずつ関所に通し、残りだけを普通の run にする。
    approvals = [(m, e) for m, e in runnable if e.kind == "approval_result"]
    if approvals:
        runnable = [(m, e) for m, e in runnable if e.kind != "approval_result"]
        _handle_approvals(receiver, session_id, approvals, deps)
        if not runnable:
            return

    events = [event for _, event in runnable]
    log.info(
        "session %s: %d 件を1回の run にまとめる event_ids=%s",
        session_id,
        len(events),
        [e.event_id for e in events],
    )
    run = RunRecord(
        id=run_id_for(events),
        project_id=session_id,
        tenant_id=events[0].tenant_id,
        event_ids=sorted({e.event_id for e in events}),
        event_keys=sorted({e.event_key for e in events if e.event_key}),
        status="started",
        started_at=datetime.now(UTC),
    )
    _record(deps.runs, run)
    brief_id = min((a.event.event_id for a in admitted if a.timer.include_pending), default=None)
    pending: PendingBrief | None = None
    try:
        pending = _load_pending(deps, session_id, brief_id)
        result = run_batch(
            events,
            deps.store,
            deps.agent,
            timers=deps.timers,
            timezone=deps.schedules.timezone_of(session_id),
            pending=pending,
            chat=deps.chat,
            policy=deps.policy,
            github=deps.github_scopes.get(session_id, NO_GITHUB),
            github_reader=deps.github_reader,
            workplace=deps.workplace_readers.get(session_id),
            asking=deps.schedules.asking.get(session_id, ()),
            clock=deps.clock,
        )
        # 記録はどれも冪等。ここで落ちたら abandon して、同じ束でやり直す。
        # 既読は受領証より前に付ける。受領証のあとの再配信では、brief が読んだ集合を引き直せない。
        # 受領証の前に落ちた再配信は、同じ brief の印がある保留も読むので、同じ束になる。
        if brief_id is not None and pending is not None:
            deps.pending.mark_read(pending.items, brief_id, deps.clock())
        outbox_ids = _commit_outbox(deps, run, [e.event_id for e in events], result)
        deps.dispatch.enqueue(session_id, outbox_ids)
        deps.timers.complete(admitted)
    except (RunLimitExceeded, InvalidBatch) as e:
        _record(deps.runs, _finished(run, "failed", error=f"{type(e).__name__}: {e}"))
        # 同じ入力でやり直しても直らない。
        log.error("session %s: run を打ち切って dead-letter にする: %s", session_id, e)
        _close_dead_lettered_timers(deps, admitted)
        for m, _ in runnable:
            receiver.dead_letter_message(m, reason=type(e).__name__, error_description=str(e))
        return
    except Exception as e:
        _record(deps.runs, _finished(run, "failed", error=f"{type(e).__name__}: {e}"))
        log.exception("session %s: run が失敗した。abandon して再配信に任せる", session_id)
        for m, _ in runnable:
            receiver.abandon_message(m)
        time.sleep(FAILURE_BACKOFF_SECONDS)
        return

    _record(
        deps.runs,
        _finished(
            run,
            "suspended" if result.suspended else "completed",
            round_trips=result.round_trips,
            tool_names=list(result.tool_names),
            final_text=result.final_text[:FINAL_TEXT_MAX_CHARS],
            pending_event_ids=[p.id for p in pending.items] if pending else [],
            outbox_ids=outbox_ids,
        ),
    )
    for m, _ in runnable:
        receiver.complete_message(m)
    log.info(
        "session %s: run %s の %d 件を complete した（保留イベント %d 件、投稿 %d 件）",
        session_id,
        result.run_id,
        len(runnable),
        len(pending.items) if pending else 0,
        len(outbox_ids),
    )


def _skip_handled(
    runnable: Sequence[Received], admitted: Sequence[Admitted], project_id: str, deps: WorkerDeps
) -> tuple[list[Received], list[Admitted], list[ServiceBusReceivedMessage]]:
    """受領証のある event を run から外す。(run する分、その回、complete する処理済みのメッセージ)。

    処理済みの event は、エージェントを呼ばない。受領証の outbox_ids の配信の依頼を送り直し
    （dispatcher は sent の行を飛ばす）、タイマーの完了を記録する。どちらも冪等。
    """
    receipts = deps.outbox.receipts_for(project_id, [e.event_id for _, e in runnable])
    done_ids = {event_id for r in receipts for event_id in r.event_ids}
    if not done_ids:
        return list(runnable), list(admitted), []
    fresh = [(m, e) for m, e in runnable if e.event_id not in done_ids]
    handled = [m for m, e in runnable if e.event_id in done_ids]
    log.info(
        "session %s: %d 件は受領証がある（処理済み）。エージェントを呼ばずに配信の依頼を送り直す "
        "receipts=%s",
        project_id,
        len(handled),
        [r.id for r in receipts],
    )
    for receipt in receipts:
        deps.dispatch.enqueue(project_id, receipt.outbox_ids)
    deps.timers.complete([a for a in admitted if a.event.event_id in done_ids])
    return fresh, [a for a in admitted if a.event.event_id not in done_ids], handled


def _commit_outbox(
    deps: WorkerDeps, run: RunRecord, event_ids: Sequence[str], result: RunResult
) -> list[str]:
    """run の投稿を outbox の行にして、受領証（承認待ちならカードと Suspension も）と一緒に
    1回のトランザクションで書く。ID を返す。"""
    now = deps.clock()
    created = new_suspension(result, run.tenant_id, run.project_id, deps.policy, now)
    commit = Commit(
        result.run_id, run.tenant_id, run.project_id, event_ids, result.posts, created=created
    )
    return commit_outcome(deps.outbox, commit, now)


def _handle_approvals(
    receiver: ServiceBusReceiver,
    session_id: str,
    approvals: Sequence[Received],
    deps: WorkerDeps,
) -> None:
    """承認の結果を、届いた順に1件ずつ処理する。1件が落ちたら、順序を守るためにそれ以降も
    abandon して再配信に任せる（先に complete した分はそのまま）。"""
    for index, (m, event) in enumerate(approvals):
        started = datetime.now(UTC)
        try:
            outcome, outbox_ids = _process_approval(session_id, event, deps)
        except RunLimitExceeded as e:
            # 同じ入力でやり直しても直らない（普通の run と同じ扱い）
            log.error("session %s: 再開した run を打ち切って dead-letter にする: %s", session_id, e)
            receiver.dead_letter_message(m, reason=type(e).__name__, error_description=str(e))
            continue
        except Exception:
            log.exception(
                "session %s: 承認の処理が失敗した。この件以降の承認を abandon して再配信に任せる",
                session_id,
            )
            for later, _ in approvals[index:]:
                receiver.abandon_message(later)
            time.sleep(FAILURE_BACKOFF_SECONDS)
            return
        if outcome.resumed is not None:
            result = outcome.resumed
            _record(
                deps.runs,
                RunRecord(
                    id=result.run_id,
                    project_id=session_id,
                    tenant_id=event.tenant_id,
                    event_ids=[event.event_id],
                    event_keys=[],
                    status="suspended" if result.suspended else "completed",
                    started_at=started,
                    finished_at=datetime.now(UTC),
                    round_trips=result.round_trips,
                    tool_names=list(result.tool_names),
                    final_text=result.final_text[:FINAL_TEXT_MAX_CHARS],
                    outbox_ids=outbox_ids,
                ),
            )
        receiver.complete_message(m)
        log.info(
            "session %s: 承認のイベント %s を complete した（投稿 %d 件、エージェント %s）",
            session_id,
            event.event_id,
            len(outbox_ids),
            "を呼んだ" if outcome.resumed else "は呼ばない",
        )


def _process_approval(
    session_id: str, event: InboxEvent, deps: WorkerDeps
) -> tuple[GateOutcome, list[str]]:
    """関所を通し、結果を outbox に書いて配信の依頼を送る。どれも冪等で、やり直しても同じになる。"""

    def resume(suspension: Suspension, outputs: Sequence[dict[str, str]], e: InboxEvent):
        return resume_run(
            suspension,
            outputs,
            e,
            deps.store,
            deps.agent,
            timers=deps.timers,
            chat=deps.chat,
            policy=deps.policy,
            github=deps.github_scopes.get(session_id, NO_GITHUB),
            github_reader=deps.github_reader,
            workplace=deps.workplace_readers.get(session_id),
            timezone=deps.schedules.timezone_of(session_id),
            asking=deps.schedules.asking.get(session_id, ()),
            clock=deps.clock,
        )

    now = deps.clock()
    outcome = process_approval(
        event,
        suspensions=deps.outbox,
        members=deps.members,
        github=deps.github,
        resume=resume,
        now=now,
    )
    result = outcome.resumed
    commit = Commit(
        result.run_id if result else run_id_for([event]),
        event.tenant_id,
        session_id,
        [event.event_id],
        outcome.posts,
        created=new_suspension(result, event.tenant_id, session_id, deps.policy, now)
        if result
        else None,
        updated=outcome.updated,
    )
    outbox_ids = commit_outcome(deps.outbox, commit, now)
    deps.dispatch.enqueue(session_id, outbox_ids)
    return outcome, outbox_ids


def _admit_timer_events(
    good: Sequence[Received], deps: WorkerDeps
) -> tuple[list[Received], list[Admitted], list[ServiceBusReceivedMessage]]:
    """タイマーのメッセージをストアと照らす。(run に入れるもの、入れた回、捨てるメッセージ)。"""
    runnable: list[Received] = []
    admitted: list[Admitted] = []
    discarded: list[ServiceBusReceivedMessage] = []
    for m, event in good:
        if event.kind != "timer":
            runnable.append((m, event))
            continue
        verdict = deps.timers.admit(event)
        log.info(
            "timer %s 回=%s 予定=%s enqueued=%s 判定=%s",
            event.timer_id,
            event.arm_token,
            event.due_at,
            m.enqueued_time_utc,
            verdict.reason if isinstance(verdict, Discard) else "run に入れる",
        )
        if isinstance(verdict, Discard):
            discarded.append(m)
        else:
            runnable.append((m, event))
            admitted.append(verdict)
    return runnable, admitted, discarded


def _load_pending(deps: WorkerDeps, project_id: str, brief_id: str | None) -> PendingBrief | None:
    """brief の run に渡す未読の保留イベント。brief でなければ None（M3 は brief だけが読む）。"""
    if brief_id is None:
        return None
    found = deps.pending.unread_for_brief(project_id, brief_id, BRIEF_PENDING_LIMIT + 1)
    return PendingBrief(found[:BRIEF_PENDING_LIMIT], truncated=len(found) > BRIEF_PENDING_LIMIT)


def _close_dead_lettered_timers(deps: WorkerDeps, admitted: Sequence[Admitted]) -> None:
    """dead-letter にした回は、もう run にならない。フォローアップを active のまま残さない。"""
    try:
        deps.timers.complete(admitted)
    except Exception:
        log.warning("dead-letter にした回を完了にできなかった", exc_info=True)


def _finished(
    run: RunRecord, status: Literal["completed", "failed", "suspended"], **fields: object
) -> RunRecord:
    return run.model_copy(update={"status": status, "finished_at": datetime.now(UTC), **fields})


def _record(runs: RunLog, run: RunRecord) -> None:
    """run の記録は診断のためで、書けなくても run は止めない。"""
    try:
        runs.record(run)
    except Exception:
        log.warning("run %s の記録（%s）を書けなかった", run.id, run.status, exc_info=True)


def serve_forever(client: ServiceBusClient, deps: WorkerDeps, *, run_max_seconds: float) -> None:
    while True:
        try:
            serve_one_session(client, deps, run_max_seconds=run_max_seconds)
        except ServiceBusError:
            log.exception("Service Bus のエラー。待ってやり直す")
            time.sleep(FAILURE_BACKOFF_SECONDS)


def _exit_on_sigterm(signum: int, frame: object) -> None:
    """コンテナの停止（revision の再起動やスケールイン）。進行中の run は捨てて終わる。

    SystemExit が finally を通るので、hosted agent の session は止まり、ロックは手放される。
    complete していないメッセージは別の worker に再配信される（run は最初からやり直す）。
    PID 1 は SIGTERM の既定の動作を持たないので、ハンドラーがないと猶予の30秒まで止まらない。
    """
    sys.exit(128 + signum)


@dataclass(frozen=True)
class LiveGitHub:
    writer: LiveGitHubWriter
    reader: GitHubReader


def build_live_github(config_dir: Path, credential: TokenCredential) -> LiveGitHub | None:
    """本物の GitHub への読み書きを組み立てる。App の識別子（config）と鍵の vault（kva-）の
    どちらかがなければ None で、live の担当はツールの呼び出しを断る。鍵は呼ぶときに読む
    （起動では読まないので、Key Vault の不調が sim の担当まで止めない）。"""
    endpoint = os.environ.get("AZURE_APPS_KEY_VAULT_ENDPOINT")
    ids = load_ids_file(config_dir / APP_IDS_FILE)
    if not endpoint or not {"read", "write"} <= ids.keys():
        log.warning("GitHub App の設定がない。live の担当は GitHub を読み書きできない")
        return None
    vault = SecretClient(endpoint, credential)
    http = new_http()

    def client_for(app: AppKind) -> GitHubClient:
        return make_client(ids[app]["app_id"], lambda: read_key(vault, app), http)

    return LiveGitHub(
        LiveGitHubWriter(
            client_for("write"),
            bot_login_of(ids["write"]["slug"]),
            after_comment_created=_faults_from_env(os.environ.get("WORKER_FAULTS")),
        ),
        GitHubReader(client_for("read")),
    )


def _faults_from_env(spec: str | None) -> Callable[[], None] | None:
    """環境変数 WORKER_FAULTS（`crash_after_github_comment`）。既定は無効。

    コメントを GitHub に作った直後、結果を commit する前に、プロセスを落とす。落とすのは、コメントを
    新しく作った経路だけなので、やり直しで印が見つかる経路では落ちない（1回で収まる）。"""
    names = {part.strip() for part in (spec or "").split(",") if part.strip()}
    unknown = names - {"crash_after_github_comment"}
    if unknown:
        raise ValueError(f"WORKER_FAULTS の項目 {sorted(unknown)} が読めない")
    if "crash_after_github_comment" not in names:
        return None

    def crash() -> None:
        log.warning("注入した障害: GitHub にコメントを作った直後に落とす（commit の前）")
        logging.shutdown()
        os._exit(137)

    return crash


def main() -> None:
    signal.signal(signal.SIGTERM, _exit_on_sigterm)
    parser = argparse.ArgumentParser(description="inbox から run を動かす worker")
    parser.add_argument("--azd-env", action="store_true", help="azd の環境変数を読む（ローカル用）")
    args = parser.parse_args()

    configure_logging()
    if args.azd_env:
        load_azd_env()
    settings = Settings.from_env()
    credential = DefaultAzureCredential()  # Container Apps では AZURE_CLIENT_ID の Managed Identity
    store = BlobStore(
        BlobServiceClient(settings.blob_endpoint, credential=credential).get_container_client(
            settings.memory_container
        )
    )
    agent = HostedAgentClient(settings.foundry_project_endpoint, settings.agent_name, credential)
    containers = Containers(CosmosSettings.from_env(), credential)
    config_dir = config_dir_from_env()
    schedules = load_schedules(config_dir)
    policy = load_approvals(config_dir, GATED_TOOLS)
    live = build_live_github(config_dir, credential)
    assignments = load_config(config_dir).assignments
    scopes = scopes_by_project(assignments, live_ready=live is not None)
    run_max_seconds = float(os.environ.get("WORKER_RUN_MAX_SECONDS", "900"))
    log.info("worker 開始 namespace=%s queue=%s", settings.servicebus_fqdn, INBOX_QUEUE)
    with ServiceBusClient(settings.servicebus_fqdn, credential) as client:
        deps = WorkerDeps(
            store=store,
            agent=agent,
            runs=containers.runs,
            timers=TimerService(containers.timers, ServiceBusInboxScheduler(client)),
            pending=containers.pending,
            schedules=schedules,
            outbox=containers.outbox,
            dispatch=ServiceBusDispatchQueue(client),
            chat=containers.chat,
            policy=policy,
            members=containers.members,
            # sim の担当は模擬（Cosmos DB）、live の担当は本物の GitHub に書く
            github=RoutingGitHubWriter(scopes, containers.github, live.writer if live else None),
            github_scopes=scopes,
            github_reader=live.reader if live else None,
            workplace_readers=workplace_readers_by_project(assignments, containers.workplace),
        )
        serve_forever(client, deps, run_max_seconds=run_max_seconds)


if __name__ == "__main__":
    main()
