"""ルールの運用（設計書 4.2、19章）。seed、影の評価、有効化、切り戻し。

script（scripts/rules.py）も、将来の運用コンソールの画面も、この関数を通る。
有効化と切り戻しの権限（`config/approvals.yaml` の `rules_activate` のロール）は、ここで確かめる。
これは誤操作を防ぐ確認で、セキュリティの境界ではない。確かめる側と Cosmos DB に書く側が同じ ID
（運用者の az login）で動くので、Cosmos DB に書ける人は迂回できる（M5 の関所と同じ種類の限界）。

有効化は、案を作ったときの有効な版（base）がいまも有効で、影の評価がその base と候補に対するもの
であることを条件にする。間に別の版が入ったら、その変更を黙って消さないよう、評価し直させる。
切り戻しは影の評価を通さない。逃げ道なので、速さを優先する。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Literal

from proactive_agent.approvals import MemberReader, Role
from proactive_agent.gateway import GatewayEvent
from proactive_agent.rules import (
    ProjectRules,
    TriageRule,
    rules_version,
    validate_project_rules,
)
from proactive_agent.rulestore import (
    SEED_ACTOR,
    Activation,
    ActiveRules,
    Proposal,
    RuleConflict,
    RuleStore,
    RuleVersion,
)
from proactive_agent.shadow import replay
from proactive_agent.triage import TriageDecision

log = logging.getLogger(__name__)


class RuleError(Exception):
    """運用の操作を断った。メッセージは運用者に見せてよい。"""


class ActivationDenied(RuleError):
    def __init__(self, reason: Literal["not_member", "missing_role"], role: Role) -> None:
        super().__init__(
            "メンバーとして登録されていない"
            if reason == "not_member"
            else f"有効化に必要なロール {role!r} がない"
        )
        self.reason = reason


class StaleProposal(RuleError):
    """案を作った版が、もう有効ではない。評価し直す。"""


class NotEvaluated(RuleError):
    """影の評価がない、または別の base と候補に対するもの。"""


class QuietingNotAcknowledged(RuleError):
    """緊急度の高い wake が静かになる変更に、明示の確認がない。"""


def read_project_rules(
    store: RuleStore, project_id: str, org: Sequence[TriageRule]
) -> ProjectRules:
    """有効な版のルール。有効な印がなければ、プロジェクトのルールなし。

    版の内容がハッシュと合わない、ルールが検査に通らないときは例外にする。
    """
    active = store.get_active(project_id)
    if active is None:
        return ProjectRules(project_id, None)
    return load_version(store, project_id, active.version, org)


def load_version(
    store: RuleStore, project_id: str, version: str, org: Sequence[TriageRule]
) -> ProjectRules:
    found = store.get_version(project_id, version)
    if found is None:
        raise RuleError(f"版 {version} がない（project={project_id}）")
    validate_project_rules(found.rules, org)
    return ProjectRules(project_id, found.version, tuple(found.rules))


def require_role(members: MemberReader, role: Role, project_id: str, actor_id: str) -> None:
    member = members.get(project_id, actor_id)
    if member is None:
        raise ActivationDenied("not_member", role)
    if role not in member.roles:
        raise ActivationDenied("missing_role", role)


def seed(
    store: RuleStore,
    project_id: str,
    rules: Sequence[TriageRule],
    org: Sequence[TriageRule],
    now: datetime,
) -> tuple[RuleVersion, bool]:
    """移行で、プロジェクトのルールを最初の版として置き、有効にする（運用者の作業。権限は見ない）。

    何度実行しても同じ終わりになる。すでに別の版が有効なら、上書きせず断る。
    返すのは、版と、有効な印をこの呼び出しで作ったかどうか。
    """
    validate_project_rules(rules, org)
    version = RuleVersion(
        id=f"v-{rules_version(rules)}",
        project_id=project_id,
        version=rules_version(rules),
        rules=list(rules),
        origin="seed",
        created_by=SEED_ACTOR,
        created_at=now,
    )
    stored = store.put_version(version)
    active = store.get_active(project_id)
    if active is not None:
        if active.version != stored.version:
            raise RuleError(
                f"{project_id} はすでに版 {active.version} が有効（seed の版は {stored.version}）。"
                "上書きしない"
            )
        return stored, False
    entry = Activation(
        kind="seed",
        at=now,
        by=SEED_ACTOR,
        from_version=None,
        to_version=stored.version,
        reason="移行（config/rules.yaml の projects を Cosmos DB へ）",
    )
    store.create_active(ActiveRules(project_id=project_id, version=stored.version, history=[entry]))
    return stored, True


def evaluate(
    store: RuleStore,
    proposal: Proposal,
    decisions: Sequence[TriageDecision],
    archive: Mapping[str, GatewayEvent],
    org: Sequence[TriageRule],
    since: datetime,
    now: datetime,
) -> Proposal:
    """案を、いまの有効な版と比べて再生し、結果を案に付けて保存する。"""
    base = read_project_rules(store, proposal.project_id, org)
    if base.version != proposal.base_version:
        raise StaleProposal(
            f"案の base {proposal.base_version} がもう有効ではない（いまは {base.version}）。"
            "案を作り直す"
        )
    validate_project_rules(proposal.rules, org)
    candidate = ProjectRules(
        proposal.project_id, rules_version(proposal.rules), tuple(proposal.rules)
    )
    report = replay(proposal.project_id, decisions, archive, org, base, candidate, since, now)
    evaluated = proposal.model_copy(update={"shadow": report, "status": "evaluated"})
    store.put_proposal(evaluated)
    return evaluated


def activate(
    store: RuleStore,
    members: MemberReader,
    activate_role: Role,
    project_id: str,
    proposal_id: str,
    actor_id: str,
    reason: str,
    now: datetime,
    *,
    accept_quieting: bool = False,
) -> ActiveRules:
    """案を有効にする。権限、base と影の評価の対応、静かにする変更の確認を、この順に確かめる。"""
    require_role(members, activate_role, project_id, actor_id)
    proposal = store.get_proposal(project_id, proposal_id)
    if proposal is None:
        raise RuleError(f"案 {proposal_id} がない（project={project_id}）")
    if proposal.status == "activated":
        raise RuleError(f"案 {proposal_id} はすでに有効にした")
    active = store.get_active(project_id)
    current = active.version if active else None
    if proposal.base_version != current:
        raise StaleProposal(
            f"案の base {proposal.base_version} がもう有効ではない（いまは {current}）。評価し直す"
        )
    shadow = proposal.shadow
    if (
        shadow is None
        or shadow.base_version != current
        or shadow.candidate_version != proposal.candidate_version
        or proposal.candidate_version != rules_version(proposal.rules)
    ):
        raise NotEvaluated("この base と候補に対する影の評価がない。先に shadow を実行する")
    if shadow.caution and not accept_quieting:
        raise QuietingNotAcknowledged(
            f"緊急度の高い wake が静かになるイベントが {shadow.caution} 件ある。"
            "確認したうえで --accept-quieting を付ける"
        )

    version = store.put_version(
        RuleVersion(
            id=f"v-{proposal.candidate_version}",
            project_id=project_id,
            version=proposal.candidate_version,
            rules=proposal.rules,
            parent=current,
            origin="proposal",
            proposal_id=proposal.id,
            created_by=actor_id,
            created_at=now,
        )
    )
    entry = Activation(
        kind="activate",
        at=now,
        by=actor_id,
        from_version=current,
        to_version=version.version,
        reason=reason,
        proposal_id=proposal.id,
    )
    switched = _switch(store, project_id, active, version.version, entry)
    store.put_proposal(proposal.model_copy(update={"status": "activated"}))
    return switched


def rollback(
    store: RuleStore,
    members: MemberReader,
    activate_role: Role,
    project_id: str,
    to_version: str | None,
    actor_id: str,
    reason: str,
    now: datetime,
) -> ActiveRules:
    """有効な版の印を、前の版（または指定した版）に戻す。版は消さない。影の評価は通さない。"""
    require_role(members, activate_role, project_id, actor_id)
    active = store.get_active(project_id)
    if active is None:
        raise RuleError(f"{project_id} には有効な版がない")
    target = to_version or active.previous_version()
    if target is None:
        raise RuleError("戻り先の版がない（履歴に前の版がない。--to で版を指定する）")
    if target == active.version:
        raise RuleError(f"版 {target} はいま有効")
    if store.get_version(project_id, target) is None:
        raise RuleError(f"版 {target} がない（project={project_id}）")
    entry = Activation(
        kind="rollback",
        at=now,
        by=actor_id,
        from_version=active.version,
        to_version=target,
        reason=reason,
    )
    return _switch(store, project_id, active, target, entry)


def _switch(
    store: RuleStore,
    project_id: str,
    active: ActiveRules | None,
    to_version: str,
    entry: Activation,
) -> ActiveRules:
    """印を切り替える。読んだあとに別の操作が印を書き換えていたら RuleConflict。"""
    if active is None:
        return store.create_active(
            ActiveRules(project_id=project_id, version=to_version, history=[entry])
        )
    changed = active.model_copy(update={"version": to_version, "history": [*active.history, entry]})
    try:
        return store.replace_active(changed)
    except RuleConflict:
        log.warning("有効な版の印が読んだあとに書き換えられた project=%s", project_id)
        raise
