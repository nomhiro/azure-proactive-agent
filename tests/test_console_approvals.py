"""運用コンソールの承認（M5、設計書 18章）。押すと approval_result を送るだけで、ロールは見ない。"""

import json
from datetime import timedelta

from fastapi.testclient import TestClient

from fakes import NOW
from proactive_agent.approvals import GatedCall, Suspension
from proactive_agent.console.app import Console, create_app
from test_console import SECRET, FakePoster, FakeTimeline


class FakeDesk:
    """承認待ちを持ち、送られた approval_result を溜める。ロールは見ない（関所は worker）。"""

    def __init__(self, suspensions=()) -> None:
        self.suspensions = list(suspensions)
        self.sent = []
        self.actor = "oid-console-user"

    def waiting(self):
        return [s for s in self.suspensions if s.status == "waiting"]

    def get(self, project_id, suspension_id):
        return next(
            (s for s in self.suspensions if (s.project_id, s.id) == (project_id, suspension_id)),
            None,
        )

    def actor_id(self):
        return self.actor

    def send(self, event):
        self.sent.append(event)


def waiting_suspension() -> Suspension:
    return Suspension(
        id="susp-r1",
        project_id="demo",
        tenant_id="contoso",
        run_id="r1",
        response_id="resp_1",
        ready_outputs=[],
        calls=[
            GatedCall(
                call_id="g1",
                tool="github_comment",
                arguments=json.dumps({"repo": "contoso/demo-app", "number": 42, "body": "本文"}),
                approver_role="leader",
                thread_key="pr-42",
            )
        ],
        created_at=NOW,
        expires_at=NOW + timedelta(hours=72),
    )


def make(desk: FakeDesk) -> TestClient:
    console = Console(
        "https://ingest.example/",
        lambda: SECRET,
        FakePoster(),
        FakeTimeline(),
        lambda: NOW,
        approvals=desk,
    )
    return TestClient(create_app(console))


def press(client: TestClient, decision: str = "approve", suspension_id: str = "susp-r1"):
    return client.post(
        "/api/approve",
        json={
            "project_id": "demo",
            "suspension_id": suspension_id,
            "call_id": "g1",
            "decision": decision,
        },
    )


def test_console_lists_waiting_approvals_with_the_stored_arguments():
    client = make(FakeDesk([waiting_suspension()]))
    page = client.get("/").text
    assert "承認待ち" in page and "contoso/demo-app#42" in page and "本文" in page
    assert "leader" in page and 'name="decision" value="approve"' in page
    (item,) = client.get("/api/approvals").json()
    assert item["id"] == "susp-r1" and item["calls"][0]["status"] == "pending"


def test_form_press_sends_an_approval_result_as_the_signed_in_person_without_checking_roles():
    desk = FakeDesk([waiting_suspension()])
    client = make(desk)

    response = client.post(
        "/approve",
        data={
            "project_id": "demo",
            "suspension_id": "susp-r1",
            "call_id": "g1",
            "decision": "approve",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    (event,) = desk.sent
    assert (event.kind, event.decision, event.call_id, event.suspension_id) == (
        "approval_result",
        "approve",
        "g1",
        "susp-r1",
    )
    assert event.actor_id == "oid-console-user" and event.project_id == "demo"
    assert event.tenant_id == "contoso" and event.event_id.startswith("ap-")
    assert event.source == "console"


def test_actor_is_resolved_at_each_press_and_each_press_has_its_own_event_id():
    desk = FakeDesk([waiting_suspension()])
    client = make(desk)
    press(client, "reject")
    desk.actor = "oid-someone-else"
    press(client, "reject")
    assert [e.actor_id for e in desk.sent] == ["oid-console-user", "oid-someone-else"]
    assert len({e.event_id for e in desk.sent}) == 2


def test_unknown_approval_and_bad_decision_are_refused_and_nothing_is_sent():
    desk = FakeDesk([waiting_suspension()])
    client = make(desk)
    assert press(client, suspension_id="susp-x").status_code == 404
    assert press(client, "maybe").status_code == 400
    assert desk.sent == []
