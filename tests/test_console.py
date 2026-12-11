import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from fakes import NOW, real_config
from fakes_outbox import FakeChat
from proactive_agent.console.app import Console, create_app
from proactive_agent.console.samples import SAMPLES
from proactive_agent.console.timeline import build_timeline
from proactive_agent.gateway import Accepted, Rejected, ingest_github
from proactive_agent.store import RunRecord
from proactive_agent.timers import Timer
from proactive_agent.triage import TriageDecision

SECRET = b"console-test-secret"
REGISTRY = real_config().sources


class FakePoster:
    """Ingest の代わりに、実際の署名検証（ingest_github）にかけて、結果の HTTP の状態を返す。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, bytes, dict[str, str]]] = []

    def post(self, url: str, body: bytes, headers: dict[str, str]) -> tuple[int, str]:
        self.calls.append((url, body, headers))
        result = ingest_github(headers, body, SECRET, REGISTRY, NOW)
        if isinstance(result, Accepted):
            return 202, json.dumps({"status": "accepted"})
        assert isinstance(result, Rejected)
        return result.status, result.reason


class FakeTimeline:
    def __init__(self, decisions=(), runs=(), timers=(), outbox=()) -> None:
        self.decisions, self.runs, self.timers = list(decisions), list(runs), list(timers)
        self.outbox = list(outbox)
        self.chat = FakeChat()

    def recent_decisions(self, limit):
        return self.decisions[:limit]

    def runs_for(self, event_keys):
        return [r for r in self.runs if set(r.event_keys) & set(event_keys)]

    def all_timers(self):
        return list(self.timers)

    def recent_runs(self, limit):
        return sorted(self.runs, key=lambda r: r.started_at, reverse=True)[:limit]

    def recent_outbox(self, limit):
        return sorted(self.outbox, key=lambda m: m.created_at, reverse=True)[:limit]

    def recent_threads(self, limit):
        return self.chat.recent_threads(None, limit)

    def thread_messages(self, project_id, thread_id, limit):
        return self.chat.recent_messages(project_id, thread_id, limit)


def decision(event_key="k1", *, id=None, at=NOW, by="rule", seq=1, **kw) -> TriageDecision:
    return TriageDecision(
        id=id or f"{event_key}:checkout-demo",
        event_key=event_key,
        project_id="checkout-demo",
        tenant_id="contoso",
        decision="wake",
        decided_by=by,
        ruleset_version="abc",
        reason="r",
        status="delivered",
        sequence_number=seq,
        event_type="com.github.workflow_run.completed",
        received_at=NOW,
        decided_at=at,
        **kw,
    )


def make(timeline=None) -> tuple[TestClient, Console, FakePoster]:
    poster = FakePoster()
    console = Console(
        "https://ingest.example/", lambda: SECRET, poster, timeline or FakeTimeline(), lambda: NOW
    )
    return TestClient(create_app(console)), console, poster


@pytest.mark.parametrize("sample", [s.key for s in SAMPLES])
def test_every_sample_passes_the_real_signature_check_and_the_source_registry(sample):
    client, console, _ = make()
    response = client.post("/api/send", json={"sample": sample})
    assert response.json()["status"] == 202, response.json()


def test_resend_posts_the_identical_body_and_delivery_id_with_a_valid_signature():
    client, console, poster = make()
    first = client.post("/api/send", json={"sample": "ci-failed"}).json()
    second = client.post("/api/resend", json={"delivery_id": first["delivery_id"]}).json()

    assert second["kind"] == "resend" and second["status"] == 202
    (_, body1, h1), (_, body2, h2) = poster.calls
    assert body1 == body2
    assert h1["X-GitHub-Delivery"] == h2["X-GitHub-Delivery"] == first["delivery_id"]
    assert h1["X-Hub-Signature-256"] == h2["X-Hub-Signature-256"]


def test_tampered_send_is_rejected_by_ingest_with_401():
    client, _, poster = make()
    result = client.post("/api/send", json={"sample": "ci-failed", "tamper": True}).json()
    assert (result["kind"], result["status"]) == ("tampered", 401)
    assert poster.calls[0][0] == "https://ingest.example/github"


def test_resending_something_not_sent_here_is_404():
    client, _, _ = make()
    assert client.post("/api/resend", json={"delivery_id": "nope"}).status_code == 404
    assert client.post("/api/send", json={"sample": "nope"}).status_code == 404


def test_form_posts_redirect_back_to_the_page_and_the_page_shows_what_was_sent():
    client, _, _ = make()
    response = client.post("/send", data={"sample": "p0-issue"}, follow_redirects=False)
    assert response.status_code == 303
    page = client.get("/").text
    assert "P0 の Issue" in page and "202" in page


def test_cross_origin_post_is_refused():
    client, console, poster = make()
    response = client.post(
        "/api/send", json={"sample": "push"}, headers={"Origin": "https://evil.example"}
    )
    assert response.status_code == 403 and poster.calls == []


def test_timeline_joins_decisions_and_runs_by_event_key_and_orders_newest_first():
    later = NOW + timedelta(minutes=5)
    original = decision("k1", at=NOW)
    dup = decision("k1", id="k1:checkout-demo:dup:9", at=later, by="dedupe", seq=9)
    other = decision("k2", at=later + timedelta(minutes=1))
    run = RunRecord(
        id="run1",
        project_id="checkout-demo",
        tenant_id="contoso",
        event_ids=["e"],
        event_keys=["k1"],
        status="completed",
        started_at=NOW,
    )
    rows = build_timeline(FakeTimeline([dup, other, original], [run]))

    assert [r.event_key for r in rows] == ["k2", "k1"]
    k1 = rows[1]
    assert [d.decided_by for d in k1.decisions] == ["rule", "dedupe"]  # 古い順
    assert [r.id for r in k1.runs] == ["run1"] and rows[0].runs == []


def test_timeline_page_renders_decisions_probabilities_and_escapes_external_text():
    d = decision(
        "k1", by="model", probabilities={"wake": 0.9, "record": 0.1, "ignore": 0.0}, confidence=0.8
    ).model_copy(update={"subject": "<script>alert(1)</script>"})
    client, _, _ = make(FakeTimeline([d]))
    page = client.get("/").text
    assert "0.9" in page and "model" in page
    assert "<script>alert(1)</script>" not in page


def test_page_lists_timers_next_first_and_shows_the_final_text_of_runs_escaped():
    soon = Timer(
        id="sched-morning-brief",
        tenant_id="contoso",
        project_id="checkout-demo",
        kind="schedule",
        note="朝の brief",
        cron="0 9 * * 1-5",
        timezone="Asia/Tokyo",
        include_pending=True,
        armed_due_at=NOW + timedelta(hours=1),
        created_by="config",
        created_at=NOW,
    )
    later = soon.model_copy(
        update={"id": "fu-later", "kind": "followup", "armed_due_at": NOW + timedelta(days=2)}
    )
    done = soon.model_copy(update={"id": "fu-done", "kind": "followup", "status": "done"})
    run = RunRecord(
        id="run1",
        project_id="checkout-demo",
        tenant_id="contoso",
        event_ids=["sched-morning-brief:abcd"],
        event_keys=[],
        status="completed",
        started_at=NOW,
        final_text="PR が2件。<script>alert(1)</script>",
        pending_event_ids=["p1", "p2"],
    )
    client, console, _ = make(FakeTimeline(runs=[run], timers=[done, later, soon]))

    assert [t.id for t in console.timers()] == ["sched-morning-brief", "fu-later", "fu-done"]
    page = client.get("/").text
    assert "sched-morning-brief" in page and "PR が2件。" in page and "保留 2 件" in page
    assert "<script>alert(1)</script>" not in page
    assert [t["id"] for t in client.get("/api/timers").json()][0] == "sched-morning-brief"
    assert client.get("/api/runs").json()[0]["final_text"].startswith("PR が2件")


def test_page_shows_outbox_status_and_chat_threads_escaped():
    from proactive_agent.chat import AGENT_AUTHOR
    from proactive_agent.outbox import OutboxMessage

    row = OutboxMessage(
        id="run1-01",
        tenant_id="contoso",
        project_id="checkout-demo",
        run_id="run1",
        seq=1,
        channel="chat",
        thread_key="ci-main",
        text="<b>CI</b> が落ちた",
        status="pending",
        attempts=2,
        last_error="429 相当",
        created_at=NOW,
    )
    timeline = FakeTimeline(outbox=[row])
    timeline.chat.add_message(
        "checkout-demo",
        "ci-main",
        message_id="run1-01",
        author=AGENT_AUTHOR,
        text="CI が落ちた",
        at=NOW,
    )
    client, _, _ = make(timeline)

    page = client.get("/").text
    assert "run1-01" in page and "429 相当" in page and "ci-main" in page
    assert "<b>CI</b>" not in page
    assert client.get("/api/outbox").json()[0]["attempts"] == 2
    (thread,) = client.get("/api/chat").json()
    assert thread["thread"]["key"] == "ci-main" and thread["messages"][0]["text"] == "CI が落ちた"
