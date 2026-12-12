import base64
import json
import uuid

import pytest
from fastapi.testclient import TestClient

from fakes import NOW
from fakes_outbox import FakeChat, FakeOutbox
from proactive_agent.chat import AGENT_AUTHOR, thread_id_for
from proactive_agent.chat_app.app import ChatService, create_app, member_from_headers
from proactive_agent.chat_app.server import known_projects
from proactive_agent.events import InboxEvent

OID = "11111111-2222-3333-4444-555555555555"
OTHER_OID = "99999999-8888-7777-6666-555555555555"
PROJECT = "checkout-demo"
OID_CLAIM = "http://schemas.microsoft.com/identity/claims/objectidentifier"


def principal(
    oid: str = OID, name: str | None = "山田 太郎", style: str = "long"
) -> dict[str, str]:
    """Easy Auth が付ける見出し。claims は Base64 の JSON。"""
    claims = [{"typ": OID_CLAIM if style == "long" else "oid", "val": oid}]
    claims.append({"typ": "preferred_username", "val": "someone@example.invalid"})
    if name is not None:
        claims.append({"typ": "name", "val": name})
    body = {"auth_typ": "aad", "name_typ": "name", "role_typ": "roles", "claims": claims}
    return {"X-MS-CLIENT-PRINCIPAL": base64.b64encode(json.dumps(body).encode()).decode()}


class FakeInbox:
    def __init__(self) -> None:
        self.sent: list[InboxEvent] = []
        self.fail_next = 0

    def send(self, event: InboxEvent) -> None:
        if self.fail_next:
            self.fail_next -= 1
            raise RuntimeError("Service Bus に届かない")
        self.sent.append(event)


class World:
    def __init__(self) -> None:
        self.chat = FakeChat()
        self.outbox = FakeOutbox()
        self.inbox = FakeInbox()
        self.service = ChatService(
            self.chat,
            self.outbox,
            self.inbox,
            {PROJECT: "contoso", "verify-m4": "contoso"},
            lambda: NOW,
        )
        self.client = TestClient(create_app(self.service), base_url="https://chat.example.test")

    def post(self, body: dict, headers: dict[str, str] | None = None, project: str = PROJECT):
        return self.client.post(
            f"/api/projects/{project}/messages",
            json=body,
            headers=principal() if headers is None else headers,
        )

    def get(self, path: str, headers: dict[str, str] | None = None):
        return self.client.get(path, headers=principal() if headers is None else headers)

    def agent_says(self, key: str, text: str, message_id: str = "run1-01") -> None:
        self.chat.add_message(
            PROJECT, key, message_id=message_id, author=AGENT_AUTHOR, text=text, at=NOW
        )


@pytest.fixture
def world() -> World:
    return World()


def new_id() -> str:
    return f"cm-{uuid.uuid4()}"


# ---- 書き込む人は、プラットフォームの見出しだけから決まる ----


def test_author_and_actor_come_from_the_principal_not_the_body(world: World):
    message_id = new_id()
    forged = {
        "message_id": message_id,
        "text": "こんにちは",
        "author": {"kind": "agent", "id": "agent", "name": "agent"},
        "actor_id": OTHER_OID,
        "author_id": OTHER_OID,
    }
    response = world.post(forged)
    assert response.status_code == 200
    stored = world.chat.messages[(PROJECT, message_id)]
    assert stored.author.kind == "member"
    assert stored.author.id == OID
    assert stored.author.name == "山田 太郎"
    (event,) = world.inbox.sent
    assert event.actor_id == OID
    assert event.kind == "member_message"
    assert event.source == "chat"


def test_form_fields_cannot_set_the_author_either(world: World):
    message_id = new_id()
    response = world.client.post(
        f"/p/{PROJECT}/threads",
        data={"message_id": message_id, "text": "フォームから", "actor_id": OTHER_OID},
        headers=principal(),
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert world.chat.messages[(PROJECT, message_id)].author.id == OID
    assert world.inbox.sent[0].actor_id == OID


@pytest.mark.parametrize("style", ["long", "short"])
def test_oid_is_read_from_either_claim_name(style: str):
    member = member_from_headers({k.lower(): v for k, v in principal(style=style).items()})
    assert member is not None and member.id == OID


def test_the_display_name_never_falls_back_to_the_upn():
    member = member_from_headers({k.lower(): v for k, v in principal(name=None).items()})
    assert member is not None
    assert member.name == f"member-{OID[:8]}"  # preferred_username（メール）は使わない


def test_the_other_principal_headers_are_not_the_source_of_identity(world: World):
    headers = principal() | {
        "X-MS-CLIENT-PRINCIPAL-ID": OTHER_OID,
        "X-MS-CLIENT-PRINCIPAL-NAME": "x",
    }
    world.post({"message_id": new_id(), "text": "a"}, headers)
    assert world.inbox.sent[0].actor_id == OID


# ---- 認証されていないものは断る ----


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-MS-CLIENT-PRINCIPAL": "not-base64!!"},
        {"X-MS-CLIENT-PRINCIPAL": base64.b64encode(b"{}").decode()},
        principal(oid="not-a-guid"),
    ],
    ids=["none", "not-base64", "no-claims", "oid-not-a-guid"],
)
def test_missing_or_broken_principal_is_refused_and_nothing_is_written(world: World, headers):
    for path in ("/", f"/p/{PROJECT}", "/api/me", "/api/projects"):
        assert world.get(path, headers).status_code == 401
    response = world.post({"message_id": new_id(), "text": "x"}, headers)
    assert response.status_code == 401
    assert world.chat.messages == {} and world.inbox.sent == []


# ---- 再送は二重にならない ----


def test_retry_with_the_same_message_id_writes_one_message_and_resends_to_inbox(world: World):
    message_id = new_id()
    first = world.post({"message_id": message_id, "text": "同じ"}).json()
    second = world.post({"message_id": message_id, "text": "同じ"}).json()
    assert first["created"] is True and second["created"] is False
    assert first["thread_id"] == second["thread_id"]
    assert len(world.chat.messages) == 1 and len(world.chat.threads) == 1
    # inbox へは同じ event_id で届く。重複は inbox の重複検出と worker の受領証が止める（単位 a）。
    assert [e.event_id for e in world.inbox.sent] == [message_id, message_id]


def test_a_retry_after_the_inbox_send_failed_delivers_the_stored_message(world: World):
    message_id = new_id()
    world.inbox.fail_next = 1
    failed = world.post({"message_id": message_id, "text": "最初の本文"})
    assert failed.status_code == 503
    assert len(world.chat.messages) == 1 and world.inbox.sent == []
    # 本文を変えて再送しても、保存してある本文を送る
    retry = world.post({"message_id": message_id, "text": "書き換えた本文"})
    assert retry.status_code == 200
    assert world.inbox.sent[0].text == "最初の本文"
    assert len(world.chat.messages) == 1


def test_a_new_thread_key_comes_from_the_message_id(world: World):
    message_id = new_id()
    world.post({"message_id": message_id, "text": "a"})
    world.post({"message_id": message_id, "text": "a"})
    (thread,) = world.chat.threads.values()
    assert thread.key == f"m-{uuid.UUID(message_id[3:]).hex[:16]}"
    assert world.inbox.sent[0].thread_key == thread.key


def test_a_message_id_used_by_someone_else_is_a_conflict(world: World):
    message_id = new_id()
    world.post({"message_id": message_id, "text": "a"})
    response = world.post({"message_id": message_id, "text": "a"}, principal(oid=OTHER_OID))
    assert response.status_code == 409
    assert len(world.inbox.sent) == 1


# ---- 返信は同じスレッドへ ----


def test_reply_goes_to_the_existing_thread_with_its_key(world: World):
    world.agent_says("ci-checkout-web-main", "main の CI が落ちた")
    thread_id = thread_id_for(PROJECT, "ci-checkout-web-main")
    message_id = new_id()
    response = world.post({"message_id": message_id, "text": "見ます", "thread_id": thread_id})
    assert response.status_code == 200
    assert world.chat.messages[(PROJECT, message_id)].thread_id == thread_id
    (event,) = world.inbox.sent
    assert event.thread_key == "ci-checkout-web-main"
    assert len(world.chat.threads) == 1


@pytest.mark.parametrize(
    ("body", "project", "status"),
    [
        ({"message_id": "cm-nope", "text": "a"}, PROJECT, 422),
        ({"message_id": "nope", "text": "a"}, PROJECT, 422),
        ({"message_id": f"cm-{uuid.uuid4()}", "text": "   "}, PROJECT, 422),
        ({"message_id": f"cm-{uuid.uuid4()}", "text": "x" * 4001}, PROJECT, 422),
        ({"message_id": f"cm-{uuid.uuid4()}", "text": "a", "thread_id": "th-none"}, PROJECT, 404),
        ({"message_id": f"cm-{uuid.uuid4()}", "text": "a"}, "no-such-project", 404),
    ],
)
def test_bad_requests_are_refused_without_writing(world: World, body, project, status):
    assert world.post(body, project=project).status_code == status
    assert world.chat.messages == {} and world.inbox.sent == []


# ---- 画面 ----


def test_agent_and_member_text_is_escaped_in_the_page(world: World):
    world.agent_says("x", "<script>alert('agent')</script>")
    evil = principal(name="<img src=x onerror=alert(1)>")
    thread_id = thread_id_for(PROJECT, "x")
    world.post({"message_id": new_id(), "text": "<b>太字</b>", "thread_id": thread_id}, evil)
    page = world.get(f"/p/{PROJECT}", evil).text
    assert "<script>alert" not in page and "<img src=x" not in page and "<b>太字" not in page
    assert "&lt;script&gt;alert(&#39;agent&#39;)&lt;/script&gt;" in page
    assert "&lt;img src=x onerror=alert(1)&gt;" in page


def test_the_page_marks_agent_and_member_messages_and_my_own(world: World):
    world.agent_says("x", "通知")
    world.post({"message_id": new_id(), "text": "返事", "thread_id": thread_id_for(PROJECT, "x")})
    page = world.get(f"/p/{PROJECT}").text
    assert 'class="msg agent"' in page
    assert 'class="msg member mine"' in page
    other = world.get(f"/p/{PROJECT}", principal(oid=OTHER_OID)).text
    assert 'class="msg member"' in other and 'class="msg member mine"' not in other


def test_forms_get_a_fresh_message_id_per_render(world: World):
    pages = [world.get(f"/p/{PROJECT}").text for _ in range(2)]
    ids = [p.split('name="message_id" value="')[1].split('"')[0] for p in pages]
    assert ids[0] != ids[1] and all(i.startswith("cm-") for i in ids)


def test_project_list_shows_the_known_projects(world: World):
    page = world.get("/").text
    assert f'href="/p/{PROJECT}"' in page and 'href="/p/verify-m4"' in page


def test_channel_json_is_newest_first_and_hides_member_ids(world: World):
    world.agent_says("old", "古い")
    world.post({"message_id": new_id(), "text": "新しい"}, principal(oid=OTHER_OID, name="別の人"))
    threads = world.get(f"/api/projects/{PROJECT}/channel").json()
    assert {t["title"] for t in threads} == {"古い", "新しい"}
    body = json.dumps(threads)
    assert OTHER_OID not in body and OID not in body
    (member_message,) = [m for t in threads for m in t["messages"] if m["kind"] == "member"]
    assert member_message["mine"] is False and member_message["name"] == "別の人"


# ---- 別のサイトからの POST ----


def test_cross_origin_post_is_refused_and_same_origin_is_accepted(world: World):
    own = world.client.post(
        f"/p/{PROJECT}/threads",
        data={"message_id": new_id(), "text": "a"},
        headers=principal() | {"Origin": "https://chat.example.test"},
        follow_redirects=False,
    )
    assert own.status_code == 303
    evil = world.client.post(
        f"/p/{PROJECT}/threads",
        data={"message_id": new_id(), "text": "b"},
        headers=principal() | {"Origin": "https://evil.example"},
    )
    assert evil.status_code == 403
    assert len(world.chat.messages) == 1


def test_responses_carry_a_strict_content_security_policy(world: World):
    csp = world.get("/").headers["content-security-policy"]
    assert "default-src 'none'" in csp and "script-src 'self'" in csp
    assert "'unsafe-inline'" not in csp


# ---- プロジェクトの一覧 ----


def test_known_projects_come_from_the_worker_config():
    projects = known_projects()
    assert projects["checkout-demo"] == "contoso"
    assert projects["verify-m4"] == "contoso"
