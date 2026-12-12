"""チャットアプリの承認カードとボタン（M5 の単位 B、設計書 18章）。

押すと inbox に approval_result を送るだけで、ロールは見ない（関所は worker）。
押した人は、プラットフォームの見出しの oid だけから決まる。
"""

import json
import uuid
from datetime import timedelta

import pytest

from fakes import NOW
from proactive_agent.approvals import Denial, GatedCall, Suspension
from proactive_agent.chat import AGENT_AUTHOR, ApprovalCard
from test_chat_app import OID, OTHER_OID, PROJECT, World, principal

THREAD_KEY = "pr-42"
SUSPENSION_ID = "susp-r1"
CALL_ID = "call_1"
CARD_MESSAGE_ID = "r1-01"
EVIL = "<script>alert('body')</script>"


def new_event_id() -> str:
    return f"ap-{uuid.uuid4()}"


def suspension(
    *,
    project: str = PROJECT,
    body: str = "確認します。",
    status: str = "pending",
    denials: list[Denial] | None = None,
    expires_in: timedelta = timedelta(hours=72),
) -> Suspension:
    return Suspension(
        id=SUSPENSION_ID,
        project_id=project,
        tenant_id="contoso",
        run_id="r1",
        response_id="resp_1",
        ready_outputs=[],
        calls=[
            GatedCall(
                call_id=CALL_ID,
                tool="github_comment",
                arguments=json.dumps(
                    {"repo": "contoso/demo-app", "number": 42, "body": body}, ensure_ascii=False
                ),
                approver_role="leader",
                thread_key=THREAD_KEY,
                status=status,  # type: ignore[arg-type]
                denials=denials or [],
            )
        ],
        created_at=NOW,
        expires_at=NOW + expires_in,
    )


def put_card(world: World, susp: Suspension | None, *, card_body: str = "確認します。") -> None:
    """承認カードのメッセージを chat に、Suspension を outbox に置く（worker の commit と同じ）。"""
    if susp is not None:
        world.outbox.suspensions[(susp.project_id, susp.id)] = susp
    world.chat.add_message(
        PROJECT,
        THREAD_KEY,
        message_id=CARD_MESSAGE_ID,
        author=AGENT_AUTHOR,
        text="承認が必要です: GitHub の Issue か PR にコメントを書く",
        at=NOW,
        approval=ApprovalCard(
            suspension_id=SUSPENSION_ID,
            call_id=CALL_ID,
            tool="github_comment",
            approver_role="leader",
            repo="contoso/demo-app",
            number=42,
            body=card_body,
        ),
    )


def decide(world: World, *, headers=None, project: str = PROJECT, **fields):
    body = {
        "event_id": new_event_id(),
        "suspension_id": SUSPENSION_ID,
        "call_id": CALL_ID,
        "decision": "approve",
    } | fields
    return world.client.post(
        f"/api/projects/{project}/approvals",
        json=body,
        headers=principal() if headers is None else headers,
    )


def card_json(world: World, headers=None) -> dict:
    threads = world.get(f"/api/projects/{PROJECT}/channel", headers).json()
    (message,) = [m for t in threads for m in t["messages"] if m["id"] == CARD_MESSAGE_ID]
    return message["approval"]


@pytest.fixture
def world() -> World:
    return World()


# ---- 押した人は、プラットフォームの見出しの oid だけから決まる ----


def test_actor_comes_from_the_principal_not_the_body(world: World):
    put_card(world, suspension())
    event_id = new_event_id()
    response = decide(
        world,
        event_id=event_id,
        decision="reject",
        actor_id=OTHER_OID,
        source="console",
        tenant_id="evil",
        received_at="2000-01-01T00:00:00Z",
    )
    assert response.status_code == 200
    (event,) = world.inbox.sent
    assert event.actor_id == OID
    assert (event.kind, event.source, event.decision) == ("approval_result", "chat", "reject")
    assert (event.event_id, event.project_id, event.tenant_id) == (event_id, PROJECT, "contoso")
    assert (event.suspension_id, event.call_id) == (SUSPENSION_ID, CALL_ID)


def test_the_chat_app_does_not_check_roles_the_gate_does(world: World):
    # members にいない人でも inbox へ送る。ロールの確認は worker の関所だけにある。
    put_card(world, suspension())
    assert decide(world, headers=principal(oid=OTHER_OID)).status_code == 200
    assert [e.actor_id for e in world.inbox.sent] == [OTHER_OID]


@pytest.mark.parametrize("headers", [{}, {"X-MS-CLIENT-PRINCIPAL": "not-base64!!"}])
def test_unauthenticated_clicks_are_refused_and_nothing_is_sent(world: World, headers):
    put_card(world, suspension())
    assert decide(world, headers=headers).status_code == 401
    assert world.inbox.sent == []


def test_cross_origin_click_is_refused(world: World):
    put_card(world, suspension())
    response = decide(world, headers=principal() | {"Origin": "https://evil.example"})
    assert response.status_code == 403 and world.inbox.sent == []


# ---- 存在しない承認待ちは 404 で、何も送らない ----


def test_unknown_suspension_or_call_is_404_and_nothing_is_sent(world: World):
    put_card(world, suspension())
    assert decide(world, suspension_id="susp-nope").status_code == 404
    assert decide(world, call_id="call_nope").status_code == 404
    # CARD_MESSAGE_ID はカードのメッセージの ID。Suspension の ID ではない
    assert decide(world, suspension_id=CARD_MESSAGE_ID).status_code == 404
    assert world.inbox.sent == []


def test_a_suspension_of_another_project_is_404(world: World):
    other = suspension(project="verify-m4")
    world.outbox.suspensions[("verify-m4", SUSPENSION_ID)] = other
    assert decide(world).status_code == 404  # PROJECT には、その ID の承認待ちがない
    assert decide(world, project="no-such-project").status_code == 404
    assert world.inbox.sent == []


@pytest.mark.parametrize(
    "fields",
    [
        {"event_id": "ap-nope"},
        {"event_id": f"cm-{uuid.uuid4()}"},
        {"decision": "maybe"},
        {"decision": None},
    ],
    ids=["bad-event-id", "message-id-shape", "bad-decision", "no-decision"],
)
def test_malformed_clicks_are_refused_and_nothing_is_sent(world: World, fields):
    put_card(world, suspension())
    assert decide(world, **fields).status_code == 422
    assert world.inbox.sent == []


# ---- 同じクリックの再送は同じ event_id で届く ----


def test_a_retried_click_sends_the_same_event_id(world: World):
    put_card(world, suspension())
    event_id = new_event_id()
    assert decide(world, event_id=event_id).status_code == 200
    assert decide(world, event_id=event_id).status_code == 200
    # inbox の重複検出（MessageId = event_id）と worker の受領証が、2 通目を止める
    assert [e.event_id for e in world.inbox.sent] == [event_id, event_id]
    assert {e.decision for e in world.inbox.sent} == {"approve"}


def test_a_new_click_gets_a_new_event_id_and_is_still_sent_after_the_call_is_decided(world: World):
    put_card(world, suspension(status="approved"))
    first, second = new_event_id(), new_event_id()
    assert decide(world, event_id=first).status_code == 200
    assert decide(world, event_id=second).status_code == 200
    # 決まったあとの押下も送る。止めるのは worker（pending でない）で、送ったかどうかが見える
    assert [e.event_id for e in world.inbox.sent] == [first, second]


def test_a_failed_send_is_503_and_the_same_event_id_can_be_sent_again(world: World):
    put_card(world, suspension())
    event_id = new_event_id()
    world.inbox.fail_next = 1
    assert decide(world, event_id=event_id).status_code == 503
    assert world.inbox.sent == []
    assert decide(world, event_id=event_id).status_code == 200
    assert [e.event_id for e in world.inbox.sent] == [event_id]


# ---- カード ----


def test_the_card_shows_the_stored_arguments_role_and_status_with_buttons_while_pending(
    world: World,
):
    put_card(world, suspension(body="PR の説明を直してください。\n二行目。"))
    page = world.get(f"/p/{PROJECT}").text
    assert "contoso/demo-app#42" in page
    assert "PR の説明を直してください。\n二行目。" in page
    assert "承認できるロール: leader" in page
    assert "承認待ち" in page
    assert 'data-decision="approve"' in page and 'data-decision="reject"' in page
    card = card_json(world)
    assert card["state"] == "pending" and card["body"] == "PR の説明を直してください。\n二行目。"
    assert (card["repo"], card["number"], card["approver_role"]) == (
        "contoso/demo-app",
        42,
        "leader",
    )


def test_the_card_is_drawn_from_the_stored_arguments_not_the_message_copy(world: World):
    # chat のメッセージの控えが違っても、実行される保存済みの引数を見せる
    put_card(world, suspension(body="実行される本文"), card_body="別の本文")
    page = world.get(f"/p/{PROJECT}").text
    assert "実行される本文" in page and "別の本文" not in page
    assert card_json(world)["body"] == "実行される本文"


def test_the_card_escapes_untrusted_text(world: World):
    put_card(world, suspension(body=EVIL))
    page = world.get(f"/p/{PROJECT}").text
    assert EVIL not in page
    assert "&lt;script&gt;alert(&#39;body&#39;)&lt;/script&gt;" in page
    # JSON は文字列のまま返す。画面の JS は textContent で入れる
    assert card_json(world)["body"] == EVIL


@pytest.mark.parametrize(("status", "label"), [("approved", "承認済み"), ("rejected", "却下済み")])
def test_buttons_disappear_when_the_call_is_decided(world: World, status: str, label: str):
    put_card(world, suspension(status=status))
    page = world.get(f"/p/{PROJECT}").text
    assert label in page and "data-decision=" not in page
    assert card_json(world)["state"] == status


def test_the_card_state_follows_the_suspension_between_polls(world: World):
    put_card(world, suspension())
    assert card_json(world)["state"] == "pending"
    world.outbox.suspensions[(PROJECT, SUSPENSION_ID)] = suspension(status="approved")
    assert card_json(world)["state"] == "approved"


def test_a_pending_call_past_its_expiry_shows_expired_without_buttons(world: World):
    put_card(world, suspension(expires_in=-timedelta(minutes=1)))
    page = world.get(f"/p/{PROJECT}").text
    assert "期限切れ" in page and "data-decision=" not in page
    assert card_json(world)["state"] == "expired"


def test_a_decided_call_stays_decided_even_when_the_suspension_is_past_expiry(world: World):
    put_card(world, suspension(status="approved", expires_in=-timedelta(days=1)))
    assert card_json(world)["state"] == "approved"


def test_a_card_whose_suspension_cannot_be_read_has_no_buttons(world: World):
    put_card(world, None)
    page = world.get(f"/p/{PROJECT}").text
    assert "状態を読めない" in page and "data-decision=" not in page
    assert card_json(world)["state"] == "unknown"


def test_denied_attempts_are_counted_and_only_my_own_is_named(world: World):
    denials = [
        Denial(event_id="ap-1", actor_id=OID, decision="approve", reason="missing_role", at=NOW),
        Denial(
            event_id="ap-2", actor_id=OTHER_OID, decision="approve", reason="not_member", at=NOW
        ),
    ]
    put_card(world, suspension(denials=denials))
    mine = card_json(world)
    assert (mine["state"], mine["denied"], mine["my_denial"]) == ("pending", 2, "missing_role")
    assert "あなたの押下は拒否された" in world.get(f"/p/{PROJECT}").text
    other = card_json(world, principal(oid="33333333-3333-3333-3333-333333333333"))
    assert (other["denied"], other["my_denial"]) == (2, None)
    assert OID not in json.dumps(mine) and OTHER_OID not in json.dumps(mine)
    assert OID not in world.get(f"/p/{PROJECT}").text
