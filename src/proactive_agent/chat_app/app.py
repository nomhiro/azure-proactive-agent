"""チャットアプリ（設計書 17章、単位 b）。メンバーが、エージェントと同じチャネルで話す。

- サインインは Container Apps 組み込みの認証（Easy Auth、Entra ID）に任せる。要求はアプリに届く前に
  認証され、プラットフォームが `X-MS-CLIENT-PRINCIPAL` を足す。外部の要求はこの見出しを
  付けられない（Learn: Container Apps の認証「Access user claims in application code」）。
- 書き込む人（author.id、InboxEvent.actor_id）は、この見出しの `oid` だけから決める。
  リクエストの本文やフォームの値は信用しない。
- メンバーの書き込みは、`chat` に書いてから inbox に `member_message` を送る。メッセージ ID は
  呼び出し側が決める（`cm-<uuid>`）ので、同じ ID の再送は二重にならない。
  新しいスレッドの key も ID から決める。
- 承認カードの承認と却下は、inbox に `approval_result` を送るだけにする（M5 の単位 B）。
  `actor_id` はこの見出しの `oid` だけから決める。ロールはここでは見ない（確かめるのは worker）。
  イベント ID は呼び出し側が決める（`ap-<uuid>`）ので、同じクリックの再送は同じ ID で届く。
- 起こし方はプロジェクトごと（schedules.yaml の `chat_wake`、M8）。既定の all は上のとおり、
  メンバーの書き込みをすべて `member_message` にする。mention は、エージェントあて
  （本文に `@agent`、エージェントが始めたスレッドへの返事、エージェントの書き込みのすぐ後の返事）
  だけを `member_message` にし、
  それ以外は送り元 chat の CloudEvent にして events キューに送る（Triage が wake、record、
  ignore を決める）。
- `/sim/...` は模擬の職場の job だけの入口（設計書 21.16）。サインインした人ではなく、組み込みの
  認証が付ける `X-MS-CLIENT-PRINCIPAL-ID` が設定した job の ID と一致するときだけ受ける。
  書き込みと承認は、模擬の職場のプロジェクト（`sim`）の、登録済みのペルソナ（members）として行う。
  承認の検査は人と同じ（worker が actor_id のロールを見る）。
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
import uuid
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, ValidationError

from proactive_agent.approvals import (
    Decision,
    MemberReader,
    Suspension,
    SuspensionReader,
    mask_actor,
)
from proactive_agent.chat import (
    Author,
    ChatMessage,
    ChatThread,
    thread_id_for,
)
from proactive_agent.chat_app.cards import ApprovalView, approval_view
from proactive_agent.events import InboxEvent
from proactive_agent.gateway import CHAT_MESSAGE_TYPE, CHAT_SOURCE, GatewayEvent
from proactive_agent.schedules import ChatWake
from proactive_agent.sim_auth import check_sim_writer

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
MESSAGE_ID_PATTERN = re.compile(
    r"^cm-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
EVENT_ID_PATTERN = re.compile(r"^ap-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
TEXT_MAX_CHARS = 4000
THREADS_SHOWN = 15
MESSAGES_SHOWN = 30
SOURCE = "chat"
# 本文の @agent。直前が英数字や @（メールアドレス）、直後が英数字や - （@agent-x）のときは数えない
AGENT_MENTION = re.compile(r"(?<![A-Za-z0-9_@])@agent(?![A-Za-z0-9_-])", re.IGNORECASE)
# 模擬のペルソナの ID。人のメンバーの ID は Entra の oid（UUID）なので、接頭辞で分ける
PERSONA_ID_PATTERN = re.compile(r"^persona-[a-z0-9][a-z0-9-]{0,56}$")

# Easy Auth は Entra のクレームを既定の対応づけで別名にすることがある（Learn: 同じページ）。
OID_CLAIMS = ("http://schemas.microsoft.com/identity/claims/objectidentifier", "oid")
NAME_CLAIM = "name"  # 表示名。X-MS-CLIENT-PRINCIPAL-NAME はメールか UPN なので使わない


class ChatStore(Protocol):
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
    ) -> bool: ...

    def get_message(self, project_id: str, message_id: str) -> ChatMessage | None: ...

    def get_thread(self, project_id: str, thread_id: str) -> ChatThread | None: ...

    def recent_threads(self, project_id: str | None, limit: int) -> list[ChatThread]: ...

    def recent_messages(self, project_id: str, thread_id: str, limit: int) -> list[ChatMessage]: ...


class InboxSender(Protocol):
    def send(self, event: InboxEvent) -> None: ...


class EventSender(Protocol):
    """events キューへの送信（ingest と同じ ServiceBusEventSender）。"""

    def send(self, event: GatewayEvent) -> None: ...


@dataclass(frozen=True)
class Member:
    """サインインしている人。プラットフォームが付けた見出しだけから作る。"""

    id: str  # Entra のオブジェクト ID（oid）
    name: str

    @property
    def author(self) -> Author:
        return Author(kind="member", id=self.id, name=self.name)


def member_from_headers(headers: Mapping[str, str]) -> Member | None:
    """`X-MS-CLIENT-PRINCIPAL`（Base64 の JSON）から oid と表示名を取る。読めなければ None。"""
    raw = headers.get("x-ms-client-principal")
    if not raw:
        return None
    try:
        claims = json.loads(base64.b64decode(raw, validate=True))["claims"]
        values = {c["typ"]: c["val"] for c in reversed(claims)}  # 先に出たクレームを優先する
        oid = next(values[t] for t in OID_CLAIMS if t in values)
        uuid.UUID(oid)  # ID の形でないものは、アプリの外へ出さない
    except (binascii.Error, ValueError, KeyError, TypeError, StopIteration):
        return None
    name = " ".join(str(values.get(NAME_CLAIM, "")).split())[:60]
    return Member(id=oid, name=name or f"member-{oid[:8]}")


class PostMessage(BaseModel):
    """JSON の口の本文。author や actor は受け取らない（書いてあっても無視する）。"""

    message_id: str
    text: str
    thread_id: str | None = None  # 省くと新しいスレッド


class DecideApproval(BaseModel):
    """承認の口の本文。actor は受け取らない（書いてあっても無視する）。"""

    event_id: str
    suspension_id: str = Field(max_length=100)
    call_id: str = Field(max_length=100)
    decision: Decision


class SimPostMessage(PostMessage):
    persona_id: str = Field(max_length=64)  # 書くペルソナ。プロジェクトのメンバーに登録済みのもの


class SimDecideApproval(DecideApproval):
    persona_id: str = Field(max_length=64)  # 承認か却下を押すペルソナ


@dataclass(frozen=True)
class Posted:
    project_id: str
    thread_id: str
    message_id: str
    created: bool  # このリクエストが chat に新しく書いた（False なら再送）


class ChatService:
    """メンバーの書き込み。chat に書き、inbox か events に送る。HTTP を知らない。"""

    def __init__(
        self,
        chat: ChatStore,
        suspensions: SuspensionReader,
        inbox: InboxSender,
        projects: Mapping[str, str],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        *,
        events: EventSender | None = None,
        chat_wake: Mapping[str, ChatWake] | None = None,
        members: MemberReader | None = None,
        sim_projects: Collection[str] = (),
    ) -> None:
        self.chat = chat
        self._suspensions = suspensions
        self._inbox = inbox
        self.projects = dict(projects)  # project_id -> tenant_id
        self._clock = clock
        self._events = events
        self._chat_wake = dict(chat_wake or {})  # 書いていないプロジェクトは all
        self._members = members
        self.sim_projects = frozenset(sim_projects)
        # 設定の誤りは、起動で落とす（書き込みの途中で気づかない）
        if "mention" in self._chat_wake.values() and events is None:
            raise ValueError("chat_wake: mention のプロジェクトには、events への送信が要る")
        if self.sim_projects and members is None:
            raise ValueError("sim のプロジェクトには、members の読み出しが要る")
        if self.sim_projects - self.projects.keys():
            raise ValueError("sim のプロジェクトがプロジェクトの一覧にない")

    def post(
        self, member: Member, project_id: str, message_id: str, text: str, thread_id: str | None
    ) -> Posted:
        if project_id not in self.projects:
            raise HTTPException(404, f"プロジェクト {project_id!r} はない")
        if not MESSAGE_ID_PATTERN.fullmatch(message_id):
            raise HTTPException(422, "message_id は cm-<uuid> の形にする")
        text = text.strip()
        if not text or len(text) > TEXT_MAX_CHARS:
            raise HTTPException(422, f"本文は 1 から {TEXT_MAX_CHARS} 文字")
        if thread_id is None:
            # 新しいスレッド。key は message_id から決める（再送しても同じスレッドになる）。
            key = f"m-{uuid.UUID(message_id[3:]).hex[:16]}"
        else:
            thread = self.chat.get_thread(project_id, thread_id)
            if thread is None:
                raise HTTPException(404, "そのスレッドはない")
            key = thread.key
        created = self.chat.add_message(
            project_id,
            key,
            message_id=message_id,
            author=member.author,
            text=text,
            at=self._clock(),
        )
        # 再送でも inbox への送信までやり直す（前回は chat に書いたあと、送る前に落ちたかも）。
        # 送るのは chat に保存された内容。作り直した本文や、別の人の書き込みを送らない。
        stored = self.chat.get_message(project_id, message_id)
        if (
            stored is None
            or stored.author.id != member.id
            or stored.thread_id != thread_id_for(project_id, key)
        ):
            raise HTTPException(409, "その message_id は別の書き込みですでに使われている")
        try:
            self._deliver(member, project_id, key, stored)
        except Exception:
            log.exception("送れなかった project=%s message=%s", project_id, message_id)
            raise HTTPException(
                503, "inbox か events に送れなかった。同じ message_id でもう一度送れる"
            ) from None
        return Posted(project_id, stored.thread_id, message_id, created)

    def _deliver(self, member: Member, project_id: str, key: str, stored: ChatMessage) -> None:
        """起こす書き込みは inbox へ。そうでないものは chat のイベントとして events へ。"""
        if self._wakes_agent(project_id, stored):
            self._send_to_inbox(member, project_id, key, stored)
            return
        assert self._events is not None  # mention のプロジェクトは、起動で events を要求している
        self._events.send(
            GatewayEvent(
                source=CHAT_SOURCE,
                id=stored.id,
                type=CHAT_MESSAGE_TYPE,
                subject=f"{project_id}/{key}",
                time=stored.created_at,
                data={
                    "project_id": project_id,
                    "thread_key": key,
                    "thread_id": stored.thread_id,
                    "message_id": stored.id,
                    "author": {"kind": "member", "id": member.id, "name": member.name},
                    "text": stored.text,
                },
            )
        )

    def _wakes_agent(self, project_id: str, stored: ChatMessage) -> bool:
        if self._chat_wake.get(project_id, "all") == "all":
            return True
        if AGENT_MENTION.search(stored.text):
            return True
        thread = self.chat.get_thread(project_id, stored.thread_id)
        if thread is not None and thread.created_by.kind == "agent":
            return True
        # 人が始めたスレッドでも、エージェントの書き込みのすぐ後の返事は、エージェントへの返事
        # とみなす（返事に @agent を付けないのが普通なので）。
        recent = self.chat.recent_messages(project_id, stored.thread_id, 2)
        before = [m for m in recent if m.id != stored.id]
        return bool(before) and before[-1].author.kind == "agent"

    def _send_to_inbox(
        self, member: Member, project_id: str, key: str, stored: ChatMessage
    ) -> None:
        self._inbox.send(
            InboxEvent(
                event_id=stored.id,
                tenant_id=self.projects[project_id],
                project_id=project_id,
                kind="member_message",
                actor_id=member.id,
                source=SOURCE,
                received_at=stored.created_at,
                text=stored.text,
                thread_key=key,
            )
        )

    def decide(
        self,
        member: Member,
        project_id: str,
        event_id: str,
        suspension_id: str,
        call_id: str,
        decision: Decision,
    ) -> InboxEvent:
        """承認か却下を inbox に送る。ロールは見ない（関所は worker）。

        Suspension と call がこのプロジェクトにあることだけ確かめる。決まったあとの call でも
        送る（再送と二度押しを止めるのは worker。ここで止めると、送ったかどうかが見えなくなる）。
        """
        if project_id not in self.projects:
            raise HTTPException(404, f"プロジェクト {project_id!r} はない")
        if not EVENT_ID_PATTERN.fullmatch(event_id):
            raise HTTPException(422, "event_id は ap-<uuid> の形にする")
        suspension = self._suspension(project_id, suspension_id)
        if suspension is None or suspension.call(call_id) is None:
            raise HTTPException(404, "その承認待ちはない")
        event = InboxEvent(
            event_id=event_id,
            tenant_id=suspension.tenant_id,
            project_id=project_id,
            kind="approval_result",
            actor_id=member.id,
            source=SOURCE,
            received_at=self._clock(),
            suspension_id=suspension_id,
            call_id=call_id,
            decision=decision,
        )
        try:
            self._inbox.send(event)
        except Exception:
            log.exception("inbox に送れなかった project=%s event=%s", project_id, event_id)
            raise HTTPException(
                503, "inbox に送れなかった。同じ event_id でもう一度送れる"
            ) from None
        log.info(
            "承認を送った: %s event=%s suspension=%s call=%s actor=%s",
            decision,
            event_id,
            suspension_id,
            call_id,
            mask_actor(member.id),
        )
        return event

    def sim_persona(self, project_id: str, persona_id: str) -> Member:
        """模擬の job が名乗るペルソナ。模擬の職場のプロジェクトの、登録済みのメンバーだけ。

        どれに当たらなくても同じ 403 にする（プロジェクトやペルソナの有無を教えない）。
        """
        registered = (
            self._members.get(project_id, persona_id)
            if self._members is not None
            and project_id in self.sim_projects
            and PERSONA_ID_PATTERN.fullmatch(persona_id)
            else None
        )
        if registered is None:
            raise HTTPException(403, "この要求は受け付けない")
        return Member(registered.id, " ".join(registered.name.split())[:60] or persona_id)

    def _suspension(self, project_id: str, suspension_id: str) -> Suspension | None:
        try:
            return self._suspensions.get_suspension(project_id, suspension_id)
        except ValidationError:
            return None  # 同じパーティションにある、Suspension でない行（メッセージ、受領証）の ID

    def approval_views(
        self, member: Member, project_id: str, threads: list[tuple[ChatThread, list[ChatMessage]]]
    ) -> dict[str, ApprovalView]:
        """承認カードのメッセージごとの表示。メッセージ ID から引く。Suspension は 1 回だけ読む。"""
        now = self._clock()
        read: dict[str, Suspension | None] = {}
        views: dict[str, ApprovalView] = {}
        for _, messages in threads:
            for m in messages:
                if m.approval is None:
                    continue
                sid = m.approval.suspension_id
                if sid not in read:
                    try:
                        read[sid] = self._suspension(project_id, sid)
                    except Exception:
                        # 読めなくても、チャットは見せる。カードは「状態を読めない」でボタンなし
                        log.exception("Suspension を読めなかった project=%s id=%s", project_id, sid)
                        read[sid] = None
                views[m.id] = approval_view(m.approval, read[sid], member.id, now)
        return views

    def channel(self, project_id: str) -> list[tuple[ChatThread, list[ChatMessage]]]:
        if project_id not in self.projects:
            raise HTTPException(404, f"プロジェクト {project_id!r} はない")
        return [
            (t, self.chat.recent_messages(project_id, t.id, MESSAGES_SHOWN))
            for t in self.chat.recent_threads(project_id, THREADS_SHOWN)
        ]


def _message_json(
    m: ChatMessage, member: Member, approval: ApprovalView | None
) -> dict[str, object]:
    # 他のメンバーのオブジェクト ID は返さない。自分の書き込みかどうかだけ返す。
    return {
        "id": m.id,
        "kind": m.author.kind,
        "name": m.author.name,
        "mine": m.author.kind == "member" and m.author.id == member.id,
        "text": m.text,
        "created_at": m.created_at.isoformat(),
        "approval": approval.model_dump(mode="json") if approval else None,
    }


def create_app(service: ChatService, sim_writer_id: str | None = None) -> FastAPI:
    app = FastAPI(title="proactive-agent chat", docs_url=None, redoc_url=None, openapi_url=None)
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    @app.middleware("http")
    async def guard(request: Request, call_next):
        # 別のサイトのページから POST を呼ばれないようにする（サインインの Cookie が付くため）。
        origin = request.headers.get("origin")
        if (
            request.method == "POST"
            and origin
            and urlparse(origin).netloc != request.headers.get("host")
        ):
            return JSONResponse({"error": "別のオリジンからの POST は受けない"}, status_code=403)
        if request.url.path == "/sim" or request.url.path.startswith("/sim/"):
            # 模擬の job の入口。人のサインインは見ない。主体の検査は sim_router の依存が必ず行う
            request.state.member = None
        else:
            if check_sim_writer(request.headers, sim_writer_id) == "ok":
                # 模擬の job の ID は、人の画面と API には入れない（入れるのは /sim/... だけ）
                return JSONResponse({"error": "この主体は人の画面を使えない"}, status_code=403)
            member = member_from_headers(request.headers)
            if member is None:
                # 認証はプラットフォームが先に済ませる。ここに来るのは設定の誤りか、通らない経路。
                return JSONResponse({"error": "サインインした人の情報がない"}, status_code=401)
            request.state.member = member
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
            "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        return response

    def member_of(request: Request) -> Member:
        return request.state.member

    # ---- 画面 ----

    @app.get("/")
    def index(request: Request):
        return templates.TemplateResponse(
            request,
            "projects.html",
            {"projects": sorted(service.projects), "me": member_of(request)},
        )

    @app.get("/p/{project_id}")
    def channel_page(request: Request, project_id: str):
        member = member_of(request)
        threads = service.channel(project_id)
        return templates.TemplateResponse(
            request,
            "channel.html",
            {
                "project": project_id,
                "threads": threads,
                "approvals": service.approval_views(member, project_id, threads),
                "me": member,
                "new_id": lambda: f"cm-{uuid.uuid4()}",
            },
        )

    @app.post("/p/{project_id}/threads")
    def new_thread(
        request: Request, project_id: str, message_id: str = Form(...), text: str = Form(...)
    ):
        posted = service.post(member_of(request), project_id, message_id, text, None)
        return RedirectResponse(f"/p/{project_id}#t-{posted.thread_id}", status_code=303)

    @app.post("/p/{project_id}/threads/{thread_id}/reply")
    def reply(
        request: Request,
        project_id: str,
        thread_id: str,
        message_id: str = Form(...),
        text: str = Form(...),
    ):
        posted = service.post(member_of(request), project_id, message_id, text, thread_id)
        return RedirectResponse(f"/p/{project_id}#t-{posted.thread_id}", status_code=303)

    # ---- JSON（画面の自動更新と、スクリプトから） ----

    @app.get("/api/me")
    def api_me(request: Request):
        member = member_of(request)
        return {"id": member.id, "name": member.name}

    @app.get("/api/projects")
    def api_projects():
        return sorted(service.projects)

    def channel_json(member: Member, project_id: str) -> list[dict[str, object]]:
        threads = service.channel(project_id)
        approvals = service.approval_views(member, project_id, threads)
        return [
            {
                "id": thread.id,
                "key": thread.key,
                "title": thread.title,
                "last_message_at": thread.last_message_at.isoformat(),
                "messages": [_message_json(m, member, approvals.get(m.id)) for m in messages],
            }
            for thread, messages in threads
        ]

    @app.get("/api/projects/{project_id}/channel")
    def api_channel(request: Request, project_id: str):
        return channel_json(member_of(request), project_id)

    @app.post("/api/projects/{project_id}/messages")
    def api_post(request: Request, project_id: str, body: PostMessage):
        posted = service.post(
            member_of(request), project_id, body.message_id, body.text, body.thread_id
        )
        return {
            "thread_id": posted.thread_id,
            "message_id": posted.message_id,
            "created": posted.created,
        }

    @app.post("/api/projects/{project_id}/approvals")
    def api_decide(request: Request, project_id: str, body: DecideApproval):
        event = service.decide(
            member_of(request),
            project_id,
            body.event_id,
            body.suspension_id,
            body.call_id,
            body.decision,
        )
        return {
            "event_id": event.event_id,
            "suspension_id": event.suspension_id,
            "call_id": event.call_id,
            "decision": event.decision,
        }

    # ---- 模擬の職場の job（設計書 21.16）。人の入口とは別の認証で、プロジェクトとペルソナを絞る

    def require_sim_writer(request: Request) -> None:
        # 見出しがない要求も 403（21.16 の 2。「それ以外は 403」）。401 は人の入口だけが返す
        if check_sim_writer(request.headers, sim_writer_id) != "ok":
            raise HTTPException(403, "この主体は受け付けない")

    sim_router = APIRouter(prefix="/sim", dependencies=[Depends(require_sim_writer)])

    @sim_router.post("/projects/{project_id}/messages")
    def sim_post(project_id: str, body: SimPostMessage):
        persona = service.sim_persona(project_id, body.persona_id)
        posted = service.post(persona, project_id, body.message_id, body.text, body.thread_id)
        return {
            "thread_id": posted.thread_id,
            "message_id": posted.message_id,
            "created": posted.created,
        }

    @sim_router.post("/projects/{project_id}/approvals")
    def sim_decide(project_id: str, body: SimDecideApproval):
        persona = service.sim_persona(project_id, body.persona_id)
        event = service.decide(
            persona, project_id, body.event_id, body.suspension_id, body.call_id, body.decision
        )
        return {
            "event_id": event.event_id,
            "suspension_id": event.suspension_id,
            "call_id": event.call_id,
            "decision": event.decision,
        }

    @sim_router.get("/projects/{project_id}/channel")
    def sim_channel(project_id: str, persona_id: str):
        return channel_json(service.sim_persona(project_id, persona_id), project_id)

    app.include_router(sim_router)

    return app
