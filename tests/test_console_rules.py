"""運用コンソールのルールの画面（M6 の単位 B、設計書 19.8）。

画面は rule_admin の関数を呼ぶだけで、確認は作り直さない。ここでは、画面から押したときに、
関数が断った理由が画面に出ること、断られたときは何も変わらないこと、画面が見せる内容を確かめる。
"""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from fakes import NOW, real_config, real_policy
from fakes_rules import (
    LEADER,
    OTHER,
    PROJECT,
    FakeRuleStore,
    event_of,
    members_with,
    model_decision,
    recorded,
    rule,
)
from proactive_agent.console.app import Console, create_app
from proactive_agent.console.rules import RuleDesk
from proactive_agent.proposals import make_proposal
from proactive_agent.rule_admin import read_project_rules, seed
from proactive_agent.rulestore import Evidence
from proactive_agent.store import DecisionQuery
from test_console import SECRET, FakePoster, FakeTimeline

ORG = real_config().ruleset.org
ROLE = real_policy().rules_activate
PR_OPENED = "com.github.pull_request.opened"
CI = "com.github.workflow_run.completed"
V1 = [rule("record-pr", "record", PR_OPENED)]
V2 = [rule("ignore-pr", "ignore", PR_OPENED)]


class FakeDecisions:
    def __init__(self, decisions=()) -> None:
        self.decisions = list(decisions)

    def for_project_since(self, project_id, since):
        found = [d for d in self.decisions if d.project_id == project_id and d.decided_at >= since]
        return DecisionQuery(found, 1.0, 1)


class FakeArchive:
    def __init__(self, events=()) -> None:
        self.events = {e.event_key: e for e in events}

    def get_many(self, event_keys):
        return {k: self.events[k] for k in set(event_keys) if k in self.events}


class Setup:
    def __init__(self, base_rules=V1, *, decisions=(), events=()) -> None:
        self.store = FakeRuleStore()
        seed(self.store, PROJECT, base_rules, ORG, NOW)
        self.members = members_with(ROLE)
        self.actor = LEADER
        desk = RuleDesk(
            self.store,
            self.members,
            FakeDecisions(decisions),
            FakeArchive(events),
            ORG,
            ROLE,
            lambda: self.actor,
            [PROJECT, "other-project"],
            lambda: NOW,
        )
        console = Console(
            "https://ingest.example/",
            lambda: SECRET,
            FakePoster(),
            FakeTimeline(),
            lambda: NOW,
            rules=desk,
        )
        self.client = TestClient(create_app(console))

    def propose(self, rules, *, shadow=True) -> str:
        """案を作る。shadow なら、画面の「影の評価」と同じ道（desk）で評価する。"""
        base = read_project_rules(self.store, PROJECT, ORG)
        proposal = make_proposal(
            PROJECT, base, rules, ORG, origin="human", created_by="author", now=NOW
        )
        self.store.put_proposal(proposal)
        if shadow:
            self.post("evaluate", proposal_id=proposal.id)
        return proposal.id

    def post(self, action, **data):
        return self.client.post(f"/rules/{PROJECT}/{action}", data=data, follow_redirects=False)

    @property
    def active_version(self) -> str:
        return self.store.actives[PROJECT].version

    @property
    def history_kinds(self) -> list[str]:
        return [h.kind for h in self.store.actives[PROJECT].history]


def v1_pr_event():
    event = event_of("pr-opened", "pr-1")
    return event, recorded(event, "record", rule_id="record-pr")


def wake_ci():
    ci = event_of("ci-failed", "ci-1")
    return ci, recorded(ci, "wake", rule_id="wake-ci", urgency="high")


def test_page_shows_the_active_version_its_rules_the_history_and_a_proposal_with_its_shadow_table():
    event, decision = v1_pr_event()
    setup = Setup(decisions=[decision], events=[event])
    proposal_id = setup.propose(V2)

    page = setup.client.get(f"/rules/{PROJECT}").text

    assert setup.active_version in page and "record-pr" in page
    assert "type=com.github.pull_request.opened" in page
    assert "seed" in page and "移行" in page  # 履歴
    assert proposal_id in page and "ignore-pr" in page and "外す:" in page and "足す:" in page
    # 影の評価の件数と、変わるイベントの 3 列（記録、base、候補）
    assert "再生 1 件、再生できない 0 件、判断が変わる 1 件" in page
    assert "record/normal（record-pr）" in page and "ignore/normal（ignore-pr）" in page
    assert page.count("record/normal（record-pr）") == 2  # 記録と base


def test_page_shows_the_evidence_of_an_aggregation_proposal_and_model_to_rule_counts():
    event = event_of("untriaged-bug", "e-1")
    setup = Setup(decisions=[model_decision(event, "record")], events=[event])
    learned = rule(
        "learned-issues-opened",
        "record",
        "com.github.issues.opened",
        layer="learned",
        expires_at=NOW + timedelta(days=30),
    )
    base = read_project_rules(setup.store, PROJECT, ORG)
    proposal = make_proposal(
        PROJECT,
        base,
        [*V1, learned],
        ORG,
        origin="aggregation",
        created_by="aggregation",
        now=NOW,
        evidence=[
            Evidence(
                event_type="com.github.issues.opened",
                decision="record",
                count=5,
                mean_probability=0.62,
                excluded=1,
                since=NOW - timedelta(days=14),
                until=NOW,
            )
        ],
    )
    setup.store.put_proposal(proposal)
    setup.post("evaluate", proposal_id=proposal.id)

    page = setup.client.get(f"/rules/{PROJECT}").text

    assert "aggregation" in page and "根拠（集計）" in page and "0.62" in page
    assert "モデル→ルール 1 件" in page and "判断が変わる 0 件" in page
    assert "learned-issues-opened" in page


def test_untrusted_event_subjects_and_reasons_are_escaped():
    event, decision = v1_pr_event()
    evil = event.model_copy(update={"subject": "<script>alert(1)</script>"})
    decision = decision.model_copy(update={"subject": evil.subject, "reason": "<b>x</b>"})
    setup = Setup(decisions=[decision], events=[event])
    setup.propose(V2)
    setup.post("rollback", to_version="", reason="<img src=x onerror=alert(2)>")  # 断られる

    page = setup.client.get(f"/rules/{PROJECT}").text

    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page


def test_a_reason_with_html_is_escaped_in_the_history():
    setup = Setup()
    setup.propose(V2)
    setup.post(
        "activate",
        proposal_id=next(iter(setup.store.proposals.values())).id,
        reason="<img src=x onerror=alert(2)>",
    )
    page = setup.client.get(f"/rules/{PROJECT}").text
    assert "<img src=x" not in page and "&lt;img src=x" in page


def test_the_evaluate_button_reruns_the_shadow_against_the_current_version():
    event, decision = v1_pr_event()
    setup = Setup(decisions=[decision], events=[event])
    proposal_id = setup.propose(V2, shadow=False)
    assert setup.store.proposals[(PROJECT, proposal_id)].shadow is None
    assert "影の評価はまだない" in setup.client.get(f"/rules/{PROJECT}").text

    response = setup.post("evaluate", proposal_id=proposal_id, days="14")

    assert response.status_code == 303
    shadow = setup.store.proposals[(PROJECT, proposal_id)].shadow
    assert shadow is not None and shadow.replayed == 1 and len(shadow.changed) == 1
    assert shadow.base_version == setup.active_version


def test_activate_switches_the_version_and_records_who_and_why_with_the_actor_masked():
    event, decision = v1_pr_event()
    setup = Setup(decisions=[decision], events=[event])
    proposal_id = setup.propose(V2)
    candidate = setup.store.proposals[(PROJECT, proposal_id)].candidate_version

    response = setup.post("activate", proposal_id=proposal_id, reason="PR は無視する")

    assert response.status_code == 303 and response.headers["location"].endswith("done=activated")
    assert setup.active_version == candidate
    assert setup.history_kinds == ["seed", "activate"]
    page = setup.client.get(response.headers["location"]).text
    assert "案を有効にした" in page and "PR は無視する" in page
    assert LEADER not in page and "lead…" in page  # oid の全体は出さない


def test_activate_with_a_stale_base_shows_the_error_and_changes_nothing():
    setup = Setup()
    stale = setup.propose(V2)
    other = setup.propose([rule("wake-ci", "wake", CI), *V1])
    assert setup.post("activate", proposal_id=other, reason="先に有効にする").status_code == 303
    before = setup.store.actives[PROJECT]

    response = setup.post("activate", proposal_id=stale, reason="遅れた案")

    assert response.status_code == 409
    assert "StaleProposal" in response.text and "もう有効ではない" in response.text
    assert setup.store.actives[PROJECT] == before


def test_activate_without_a_shadow_report_is_refused_on_the_page():
    setup = Setup()
    proposal_id = setup.propose(V2, shadow=False)
    before = setup.store.actives[PROJECT]

    response = setup.post("activate", proposal_id=proposal_id, reason="評価なし")

    assert response.status_code == 409 and "NotEvaluated" in response.text
    assert setup.store.actives[PROJECT] == before


def test_a_cautioned_change_shows_the_checkbox_and_needs_it_to_activate():
    ci, decision = wake_ci()
    setup = Setup([rule("wake-ci", "wake", CI, urgency="high")], decisions=[decision], events=[ci])
    proposal_id = setup.propose([rule("ignore-ci", "ignore", CI)])
    page = setup.client.get(f"/rules/{PROJECT}").text
    assert 'name="accept_quieting"' in page and "要注意" in page
    before = setup.store.actives[PROJECT]

    refused = setup.post("activate", proposal_id=proposal_id, reason="確認なし")
    assert refused.status_code == 409 and "QuietingNotAcknowledged" in refused.text
    assert setup.store.actives[PROJECT] == before

    accepted = setup.post(
        "activate", proposal_id=proposal_id, reason="確認した", accept_quieting="1"
    )
    assert accepted.status_code == 303
    assert setup.history_kinds == ["seed", "activate"]


def test_no_checkbox_without_caution_items():
    event, decision = v1_pr_event()
    setup = Setup(decisions=[decision], events=[event])
    setup.propose(V2)
    assert "accept_quieting" not in setup.client.get(f"/rules/{PROJECT}").text


def test_rollback_to_a_chosen_earlier_version_switches_back_and_keeps_the_history():
    setup = Setup()
    first = setup.active_version
    setup.post("activate", proposal_id=setup.propose(V2), reason="V2 にする")
    assert setup.active_version != first
    assert first in setup.client.get(f"/rules/{PROJECT}").text  # 戻し先の候補

    response = setup.post("rollback", to_version=first, reason="戻す")

    assert response.status_code == 303 and response.headers["location"].endswith("done=rolledback")
    assert setup.active_version == first
    assert setup.history_kinds == ["seed", "activate", "rollback"]
    page = setup.client.get(response.headers["location"]).text
    assert "切り戻した" in page and "戻す" in page


def test_rollback_needs_a_reason_and_a_known_version():
    setup = Setup()
    setup.post("activate", proposal_id=setup.propose(V2), reason="V2 にする")
    now = setup.active_version

    blank = setup.post("rollback", to_version="", reason="  ")
    assert blank.status_code == 409 and "理由を書く" in blank.text

    unknown = setup.post("rollback", to_version="000000000000", reason="ない版")
    assert unknown.status_code == 409 and "RuleError" in unknown.text
    assert setup.active_version == now and setup.history_kinds == ["seed", "activate"]


@pytest.mark.parametrize(
    ("actor", "message"),
    [
        (OTHER, "有効化に必要なロール"),  # メンバーだが、ロールがない
        ("stranger-oid", "メンバーとして登録されていない"),
    ],
)
def test_permission_denial_is_shown_for_activate_and_rollback_and_nothing_changes(actor, message):
    setup = Setup()
    proposal_id = setup.propose(V2)
    before = setup.store.actives[PROJECT]
    setup.actor = actor

    responses = [
        setup.post("activate", proposal_id=proposal_id, reason="権限なし"),
        setup.post("rollback", to_version="", reason="権限なし"),
    ]

    for response in responses:
        assert response.status_code == 403
        assert "権限がない" in response.text and message in response.text
    assert setup.store.actives[PROJECT] == before


def test_a_conflict_on_the_active_pointer_is_shown_not_raised():
    setup = Setup()
    proposal_id = setup.propose(V2)
    setup.store.inject_conflict = True

    response = setup.post("activate", proposal_id=proposal_id, reason="競合")

    assert response.status_code == 409 and "RuleConflict" in response.text
    assert setup.history_kinds == ["seed"]


def test_unknown_project_is_404_and_index_lists_the_projects_with_their_active_versions():
    setup = Setup()
    assert setup.client.get("/rules/not-assigned").status_code == 404
    page = setup.client.get("/rules").text
    assert PROJECT in page and setup.active_version in page and "other-project" in page
    assert "/rules" in setup.client.get("/").text  # トップからのリンク


def test_console_without_a_rule_desk_has_no_rules_page():
    console = Console("https://ingest.example/", lambda: SECRET, FakePoster(), FakeTimeline())
    client = TestClient(create_app(console))
    assert client.get("/rules").status_code == 404
    assert 'href="/rules"' not in client.get("/").text


def test_forms_from_another_origin_are_refused():
    setup = Setup()
    response = setup.client.post(
        f"/rules/{PROJECT}/rollback",
        data={"to_version": "", "reason": "x"},
        headers={"origin": "https://evil.example"},
    )
    assert response.status_code == 403
