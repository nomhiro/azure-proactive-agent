"""運用コンソール（ローカル専用、設計書 11章）。

イベント送信と、判断のタイムライン。ブラウザーから操作する画面（HTML）と、同じ操作の JSON の
口（/api）を持つ。送るときは Key Vault の秘密で署名して、Ingest の公開 URL に POST する。
これは GitHub が webhook を送るのと同じ経路で、Ingest の署名検証を実際に通る。

Entra ID のサインインと Azure へのデプロイは M2 に入れていない。127.0.0.1 だけで待ち受け、
操作する人の az login の権限で Key Vault と Cosmos DB を読む。

承認待ち（M5）の一覧と、承認・却下のボタンも持つ。押すと、az login の本人の oid を actor_id にして
approval_result を inbox に送るだけで、ロールはここでは見ない。確かめるのは worker の関所
（gate.py）で、チャットアプリからの承認と同じ経路を通る（設計書 4.7、18章）。

ルールの画面（M6、console/rules.py）も持つ。有効な版、案と影の評価を見せ、影の評価、有効化、
切り戻しは rule_admin の関数を呼ぶ（設計書 4.2、19章）。
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from urllib.parse import urlparse

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from proactive_agent.approvals import Decision, Suspension
from proactive_agent.chat import ChatMessage, ChatThread
from proactive_agent.console.rules import RuleDesk, rules_router
from proactive_agent.console.samples import BY_KEY, SAMPLES
from proactive_agent.console.timeline import TimelineRow, TimelineSource, build_timeline
from proactive_agent.events import InboxEvent
from proactive_agent.gateway import sign
from proactive_agent.outbox import OutboxMessage
from proactive_agent.store import RunRecord
from proactive_agent.timers import Timer

TEMPLATES = Path(__file__).parent / "templates"


class Poster(Protocol):
    def post(self, url: str, body: bytes, headers: dict[str, str]) -> tuple[int, str]: ...


@dataclass
class Sent:
    """送ったもの。同じものをもう一度送るために、本文を覚えておく。"""

    delivery_id: str
    sample_key: str
    title: str
    kind: str  # send / resend / tampered
    body: bytes
    event_name: str
    status: int
    response: str
    sent_at: datetime


class ApprovalDesk(Protocol):
    """承認待ちを読み、approval_result を inbox に送る口。実体は console/approvals.py。"""

    def waiting(self) -> list[Suspension]: ...

    def get(self, project_id: str, suspension_id: str) -> Suspension | None: ...

    def actor_id(self) -> str:
        """サインインしている本人の ID。呼ぶたびに引く。"""
        ...

    def send(self, event: InboxEvent) -> None: ...


class NoApprovals:
    """承認の口がない（テストや、inbox に送れない環境）。"""

    def waiting(self) -> list[Suspension]:
        return []

    def get(self, project_id: str, suspension_id: str) -> Suspension | None:
        return None

    def actor_id(self) -> str:
        raise RuntimeError("承認の口がない")

    def send(self, event: InboxEvent) -> None:
        raise RuntimeError("承認の口がない")


@dataclass
class Decided:
    """このコンソールが送った承認の結果。どの event_id で送ったかを残す。"""

    event_id: str
    suspension_id: str
    call_id: str
    decision: Decision
    sent_at: datetime


def broken(signature: str) -> str:
    """署名の最後の1文字を変える。"""
    last = signature[-1]
    return signature[:-1] + ("0" if last != "0" else "1")


class Console:
    """送信の状態（このプロセスが送ったもの）と、その操作。"""

    def __init__(
        self,
        ingest_url: str,
        secret: Callable[[], bytes],
        poster: Poster,
        timeline: TimelineSource,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        *,
        approvals: ApprovalDesk | None = None,
        rules: RuleDesk | None = None,
    ) -> None:
        self.ingest_url = ingest_url.rstrip("/")
        self._secret = secret
        self._poster = poster
        self.timeline = timeline
        self._clock = clock
        self.sent: list[Sent] = []
        self.decided: list[Decided] = []
        self._approvals: ApprovalDesk = approvals or NoApprovals()
        self.rules = rules

    def waiting_approvals(self) -> list[Suspension]:
        """承認待ち（古い順）。保存した引数がそのまま見える。"""
        return self._approvals.waiting()

    def decide(
        self, project_id: str, suspension_id: str, call_id: str, decision: Decision
    ) -> InboxEvent:
        """承認か却下を inbox に送る。ロールは見ない（worker の関所が確かめる）。"""
        suspension = self._approvals.get(project_id, suspension_id)
        if suspension is None or suspension.call(call_id) is None:
            raise KeyError(f"{suspension_id}/{call_id}")
        event = InboxEvent(
            event_id=f"ap-{uuid.uuid4()}",
            tenant_id=suspension.tenant_id,
            project_id=project_id,
            kind="approval_result",
            actor_id=self._approvals.actor_id(),
            source="console",
            received_at=self._clock(),
            suspension_id=suspension_id,
            call_id=call_id,
            decision=decision,
        )
        self._approvals.send(event)
        self.decided.append(
            Decided(event.event_id, suspension_id, call_id, decision, self._clock())
        )
        return event

    def send(
        self,
        sample_key: str,
        *,
        tamper: bool = False,
        repo: str | None = None,
        action: str | None = None,
    ) -> Sent:
        """雛形のイベントを送る。repo は担当の選択、action は type を変えるために上書きできる。"""
        sample = BY_KEY[sample_key]
        payload = sample.build(repo or sample.repo)
        if action is not None:
            payload["action"] = action
        body = json.dumps(payload, ensure_ascii=False).encode()
        return self._post(
            uuid.uuid4().hex[:16],
            sample.key,
            sample.title,
            sample.event_name,
            body,
            "tampered" if tamper else "send",
            tamper,
        )

    def resend(self, delivery_id: str) -> Sent:
        """同じ X-GitHub-Delivery と同じ本文を、もう一度送る（GitHub の redelivery と同じ）。"""
        original = next((s for s in self.sent if s.delivery_id == delivery_id), None)
        if original is None:
            raise KeyError(delivery_id)
        return self._post(
            delivery_id,
            original.sample_key,
            original.title,
            original.event_name,
            original.body,
            "resend",
            False,
        )

    def _post(
        self,
        delivery_id: str,
        sample_key: str,
        title: str,
        event_name: str,
        body: bytes,
        kind: str,
        tamper: bool,
    ) -> Sent:
        signature = sign(self._secret(), body)
        headers = {
            "Content-Type": "application/json",
            "X-GitHub-Event": event_name,
            "X-GitHub-Delivery": delivery_id,
            "X-Hub-Signature-256": broken(signature) if tamper else signature,
            "User-Agent": "GitHub-Hookshot/ops-console",
        }
        status, response = self._poster.post(f"{self.ingest_url}/github", body, headers)
        record = Sent(
            delivery_id, sample_key, title, kind, body, event_name, status, response, self._clock()
        )
        self.sent.append(record)
        return record

    def rows(self, limit: int = 30) -> list[TimelineRow]:
        return build_timeline(self.timeline, limit)

    def timers(self) -> list[Timer]:
        """active を次に起きる順に、そのあとに終わったものを新しい順に。"""
        found = self.timeline.all_timers()
        active = sorted(
            (t for t in found if t.status == "active"),
            key=lambda t: (t.armed_due_at is None, t.armed_due_at),
        )
        rest = sorted((t for t in found if t.status != "active"), key=lambda t: t.created_at)
        return active + rest[::-1]

    def recent_runs(self, limit: int = 15) -> list[RunRecord]:
        return self.timeline.recent_runs(limit)

    def outbox(self, limit: int = 20) -> list[OutboxMessage]:
        """配信の状態（status、attempts、last_error）。新しい順。"""
        return self.timeline.recent_outbox(limit)

    def chat(
        self, limit: int = 8, messages: int = 10
    ) -> list[tuple[ChatThread, list[ChatMessage]]]:
        """最近のスレッドと、それぞれの最近のメッセージ（古い順）。"""
        return [
            (t, self.timeline.thread_messages(t.project_id, t.id, messages))
            for t in self.timeline.recent_threads(limit)
        ]


def _public(s: Sent) -> dict[str, object]:
    return {
        "delivery_id": s.delivery_id,
        "sample": s.sample_key,
        "kind": s.kind,
        "status": s.status,
        "response": s.response,
    }


def create_app(console: Console) -> FastAPI:
    app = FastAPI(title="proactive-agent ops console", docs_url=None, redoc_url=None)
    templates = Jinja2Templates(directory=str(TEMPLATES))
    templates.env.filters["fromjson"] = json.loads

    if console.rules is not None:
        app.include_router(rules_router(console.rules, templates))

    @app.middleware("http")
    async def same_origin_only(request: Request, call_next):
        # ブラウザーの別のページから、この画面の POST を呼ばれないようにする。
        origin = request.headers.get("origin")
        if (
            request.method == "POST"
            and origin
            and urlparse(origin).netloc != request.headers.get("host")
        ):
            return JSONResponse({"error": "別のオリジンからの POST は受けない"}, status_code=403)
        return await call_next(request)

    @app.get("/")
    def index(request: Request):
        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "samples": SAMPLES,
                "sent": list(reversed(console.sent)),
                "rows": console.rows(),
                "timers": console.timers(),
                "runs": console.recent_runs(),
                "outbox": console.outbox(),
                "chat": console.chat(),
                "approvals": console.waiting_approvals(),
                "decided": list(reversed(console.decided)),
                "ingest_url": console.ingest_url,
                "has_rules": console.rules is not None,
            },
        )

    @app.post("/send")
    def send_form(sample: str = Form(...), tamper: str = Form("")):
        _known(sample)
        console.send(sample, tamper=bool(tamper))
        return RedirectResponse("/", status_code=303)

    @app.post("/resend")
    def resend_form(delivery_id: str = Form(...)):
        _resend(delivery_id)
        return RedirectResponse("/", status_code=303)

    @app.post("/approve")
    def approve_form(
        project_id: str = Form(...),
        suspension_id: str = Form(...),
        call_id: str = Form(...),
        decision: str = Form(...),
    ):
        _decide(project_id, suspension_id, call_id, decision)
        return RedirectResponse("/", status_code=303)

    @app.get("/api/approvals")
    def api_approvals():
        return [s.model_dump(mode="json") for s in console.waiting_approvals()]

    @app.post("/api/approve")
    def api_approve(payload: dict):
        event = _decide(
            payload.get("project_id", ""),
            payload.get("suspension_id", ""),
            payload.get("call_id", ""),
            payload.get("decision", ""),
        )
        return {"event_id": event.event_id, "decision": event.decision}

    @app.post("/api/send")
    def api_send(payload: dict):
        _known(payload.get("sample", ""))
        return _public(console.send(payload["sample"], tamper=bool(payload.get("tamper"))))

    @app.post("/api/resend")
    def api_resend(payload: dict):
        return _public(_resend(payload.get("delivery_id", "")))

    @app.get("/api/timeline")
    def api_timeline(limit: int = 30):
        return [
            {
                "event_key": r.event_key,
                "type": r.event_type,
                "subject": r.subject,
                "decisions": [d.model_dump(mode="json") for d in r.decisions],
                "runs": [run.model_dump(mode="json") for run in r.runs],
            }
            for r in console.rows(limit)
        ]

    @app.get("/api/timers")
    def api_timers():
        return [t.model_dump(mode="json") for t in console.timers()]

    @app.get("/api/runs")
    def api_runs(limit: int = 15):
        return [r.model_dump(mode="json") for r in console.recent_runs(limit)]

    @app.get("/api/outbox")
    def api_outbox(limit: int = 20):
        return [m.model_dump(mode="json") for m in console.outbox(limit)]

    @app.get("/api/chat")
    def api_chat(limit: int = 8, messages: int = 10):
        return [
            {
                "thread": thread.model_dump(mode="json"),
                "messages": [m.model_dump(mode="json") for m in found],
            }
            for thread, found in console.chat(limit, messages)
        ]

    def _decide(project_id: str, suspension_id: str, call_id: str, decision: str) -> InboxEvent:
        if decision not in ("approve", "reject"):
            raise HTTPException(400, "decision は approve か reject")
        try:
            return console.decide(project_id, suspension_id, call_id, decision)
        except KeyError:
            raise HTTPException(404, f"承認待ち {suspension_id}/{call_id} はない") from None

    def _known(sample: str) -> None:
        if sample not in BY_KEY:
            raise HTTPException(404, f"雛形 {sample!r} はない")

    def _resend(delivery_id: str) -> Sent:
        try:
            return console.resend(delivery_id)
        except KeyError:
            raise HTTPException(
                404, f"{delivery_id} は、このコンソールが送ったものではない"
            ) from None

    return app
