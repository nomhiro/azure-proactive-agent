"""チャットの起こし方の分け方（chat_wake）と、模擬の職場の job の入口 /sim/...（設計書 21.16）。

見るのは外から見えること。mention のプロジェクトでは、エージェントあての書き込みだけが inbox に
届き、ほかは chat のイベントとして events に届く。/sim は、設定した job の ID、模擬の職場の
プロジェクト、登録済みのペルソナの3つがそろったときだけ受け、人のサインインの入口には影響しない。
"""

import uuid
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from fakes import NOW, REPO_ROOT, FakeGitHub, FakeMembers, make_harness
from fakes_outbox import FakeChat, FakeOutbox
from proactive_agent.chat import AGENT_AUTHOR, ApprovalCard, thread_id_for
from proactive_agent.chat_app.app import ChatService, create_app
from proactive_agent.gate import process_approval
from proactive_agent.gateway import GatewayEvent
from proactive_agent.ingest_app import ServiceBusEventSender
from proactive_agent.rules import Assignment
from proactive_agent.schedules import load_schedules
from proactive_agent.sim_auth import PRINCIPAL_ID_HEADER
from proactive_agent.triage_worker import handle_message
from test_chat_app import OID, FakeInbox, new_id, principal
from test_chat_approvals import CALL_ID, SUSPENSION_ID, new_event_id, suspension
from test_triage_worker import FakeReceiver
from test_workplace_store import QueueSender

JOB = "aaaaaaaa-1111-2222-3333-444444444444"
SIM = "k2-door"  # 模擬の職場。mention
QUIET = "quiet"  # mention だが、模擬の職場ではない
ALL = "checkout-demo"  # 既定（all）
LEADER = "persona-leader"
NEWCOMER = "persona-newcomer"
AS_JOB = {PRINCIPAL_ID_HEADER: JOB}


class FakeEvents:
    def __init__(self) -> None:
        self.sent: list[GatewayEvent] = []
        self.fail_next = 0

    def send(self, event: GatewayEvent) -> None:
        if self.fail_next:
            self.fail_next -= 1
            raise RuntimeError("Service Bus に届かない")
        self.sent.append(event)


class SimWorld:
    def __init__(self, sim_writer_id: str | None = JOB, events=None) -> None:
        self.chat = FakeChat()
        self.outbox = FakeOutbox()
        self.inbox = FakeInbox()
        self.events = events or FakeEvents()
        self.members = FakeMembers()
        self.members.put(SIM, LEADER, "leader")
        self.members.put(SIM, NEWCOMER, "member")
        self.members.put(SIM, OID)  # 人のメンバー（部長の役で入る利用者）。UUID の形の ID
        self.members.rows[(SIM, NEWCOMER)] = self.members.rows[(SIM, NEWCOMER)].model_copy(
            update={"name": "  生技の  新人 "}
        )
        self.members.put(QUIET, LEADER, "leader")
        self.members.put(ALL, LEADER, "leader")
        self.service = ChatService(
            self.chat,
            self.outbox,
            self.inbox,
            {SIM: "contoso", QUIET: "contoso", ALL: "contoso"},
            lambda: NOW,
            events=self.events,
            chat_wake={SIM: "mention", QUIET: "mention", ALL: "all"},
            members=self.members,
            sim_projects={SIM},
        )
        self.client = TestClient(
            create_app(self.service, sim_writer_id), base_url="https://chat.example.test"
        )

    def human_post(self, project: str, text: str, thread_id: str | None = None, oid: str = OID):
        body = {"message_id": new_id(), "text": text, "thread_id": thread_id}
        return self.client.post(
            f"/api/projects/{project}/messages", json=body, headers=principal(oid=oid)
        )

    def sim_post(self, project: str, persona: str, text: str, headers=AS_JOB, **fields):
        body = {"persona_id": persona, "message_id": new_id(), "text": text} | fields
        return self.client.post(f"/sim/projects/{project}/messages", json=body, headers=headers)

    def sim_decide(self, project: str, persona: str, headers=AS_JOB, **fields):
        body = {
            "persona_id": persona,
            "event_id": new_event_id(),
            "suspension_id": SUSPENSION_ID,
            "call_id": CALL_ID,
            "decision": "approve",
        } | fields
        return self.client.post(f"/sim/projects/{project}/approvals", json=body, headers=headers)

    def sim_channel(self, project: str, persona: str | None, headers=AS_JOB):
        params = {} if persona is None else {"persona_id": persona}
        return self.client.get(f"/sim/projects/{project}/channel", params=params, headers=headers)

    def agent_starts(self, project: str, key: str, text: str = "おはようございます") -> str:
        self.chat.add_message(
            project, key, message_id=f"run-{key}", author=AGENT_AUTHOR, text=text, at=NOW
        )
        return thread_id_for(project, key)

    def nothing_was_sent(self) -> bool:
        return not (self.chat.messages or self.inbox.sent or self.events.sent)


@pytest.fixture
def world() -> SimWorld:
    return SimWorld()


# ---- 起こし方の分け方 ----


def test_a_plain_message_in_a_mention_project_goes_to_events_as_a_chat_event(world: SimWorld):
    response = world.human_post(SIM, "班長、乾燥は何時からですか")
    assert response.status_code == 200
    assert world.inbox.sent == []
    (event,) = world.events.sent
    message = next(iter(world.chat.messages.values()))
    assert (event.source, event.type, event.id) == (
        "chat",
        "com.contoso.chat.message.posted",
        message.id,
    )
    thread = next(iter(world.chat.threads.values()))
    assert event.data == {
        "project_id": SIM,
        "thread_key": thread.key,
        "thread_id": thread.id,
        "message_id": message.id,
        "author": {"kind": "member", "id": OID, "name": "山田 太郎"},
        "text": "班長、乾燥は何時からですか",
    }
    assert event.time == NOW and event.subject == f"{SIM}/{thread.key}"


@pytest.mark.parametrize(
    "text", ["@agent 見てください", "お願い @Agent", "@agent、これ", "@agentさん"]
)
def test_a_mention_wakes_the_agent_as_a_member_message(world: SimWorld, text: str):
    assert world.human_post(SIM, text).status_code == 200
    (event,) = world.inbox.sent
    assert (event.kind, event.actor_id, event.text) == ("member_message", OID, text)
    assert world.events.sent == []


@pytest.mark.parametrize(
    "text", ["a@agent.example.com", "@agents", "@agent-bot", "x@agent", "agent に聞こう"]
)
def test_text_that_only_looks_like_a_mention_does_not_wake_the_agent(world: SimWorld, text: str):
    world.human_post(SIM, text)
    assert world.inbox.sent == [] and len(world.events.sent) == 1


def test_a_reply_in_a_thread_the_agent_started_wakes_the_agent(world: SimWorld):
    thread_id = world.agent_starts(SIM, "morning-brief")
    assert world.human_post(SIM, "了解です", thread_id).status_code == 200
    (event,) = world.inbox.sent
    assert event.kind == "member_message" and event.thread_key == "morning-brief"
    assert world.events.sent == []


def test_a_reply_right_after_the_agent_in_a_thread_a_person_started_wakes_the_agent(
    world: SimWorld,
):
    first = world.human_post(SIM, "@agent 見て").json()
    key = world.chat.get_thread(SIM, first["thread_id"]).key
    world.chat.add_message(SIM, key, message_id="x", author=AGENT_AUTHOR, text="見ます", at=NOW)
    world.inbox.sent.clear()
    assert world.human_post(SIM, "ありがとう", first["thread_id"]).status_code == 200
    (event,) = world.inbox.sent
    assert event.kind == "member_message" and world.events.sent == []


def test_people_talking_after_the_agent_in_a_thread_a_person_started_are_chat_events(
    world: SimWorld,
):
    first = world.human_post(SIM, "@agent 見て").json()
    key = world.chat.get_thread(SIM, first["thread_id"]).key
    world.chat.add_message(SIM, key, message_id="x", author=AGENT_AUTHOR, text="見ます", at=NOW)
    world.human_post(SIM, "ありがとう", first["thread_id"])
    world.inbox.sent.clear()
    assert world.human_post(SIM, "ところで明日の DR は", first["thread_id"]).status_code == 200
    assert world.inbox.sent == [] and len(world.events.sent) == 1


def test_the_default_wake_is_all_and_behaves_as_before(world: SimWorld):
    assert world.human_post(ALL, "メンションなしの普通の書き込み").status_code == 200
    (event,) = world.inbox.sent
    assert event.kind == "member_message" and event.source == "chat"
    assert world.events.sent == []


def test_the_real_config_keeps_every_existing_project_on_all_and_only_k2_door_is_sim():
    schedules = load_schedules(REPO_ROOT / "config")
    assert {"demo", "checkout-demo", "verify-m4", "verify-m5"} <= set(schedules.tenants)
    assert {p for p, wake in schedules.chat_wake.items() if wake != "all"} == {"k2-door"}
    assert schedules.sim_projects == frozenset({"k2-door"})


def test_a_failed_events_send_is_503_and_a_retry_sends_the_stored_message(world: SimWorld):
    message_id = new_id()
    world.events.fail_next = 1
    body = {"message_id": message_id, "text": "最初の本文"}
    first = world.client.post(f"/api/projects/{SIM}/messages", json=body, headers=principal())
    assert first.status_code == 503 and world.events.sent == []
    retry = world.client.post(
        f"/api/projects/{SIM}/messages",
        json=body | {"text": "書き換えた本文"},
        headers=principal(),
    )
    assert retry.status_code == 200
    assert world.events.sent[0].data["text"] == "最初の本文"
    assert len(world.chat.messages) == 1


def test_a_retry_sends_the_same_chat_event_id_so_that_triage_can_dedupe_it(world: SimWorld):
    body = {"message_id": new_id(), "text": "二度送る"}
    for _ in range(2):
        world.client.post(f"/api/projects/{SIM}/messages", json=body, headers=principal())
    first, second = world.events.sent
    assert first.event_key == second.event_key


def test_a_wrong_service_setup_fails_at_startup_not_on_the_first_message():
    common = (FakeChat(), FakeOutbox(), FakeInbox(), {SIM: "contoso"})
    with pytest.raises(ValueError, match="events"):
        ChatService(*common, chat_wake={SIM: "mention"})
    with pytest.raises(ValueError, match="members"):
        ChatService(*common, sim_projects={SIM})
    with pytest.raises(ValueError, match="一覧"):
        ChatService(*common, members=FakeMembers(), sim_projects={"nowhere"})


def test_what_the_chat_app_emits_lands_in_triage_with_the_thread_and_the_text():
    queue = QueueSender()
    world = SimWorld(events=ServiceBusEventSender(queue))
    assert world.sim_post(SIM, NEWCOMER, "班長、乾燥の起点はどこですか").status_code == 200
    (message,) = queue.messages
    thread = next(iter(world.chat.threads.values()))

    h = make_harness()
    chat_assignment = Assignment(
        assignment_id="a-k2-chat", tenant_id="contoso", project_id=SIM, source="chat"
    )
    deps = replace(
        h.deps,
        config=replace(h.deps.config, assignments=[*h.deps.config.assignments, chat_assignment]),
    )
    receiver = FakeReceiver()
    handle_message(receiver, message, deps)

    assert receiver.settled == {message.message_id: "complete"}
    (sent,) = h.inbox.sent  # FakeModel の既定は wake
    assert (sent.project_id, sent.kind) == (SIM, "source")
    assert f"subject: {SIM}/{thread.key}" in sent.text
    assert "author: 生技の 新人" in sent.text and "body: 班長、乾燥の起点はどこですか" in sent.text


def test_a_chat_event_for_a_project_without_a_chat_assignment_is_ignored_by_triage():
    queue = QueueSender()
    world = SimWorld(events=ServiceBusEventSender(queue))
    world.sim_post(SIM, NEWCOMER, "x")
    h = make_harness()
    # 本物の config の k2-door には chat の担当があるので、ここでは外す
    without_chat = [a for a in h.deps.config.assignments if a.source != "chat"]
    deps = replace(h.deps, config=replace(h.deps.config, assignments=without_chat))
    handle_message(FakeReceiver(), queue.messages[0], deps)
    (decision,) = h.decisions.docs.values()
    assert decision.rule_id == "routing:no-assignment" and h.inbox.sent == []


# ---- /sim の入口: 呼び出した主体 ----


def test_every_sim_endpoint_needs_the_configured_job_principal(world: SimWorld):
    suspension_doc = suspension(project=SIM)
    world.outbox.suspensions[(SIM, suspension_doc.id)] = suspension_doc
    other = {PRINCIPAL_ID_HEADER: "bbbbbbbb-1111-2222-3333-444444444444"}
    # 見出しがない要求も 403（人の入口の 401 とは違う。設計書 21.16 の 2）
    for headers, status in (({}, 403), (other, 403), ({PRINCIPAL_ID_HEADER: "x"}, 403)):
        assert world.sim_post(SIM, LEADER, "こんにちは", headers).status_code == status
        assert world.sim_decide(SIM, LEADER, headers).status_code == status
        assert world.sim_channel(SIM, LEADER, headers).status_code == status
    assert world.nothing_was_sent()


def test_a_signed_in_person_cannot_use_sim_even_as_a_registered_member(world: SimWorld):
    headers = principal() | {PRINCIPAL_ID_HEADER: OID}  # Easy Auth が人に付ける見出し
    assert world.sim_post(SIM, LEADER, "x", headers).status_code == 403
    assert world.sim_channel(SIM, LEADER, headers).status_code == 403
    assert world.nothing_was_sent()


def test_without_a_configured_job_sim_refuses_everything():
    world = SimWorld(sim_writer_id=None)
    assert world.sim_post(SIM, LEADER, "x").status_code == 403
    assert world.sim_channel(SIM, LEADER).status_code == 403
    assert world.sim_decide(SIM, LEADER).status_code == 403
    assert world.nothing_was_sent()


# ---- /sim の入口: プロジェクトとペルソナ ----


@pytest.mark.parametrize("project", [QUIET, ALL, "no-such-project"])
def test_a_project_outside_the_sim_set_is_403_even_for_a_registered_persona(
    world: SimWorld, project: str
):
    world.outbox.suspensions[(project, SUSPENSION_ID)] = suspension(project=project)
    assert world.sim_post(project, LEADER, "x").status_code == 403
    assert world.sim_decide(project, LEADER).status_code == 403
    assert world.sim_channel(project, LEADER).status_code == 403
    assert world.nothing_was_sent()


@pytest.mark.parametrize(
    "persona",
    [
        "persona-ghost",  # 登録がない
        OID,  # 人のメンバー。UUID の形のものはペルソナとして名乗れない
        "leader",  # 接頭辞がない
        "persona-" + "x" * 80,
        "",
    ],
    ids=["unregistered", "human-member", "no-prefix", "too-long", "empty"],
)
def test_a_name_that_is_not_a_registered_persona_of_the_project_is_403(
    world: SimWorld, persona: str
):
    assert world.sim_post(SIM, persona, "x").status_code in (403, 422)
    assert world.sim_decide(SIM, persona).status_code in (403, 422)
    assert world.sim_channel(SIM, persona).status_code in (403, 422)
    assert world.nothing_was_sent()


def test_a_persona_registered_only_in_another_project_is_403(world: SimWorld):
    world.members.put(QUIET, "persona-elsewhere", "leader")
    assert world.sim_post(SIM, "persona-elsewhere", "x").status_code == 403
    assert world.nothing_was_sent()


def test_all_three_denials_look_the_same_so_they_do_not_reveal_which_check_failed(
    world: SimWorld,
):
    bodies = {
        world.sim_post(ALL, LEADER, "x").text,
        world.sim_post(SIM, "persona-ghost", "x").text,
        world.sim_post(SIM, OID, "x").text,
    }
    assert len(bodies) == 1


# ---- /sim: 書き込み ----


def test_a_persona_posts_and_the_message_follows_the_same_wake_split(world: SimWorld):
    response = world.sim_post(SIM, NEWCOMER, "班長、乾燥の起点はどこですか")
    assert response.status_code == 200
    message = next(iter(world.chat.messages.values()))
    assert (message.author.kind, message.author.id) == ("member", NEWCOMER)
    assert message.author.name == "生技の 新人"  # 表示名は members から取り、空白を整える
    assert world.inbox.sent == [] and world.events.sent[0].data["author"]["id"] == NEWCOMER

    world.sim_post(SIM, NEWCOMER, "@agent 過去トラを探して")
    (woken,) = world.inbox.sent
    assert (woken.kind, woken.actor_id) == ("member_message", NEWCOMER)


def test_a_persona_cannot_set_the_author_through_the_body(world: SimWorld):
    world.sim_post(SIM, NEWCOMER, "x", author={"kind": "agent", "id": "agent", "name": "agent"})
    message = next(iter(world.chat.messages.values()))
    assert message.author.kind == "member" and message.author.id == NEWCOMER


def test_a_persona_can_reply_in_a_thread_the_agent_started(world: SimWorld):
    thread_id = world.agent_starts(SIM, "q1", "乾燥時間の起点を教えてください")
    response = world.sim_post(SIM, LEADER, "型を閉じたときからです", thread_id=thread_id)
    assert response.status_code == 200
    (event,) = world.inbox.sent
    assert (event.thread_key, event.actor_id) == ("q1", LEADER)


# ---- /sim: 承認 ----


def put_card(world: SimWorld) -> None:
    susp = suspension(project=SIM)
    world.outbox.suspensions[(SIM, susp.id)] = susp
    world.chat.add_message(
        SIM,
        "pr-42",
        message_id="r1-01",
        author=AGENT_AUTHOR,
        text="承認が必要です",
        at=NOW,
        approval=ApprovalCard(
            suspension_id=SUSPENSION_ID,
            call_id=CALL_ID,
            tool="github_comment",
            approver_role="leader",
            repo="contoso/demo-app",
            number=42,
            body="確認します。",
        ),
    )


def gate(world: SimWorld, github: FakeGitHub):
    """persona の承認が、人と同じ関所（M5）を通る。"""
    (event,) = world.inbox.sent
    resumed: list[object] = []
    outcome = process_approval(
        event,
        suspensions=world.outbox,
        members=world.members,
        github=github,
        resume=lambda *args: resumed.append(args) or SimpleNamespace(posts=()),
        now=NOW,
    )
    return outcome, resumed


def test_a_persona_with_the_approver_role_is_approved_by_the_same_gate_as_a_person(
    world: SimWorld,
):
    put_card(world)
    response = world.sim_decide(SIM, LEADER)
    assert response.status_code == 200 and response.json()["decision"] == "approve"
    (event,) = world.inbox.sent
    assert (event.kind, event.actor_id) == ("approval_result", LEADER)
    github = FakeGitHub()
    _, resumed = gate(world, github)
    assert len(github.calls) == 1 and len(resumed) == 1


def test_a_persona_without_the_role_is_denied_by_the_gate_and_nothing_is_executed(
    world: SimWorld,
):
    put_card(world)
    assert world.sim_decide(SIM, NEWCOMER).status_code == 200  # 送るところまでは同じ。関所が止める
    github = FakeGitHub()
    outcome, resumed = gate(world, github)
    assert github.calls == [] and resumed == []
    (susp,) = outcome.updated
    assert susp.call(CALL_ID).denials[0].reason == "missing_role"


def test_a_persona_decision_for_a_missing_suspension_is_404(world: SimWorld):
    assert world.sim_decide(SIM, LEADER).status_code == 404
    assert world.inbox.sent == []


# ---- /sim: チャンネルを読む ----


def test_a_persona_reads_the_channel_and_sees_the_card_state(world: SimWorld):
    put_card(world)
    world.sim_post(SIM, NEWCOMER, "見ました")
    response = world.sim_channel(SIM, LEADER)
    assert response.status_code == 200
    threads = response.json()
    messages = [m for t in threads for m in t["messages"]]
    card = next(m for m in messages if m["id"] == "r1-01")["approval"]
    assert (card["state"], card["call_id"], card["suspension_id"]) == (
        "pending",
        CALL_ID,
        SUSPENSION_ID,
    )
    assert NEWCOMER not in str(threads) and LEADER not in str(threads)  # ID は返さない


def test_reading_the_channel_needs_a_persona(world: SimWorld):
    assert world.sim_channel(SIM, None).status_code == 422


# ---- 人の入口は変わらない ----


def test_the_human_flow_works_unchanged_and_never_reaches_sim_handlers(world: SimWorld):
    assert world.client.get("/", headers=principal()).status_code == 200
    assert world.client.get(f"/p/{SIM}", headers=principal()).status_code == 200
    assert world.client.get("/api/me", headers=principal()).json()["id"] == OID
    assert world.human_post(ALL, "こんにちは").status_code == 200
    # サインインしていない要求は、これまでどおり 401
    assert world.client.get("/api/me").status_code == 401


def test_the_sim_job_cannot_use_the_human_screens_or_api(world: SimWorld):
    # 模擬の job が受ける bearer のトークンでも、Easy Auth は X-MS-CLIENT-PRINCIPAL を付けうる
    as_job = principal(oid=JOB) | AS_JOB
    for path in ("/", f"/p/{SIM}", "/api/me", f"/api/projects/{SIM}/channel"):
        assert world.client.get(path, headers=as_job).status_code == 403
    response = world.client.post(
        f"/api/projects/{SIM}/messages", json={"message_id": new_id(), "text": "x"}, headers=as_job
    )
    assert response.status_code == 403
    assert world.nothing_was_sent()


def test_a_cross_site_post_to_sim_is_refused_like_any_other_post(world: SimWorld):
    response = world.sim_post(SIM, LEADER, "x", headers=AS_JOB | {"Origin": "https://evil.example"})
    assert response.status_code == 403
    assert world.nothing_was_sent()


def test_sim_responses_carry_the_same_security_headers(world: SimWorld):
    response = world.sim_channel(SIM, LEADER)
    assert "default-src 'none'" in response.headers["content-security-policy"]
    assert uuid.UUID(JOB)  # 設定値の形
