import json

import pytest

from fakes import NOW, real_config
from proactive_agent.gateway import (
    MAX_BODY_BYTES,
    Accepted,
    Ignored,
    Rejected,
    ingest_github,
    sign,
    summarize,
    verify_signature,
)

SECRET = b"s3cret-for-tests"
REGISTRY = real_config().sources


def post(payload: dict, *, event: str = "issues", delivery: str = "11111111-aaaa", secret=SECRET):
    body = json.dumps(payload).encode()
    headers = {
        "X-Hub-Signature-256": sign(SECRET, body),
        "X-GitHub-Event": event,
        "X-GitHub-Delivery": delivery,
    }
    return ingest_github(headers, body, secret, REGISTRY, NOW), body, headers


ISSUE = {
    "action": "opened",
    "issue": {"number": 7, "title": "t", "labels": [{"name": "bug"}]},
    "repository": {"full_name": "contoso/checkout-api"},
    "sender": {"login": "someone", "type": "User"},
}


def test_official_github_test_vector():
    # https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries
    secret = b"It's a Secret to Everybody"
    payload = b"Hello, World!"
    expected = "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17"
    assert sign(secret, payload) == expected
    assert verify_signature(secret, payload, expected)


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "sha256=",
        "sha1=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17",
        "757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17",
        "sha256=757107EA0EB2509FC211221CCE984B8A37570B6D7586C22C46F4379C8B043E17",
        "sha256=あ",
    ],
)
def test_malformed_or_foreign_signature_is_not_verified(header):
    secret, payload = b"It's a Secret to Everybody", b"Hello, World!"
    assert not verify_signature(secret, payload, header)


def test_valid_delivery_becomes_a_cloud_event():
    result, _, _ = post(ISSUE)
    assert isinstance(result, Accepted)
    event = result.event
    assert (event.source, event.id, event.type) == (
        "github",
        "11111111-aaaa",
        "com.github.issues.opened",
    )
    assert event.subject == "contoso/checkout-api#7"
    assert event.time == NOW
    assert event.data == ISSUE


def test_tampered_body_is_rejected_with_401():
    _, body, headers = post(ISSUE)
    tampered = body.replace(b'"opened"', b'"closed"')
    result = ingest_github(headers, tampered, SECRET, REGISTRY, NOW)
    assert result == Rejected(401, "署名が合わない")


def test_signature_made_with_another_secret_is_rejected():
    body = json.dumps(ISSUE).encode()
    headers = {
        "X-Hub-Signature-256": sign(b"other", body),
        "X-GitHub-Event": "issues",
        "X-GitHub-Delivery": "d",
    }
    assert isinstance(ingest_github(headers, body, SECRET, REGISTRY, NOW), Rejected)


def test_missing_signature_is_rejected_before_anything_is_parsed():
    result = ingest_github({"X-GitHub-Event": "issues"}, b"not json", SECRET, REGISTRY, NOW)
    assert result == Rejected(401, "署名が合わない")


def test_header_names_are_case_insensitive():
    body = json.dumps(ISSUE).encode()
    headers = {
        "x-hub-signature-256": sign(SECRET, body),
        "x-github-event": "issues",
        "x-github-delivery": "d1",
    }
    assert isinstance(ingest_github(headers, body, SECRET, REGISTRY, NOW), Accepted)


def test_empty_secret_is_a_programming_error_not_an_open_door():
    body = b"{}"
    with pytest.raises(ValueError):
        ingest_github({"X-Hub-Signature-256": sign(b"", body)}, body, b"", REGISTRY, NOW)


def test_oversized_body_is_rejected_with_413_even_when_signed():
    big = {**ISSUE, "pad": "x" * MAX_BODY_BYTES}
    result, _, _ = post(big)
    assert isinstance(result, Rejected) and result.status == 413


def test_signed_but_unregistered_type_is_422():
    result, _, _ = post({"action": "created", "repository": {"full_name": "a/b"}}, event="star")
    assert isinstance(result, Rejected) and result.status == 422


@pytest.mark.parametrize(
    "event, delivery",
    [("", "d"), ("Issues", "d"), ("issues", ""), ("issues", "bad id"), ("issues", "x" * 200)],
)
def test_signed_but_malformed_headers_are_400(event, delivery):
    result, _, _ = post(ISSUE, event=event, delivery=delivery)
    assert isinstance(result, Rejected) and result.status == 400


def test_signed_but_not_a_json_object_is_400():
    for raw in (b"not json", b"[1, 2]", b"3"):
        headers = {
            "X-Hub-Signature-256": sign(SECRET, raw),
            "X-GitHub-Event": "issues",
            "X-GitHub-Delivery": "d",
        }
        result = ingest_github(headers, raw, SECRET, REGISTRY, NOW)
        assert isinstance(result, Rejected) and result.status == 400


def test_payload_without_repository_is_400():
    result, _, _ = post({"action": "opened"})
    assert isinstance(result, Rejected) and result.status == 400


def test_ping_is_acknowledged_without_becoming_an_event():
    result, _, _ = post({"zen": "Keep it logically awesome.", "hook_id": 1}, event="ping")
    assert result == Ignored("ping")


def test_event_without_action_has_no_action_suffix():
    result, _, _ = post(
        {"ref": "refs/heads/main", "repository": {"full_name": "contoso/checkout-api"}},
        event="push",
    )
    assert isinstance(result, Accepted)
    assert result.event.type == "com.github.push"
    assert result.event.subject == "contoso/checkout-api@refs/heads/main"


def test_event_key_depends_only_on_source_and_delivery_id():
    first, _, _ = post(ISSUE, delivery="same")
    second, _, _ = post({**ISSUE, "action": "labeled"}, delivery="same")
    other, _, _ = post(ISSUE, delivery="different")
    assert first.event.event_key == second.event.event_key
    assert first.event.event_key != other.event.event_key
    assert len(first.event.event_key) == 32


def test_summary_carries_title_labels_sender_and_a_bounded_body():
    payload = {
        "action": "opened",
        "issue": {
            "number": 1,
            "title": "タイトル",
            "body": "あ" * 5000,
            "labels": [{"name": "bug"}, {"name": "P1"}],
        },
        "repository": {"full_name": "a/b"},
        "sender": {"login": "me"},
    }
    result, _, _ = post(payload)
    summary = summarize(result.event)
    assert "title: タイトル" in summary
    assert "labels: bug, P1" in summary
    assert "sender: me" in summary
    assert summary.count("あ") == 1000


def test_summary_of_a_comment_carries_the_comment_not_the_issue_it_is_on():
    """コメントのイベントには Issue の本文も入る。要約の本文はコメントにする（設計書 20.32）。"""
    payload = {
        "action": "created",
        "issue": {
            "number": 22,
            "title": "不具合",
            "body": "明細が 3 件のとき、合計が 1 円ずれる。",
        },
        "comment": {"body": "この作業は CI の secrets の権限待ちで止まっています"},
        "repository": {"full_name": "a/b"},
        "sender": {"login": "me"},
    }
    result, _, _ = post(payload, event="issue_comment")
    summary = summarize(result.event)
    assert "body: この作業は CI の secrets の権限待ちで止まっています" in summary
    assert "明細が 3 件" not in summary


def test_summary_of_a_workflow_run_carries_the_run_id_for_the_read_tools():
    """実機（A2）で、要約に run の ID がなく、エージェントが ID を知らずに読み取りを失敗した。"""
    payload = {
        "action": "completed",
        "workflow_run": {
            "id": 49023150576,
            "name": "CI",
            "conclusion": "failure",
            "head_branch": "main",
            "head_sha": "abc123",
        },
        "repository": {"full_name": "contoso/checkout-api"},
        "sender": {"login": "someone", "type": "User"},
    }
    result, _, _ = post(payload, event="workflow_run")
    summary = summarize(result.event)
    assert "run_id: 49023150576" in summary
    assert "head_sha: abc123" in summary


def _dependabot_payload(first_patched) -> dict:
    """REST の Dependabot alert のスキーマに沿った形（webhook の説明は alert としか書かない）。"""
    vulnerability = {
        "package": {"ecosystem": "pip", "name": "certifi"},
        "severity": "critical",
        "vulnerable_version_range": ">= 2019.03.09, < 2026.10.18",
        "first_patched_version": first_patched,
    }
    return {
        "action": "created",
        "alert": {
            "number": 1,
            "state": "open",
            "dependency": {
                "package": {"ecosystem": "pip", "name": "certifi"},
                "manifest_path": "requirements.txt",
                "scope": "runtime",
            },
            "security_advisory": {
                "ghsa_id": "GHSA-6q48-6c7w-9gw2",
                "cve_id": "CVE-2026-144304",
                "summary": "certifi の要約",
                "severity": "critical",
                "vulnerabilities": [vulnerability],
            },
            "security_vulnerability": vulnerability,
        },
        "repository": {"full_name": "contoso/checkout-api"},
        "sender": {"login": "github", "type": "Organization"},
    }


def test_summary_of_a_dependabot_alert_names_the_dependency_and_the_fixed_version():
    """12.1 の「影響する依存と、修正版の有無」をエージェントが答えるのに要る項目。"""
    result, _, _ = post(_dependabot_payload({"identifier": "2026.10.18"}), event="dependabot_alert")
    summary = summarize(result.event)
    assert "package: certifi" in summary
    assert "ecosystem: pip" in summary
    assert "manifest: requirements.txt" in summary
    assert "vulnerable_range: >= 2019.03.09, < 2026.10.18" in summary
    assert "first_patched: 2026.10.18" in summary
    assert "advisory: GHSA-6q48-6c7w-9gw2, CVE-2026-144304" in summary
    assert "severity: critical" in summary


def test_summary_of_a_dependabot_alert_without_a_fix_says_so_instead_of_omitting_the_line():
    result, _, _ = post(_dependabot_payload(None), event="dependabot_alert")
    summary = summarize(result.event)
    assert "first_patched: none (no fixed version has been released yet)" in summary


def test_summary_of_a_dependabot_alert_missing_the_version_data_does_not_claim_no_fix():
    """項目がないだけ（payload の形が違う）なのに「修正版がない」と言うと、誤った安心を与える。"""
    payload = _dependabot_payload({"identifier": "1"})
    del payload["alert"]["security_vulnerability"]
    result, _, _ = post(payload, event="dependabot_alert")
    summary = summarize(result.event)
    assert "first_patched" not in summary
    assert "package: certifi" in summary
