"""模擬の職場の入口（ingest の /workplace）から Triage まで（設計書 21.16 の 1、4、5）。"""

import copy
import json
from dataclasses import replace
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from fakes import NOW, REPO_ROOT, FakeWorkplace, github_event, make_harness, real_config
from proactive_agent.gateway import (
    MAX_BODY_BYTES,
    Accepted,
    GatewayEvent,
    HmacSource,
    Rejected,
    SourceRegistry,
    ingest_workplace,
    sign,
    summarize,
)
from proactive_agent.ingest_app import create_app
from proactive_agent.registry import load_config
from proactive_agent.rules import Assignment, route
from proactive_agent.sim_auth import PRINCIPAL_ID_HEADER
from proactive_agent.triage import triage_one
from proactive_agent.workplace import record_from_event

JOB = "aaaaaaaa-1111-2222-3333-444444444444"
REGISTRY = real_config().sources
RECORD = {
    "id": "TR-0001",
    "title": "成形品の割れ",
    "status": "open",
    "part_no": "DM-1234",
    "body": "週明けの成形品に割れが出た",
}


def body(**override) -> dict:
    envelope = {
        "specversion": "1.0",
        "source": "workplace",
        "id": "ev-0001",
        "type": "com.contoso.workplace.trouble.created",
        "time": NOW.isoformat(),
        "data": {"workplace": "k2-door", "record": copy.deepcopy(RECORD)},
    }
    return envelope | override


class RecordingSender:
    def __init__(self) -> None:
        self.sent: list[GatewayEvent] = []
        self.fail = False

    def send(self, event: GatewayEvent) -> None:
        if self.fail:
            raise RuntimeError("Service Bus に届かない")
        self.sent.append(event)


def make_client(sim_writer_id: str | None = JOB) -> tuple[TestClient, RecordingSender]:
    sender = RecordingSender()
    app = create_app(REGISTRY, lambda: b"unused", sender, sim_writer_id=sim_writer_id)
    return TestClient(app), sender


def post(client: TestClient, payload=None, headers: dict | None = None, raw: bytes | None = None):
    content = raw if raw is not None else json.dumps(body() if payload is None else payload)
    return client.post(
        "/workplace",
        content=content,
        headers={"Content-Type": "application/json"}
        | ({PRINCIPAL_ID_HEADER: JOB} if headers is None else headers),
    )


# ---- 呼び出した主体 ----


def test_the_sim_job_is_accepted_and_the_event_reaches_the_queue():
    client, sender = make_client()
    response = post(client)
    assert response.status_code == 202
    (event,) = sender.sent
    assert response.json() == {"status": "accepted", "event_key": event.event_key}
    assert (event.source, event.id, event.type) == (
        "workplace",
        "ev-0001",
        "com.contoso.workplace.trouble.created",
    )
    assert event.subject == "k2-door/TR-0001"
    assert event.time == NOW
    assert event.data == {"workplace": "k2-door", "record": RECORD}


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({}, 401),
        ({PRINCIPAL_ID_HEADER: "bbbbbbbb-1111-2222-3333-444444444444"}, 403),
        ({PRINCIPAL_ID_HEADER: "not-a-guid"}, 403),
    ],
    ids=["no-header", "other-principal", "malformed"],
)
def test_any_other_caller_is_refused_and_nothing_is_queued(headers, status):
    client, sender = make_client()
    assert post(client, headers=headers).status_code == status
    assert sender.sent == []


def test_without_a_configured_job_the_route_refuses_everything():
    client, sender = make_client(sim_writer_id=None)
    for headers in ({}, {PRINCIPAL_ID_HEADER: JOB}):
        assert post(client, headers=headers).status_code == 403
    assert sender.sent == []


def test_the_principal_header_is_checked_before_the_body_is_read():
    client, sender = make_client()
    assert post(client, raw=b"not json", headers={}).status_code == 401
    assert sender.sent == []


def test_github_keeps_its_signature_check_and_the_principal_header_does_not_replace_it():
    client, sender = make_client()
    payload = json.dumps(
        {
            "action": "opened",
            "issue": {"number": 3, "title": "t", "labels": []},
            "repository": {"full_name": "contoso/checkout-api"},
        }
    ).encode()
    headers = {
        "X-GitHub-Event": "issues",
        "X-GitHub-Delivery": "d-1",
        PRINCIPAL_ID_HEADER: JOB,
    }
    forged = client.post("/github", content=payload, headers=headers | {"X-Hub-Signature-256": "x"})
    assert forged.status_code == 401
    signed = client.post(
        "/github",
        content=payload,
        headers=headers | {"X-Hub-Signature-256": sign(b"unused", payload)},
    )
    assert signed.status_code == 202
    assert [e.source for e in sender.sent] == ["github"]


# ---- 本文の検査 ----


@pytest.mark.parametrize(
    "payload",
    [
        body(type="com.github.issues.opened"),
        body(type="com.contoso.workplace.trouble"),
        body(type="com.contoso.workplace.Trouble.created"),
        body(time="2026-12-11T09:00:00"),  # 時刻帯がない
        body(id="has space"),
        body(source="github"),
        body(subject="k2-door/x"),  # subject は ingest が決める
        body(data={"workplace": "K2 Door", "record": RECORD}),
        body(data={"workplace": "k2-door", "record": {"title": "id がない"}}),
        body(data={"workplace": "k2-door", "record": {"id": "a/b"}}),
        body(data={"workplace": "k2-door", "record": RECORD, "label": "should_speak"}),
        body(data={"record": RECORD}),
        ["not", "an", "object"],
    ],
)
def test_a_malformed_envelope_is_400_and_not_queued(payload):
    client, sender = make_client()
    assert post(client, payload).status_code == 400
    assert sender.sent == []


def test_invalid_json_is_400():
    client, sender = make_client()
    assert post(client, raw=b"{").status_code == 400
    assert sender.sent == []


def test_a_well_formed_type_that_the_registry_does_not_list_is_422():
    registry = SourceRegistry.model_validate(
        {
            "sources": {
                "workplace": {
                    "owner": "x",
                    "auth": "easy-auth-principal",
                    "trust": "internal",
                    "types": ["com.contoso.workplace.doc.*"],
                }
            }
        }
    )
    result = ingest_workplace(json.dumps(body()).encode(), registry)
    assert isinstance(result, Rejected) and result.status == 422


def test_an_oversized_body_is_413():
    client, sender = make_client()
    big = body(data={"workplace": "k2-door", "record": RECORD | {"body": "x" * MAX_BODY_BYTES}})
    assert post(client, big).status_code == 413
    assert sender.sent == []


def test_a_queue_failure_is_503_and_a_retry_with_the_same_id_is_the_same_event():
    client, sender = make_client()
    sender.fail = True
    assert post(client).status_code == 503
    sender.fail = False
    assert post(client).status_code == 202
    assert post(client).status_code == 202
    assert sender.sent[0].event_key == sender.sent[1].event_key


# ---- 登録簿と担当割り当て ----


def test_the_registry_accepts_workplace_and_chat_types_only():
    assert REGISTRY.accepts("workplace", "com.contoso.workplace.past_case.created")
    assert not REGISTRY.accepts("workplace", "com.contoso.chat.message.posted")
    assert REGISTRY.accepts("chat", "com.contoso.chat.message.posted")
    assert not REGISTRY.accepts("chat", "com.contoso.chat.message.edited")


def test_only_the_hmac_source_has_a_secret():
    assert REGISTRY.hmac_secret_name("github") == "github-webhook-secret"
    with pytest.raises(ValueError):
        REGISTRY.hmac_secret_name("workplace")
    github = REGISTRY.sources["github"]
    assert isinstance(github, HmacSource)
    with pytest.raises(ValueError):  # 署名で確かめる送り元は、secret_name が要る
        SourceRegistry.model_validate(
            {
                "sources": {
                    "x": {
                        "owner": "o",
                        "auth": "github-hmac-sha256",
                        "trust": "external",
                        "types": ["a"],
                    }
                }
            }
        )
    with pytest.raises(ValueError):  # 署名で確かめない送り元は、secret_name を持てない
        SourceRegistry.model_validate(
            {
                "sources": {
                    "x": {
                        "owner": "o",
                        "auth": "easy-auth-principal",
                        "trust": "internal",
                        "types": ["a"],
                        "secret_name": "s",
                    }
                }
            }
        )


def assignment(source: str, project: str = "k2-door", **extra) -> Assignment:
    return Assignment(
        assignment_id=f"a-{project}-{source}",
        tenant_id="contoso",
        project_id=project,
        source=source,
        **extra,
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"source": "github"},  # repos がない
        {"source": "github", "repos": ["a/b"], "workplaces": ["k2-door"]},
        {"source": "workplace"},  # workplaces がない
        {"source": "workplace", "workplaces": ["k2-door"], "repos": ["a/b"]},
        {
            "source": "workplace",
            "workplaces": ["k2-door"],
            "github": "live",
            "allowed_logins": ["x"],
        },
        {"source": "chat", "repos": ["a/b"]},
        {"source": "chat", "workplaces": ["k2-door"]},
        {"source": "mail", "repos": ["a/b"]},
    ],
)
def test_an_assignment_must_carry_the_key_of_its_source(fields):
    with pytest.raises(ValueError):
        assignment(**fields)


def test_the_real_config_still_loads_and_every_assignment_source_is_registered(tmp_path):
    config = real_config()
    assert {a.source for a in config.assignments} == {"github", "workplace", "chat"}
    # 模擬の職場（k2-door）だけが workplace と chat の担当を持つ
    assert {a.project_id for a in config.assignments if a.source != "github"} == {"k2-door"}
    (tmp_path / "assignments.yaml").write_text(
        "assignments:\n  - {assignment_id: a, tenant_id: contoso, project_id: p, "
        "source: workplace, workplaces: [k2-door]}\n",
        encoding="utf-8",
    )
    for name in ("sources.yaml", "rules.yaml"):
        (tmp_path / name).write_text((REPO_ROOT / "config" / name).read_text("utf-8"), "utf-8")
    assert [a.workplaces for a in load_config(tmp_path).assignments] == [["k2-door"]]
    (tmp_path / "sources.yaml").write_text(
        "sources:\n  github:\n    owner: o\n    auth: github-hmac-sha256\n    trust: external\n"
        "    secret_name: s\n    types: [com.github.push]\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="ソース登録簿にない"):
        load_config(tmp_path)


# ---- 振り分け ----


def workplace_event(
    workplace: str = "k2-door", record_id: str = "TR-0001", **record
) -> GatewayEvent:
    result = ingest_workplace(
        json.dumps(
            body(
                id=f"ev-{record_id}",
                data={"workplace": workplace, "record": RECORD | {"id": record_id} | record},
            )
        ).encode(),
        REGISTRY,
    )
    assert isinstance(result, Accepted)
    return result.event


def chat_event(project_id: str) -> GatewayEvent:
    return GatewayEvent(
        source="chat",
        id="cm-1",
        type="com.contoso.chat.message.posted",
        time=NOW,
        data={"project_id": project_id, "text": "おはよう"},
    )


def test_workplace_events_go_by_the_workplace_id_to_workplace_assignments_only():
    k2 = assignment("workplace", "k2-door", workplaces=["k2-door"])
    other = assignment("workplace", "other", workplaces=["other-line"])
    github_same_project = assignment("github", "k2-door", repos=["contoso/k2-door"])
    routed = route(workplace_event(), [k2, other, github_same_project])
    assert [a.assignment_id for a in routed] == [k2.assignment_id]
    assert route(workplace_event("unknown"), [k2, other]) == []


def test_chat_events_reach_only_the_project_with_a_chat_assignment():
    chat = assignment("chat", "k2-door")
    workplace_only = assignment("workplace", "plain", workplaces=["k2-door"])
    github_only = assignment("github", "gh", repos=["a/b"])
    assignments = [chat, workplace_only, github_only]
    assert route(chat_event("k2-door"), assignments) == [chat]
    assert route(chat_event("plain"), assignments) == []
    assert route(chat_event("gh"), assignments) == []
    assert route(chat_event("nobody"), assignments) == []


def test_github_routing_is_unchanged_by_the_new_keys():
    assert [a.project_id for a in route(github_event("pr-opened"), real_config().assignments)] == [
        "checkout-demo"
    ]
    # data に workplace があっても、github のイベントは repo だけで引く
    event = github_event("pr-opened").model_copy(
        update={"data": {**github_event("pr-opened").data, "workplace": "k2-door"}}
    )
    k2 = assignment("workplace", "k2-door", workplaces=["k2-door"])
    assert route(event, [k2]) == []


# ---- Triage ----


def triage_harness(*assignments: Assignment):
    h = make_harness()
    config = replace(h.deps.config, assignments=[*h.deps.config.assignments, *assignments])
    return h, replace(h.deps, config=config)


def test_a_workplace_event_writes_its_record_copy_before_any_decision():
    h, deps = triage_harness()  # 本物の config の k2-door の担当に届く
    event = workplace_event()

    class OrderProbe(FakeWorkplace):
        def upsert(self, record):
            assert h.decisions.docs == {}, "判断より前に写しを書く"
            return super().upsert(record)

    probe = OrderProbe()
    (decision,) = triage_one(event, 1, replace(deps, workplace=probe))
    assert decision.project_id == "k2-door"
    stored = probe.docs[("k2-door", "TR-0001")]
    assert (stored.kind, stored.record, stored.event_key) == ("trouble", RECORD, event.event_key)


def test_the_copy_is_written_even_when_no_project_is_assigned():
    h = make_harness()
    (decision,) = triage_one(workplace_event(workplace="w-unassigned"), 1, h.deps)
    assert decision.rule_id == "routing:no-assignment" and decision.decision == "ignore"
    assert ("w-unassigned", "TR-0001") in h.workplace.docs


def test_the_same_record_is_one_document_whatever_the_delivery_count():
    h = make_harness()
    event = workplace_event()
    triage_one(event, 1, h.deps)
    triage_one(event, 2, h.deps)  # 窓の外で届き直した同じイベント
    triage_one(event, 1, h.deps)  # 再配信
    assert len(h.workplace.docs) == 1


def test_a_later_event_replaces_the_copy_and_a_late_older_one_does_not_bring_it_back():
    h = make_harness()
    created = workplace_event(status="open")
    updated = workplace_event(status="closed").model_copy(
        update={"id": "ev-update", "time": NOW + timedelta(hours=1)}
    )
    triage_one(created, 1, h.deps)
    triage_one(updated, 2, h.deps)
    assert h.workplace.docs[("k2-door", "TR-0001")].record["status"] == "closed"
    triage_one(created, 3, h.deps)  # 古い create が遅れて届いた
    assert h.workplace.docs[("k2-door", "TR-0001")].record["status"] == "closed"


def test_records_in_different_workplaces_do_not_collide():
    h = make_harness()
    triage_one(workplace_event("k2-door", "TR-1"), 1, h.deps)
    triage_one(workplace_event("other-line", "TR-1"), 2, h.deps)
    assert set(h.workplace.docs) == {("k2-door", "TR-1"), ("other-line", "TR-1")}


def test_a_failed_write_aborts_the_message_so_that_it_is_redelivered():
    h = make_harness()

    class Down:
        def upsert(self, record):
            raise RuntimeError("Cosmos DB に書けない")

    with pytest.raises(RuntimeError):
        triage_one(workplace_event(), 1, replace(h.deps, workplace=Down()))
    assert h.decisions.docs == {}


def test_github_and_chat_events_never_touch_the_workplace_copy():
    h, deps = triage_harness(assignment("chat", "k2-door"))
    triage_one(github_event("ci-failed"), 1, deps)
    triage_one(chat_event("k2-door"), 2, deps)
    assert h.workplace.docs == {} and h.workplace.writes == 0


def test_the_event_summary_carries_the_record_and_the_chat_message():
    summary = summarize(workplace_event())
    assert "workplace: k2-door" in summary and "record_id: TR-0001" in summary
    assert "title: 成形品の割れ" in summary and "body: 週明けの成形品に割れが出た" in summary
    chat = chat_event("k2-door").model_copy(
        update={"data": {"project_id": "k2-door", "text": "ここ見て", "author": {"name": "新人"}}}
    )
    summary = summarize(chat)
    assert (
        "project: k2-door" in summary and "author: 新人" in summary and "body: ここ見て" in summary
    )


def test_record_from_event_refuses_other_sources():
    with pytest.raises(ValueError):
        record_from_event(github_event("push"))
