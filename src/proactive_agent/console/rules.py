"""運用コンソールのルールの画面（M6 の単位 B、設計書 19.8）。

有効な版と履歴、案と影の評価の結果を見せ、影の評価の再実行、有効化、切り戻しのボタンを持つ。
確認はここで作り直さない。有効化と切り戻しは `rule_admin.activate` と `rule_admin.rollback` を
そのまま呼ぶ。ロール、base の食い違い、影の評価の有無、静かにする変更の確認は、その関数が断る。
断られた理由は、ページに出す。操作する人は az login の本人の oid で、押すたびに引く。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from proactive_agent.approvals import MemberReader, Role, mask_actor
from proactive_agent.gateway import GatewayEvent
from proactive_agent.proposals import DEFAULT_WINDOW_DAYS
from proactive_agent.rule_admin import (
    ActivationDenied,
    RuleError,
    activate,
    evaluate,
    read_project_rules,
    rollback,
)
from proactive_agent.rules import TriageRule
from proactive_agent.rulestore import SEED_ACTOR, ActiveRules, Proposal, RuleConflict, RuleStore
from proactive_agent.shadow import Verdict
from proactive_agent.store import DecisionQuery

# 完了の表示。画面の URL に載せるのはこの種類の名前だけで、文は載せない。
DONE_MESSAGES = {
    "evaluated": "影の評価をやり直した",
    "activated": "案を有効にした",
    "rolledback": "切り戻した",
}


class DecisionSource(Protocol):
    def for_project_since(self, project_id: str, since: datetime) -> DecisionQuery: ...


class ArchiveSource(Protocol):
    def get_many(self, event_keys: Iterable[str]) -> Mapping[str, GatewayEvent]: ...


@dataclass(frozen=True)
class ProposalView:
    proposal: Proposal
    added: list[str]  # 案の base のルールになくて、候補にあるルールの id
    removed: list[str]


@dataclass(frozen=True)
class RulesView:
    project_id: str
    active: ActiveRules | None
    rules: tuple[TriageRule, ...]
    rules_error: str | None  # 有効な版の内容が読めない（印はあるのに版がない、検査に通らない）
    proposals: list[ProposalView]  # 新しい案が先
    rollback_targets: list[str]  # 履歴に出てくる、いまと違う版。新しいものが先


class RuleDesk:
    """画面の下で、unit A の関数を呼ぶ。"""

    def __init__(
        self,
        store: RuleStore,
        members: MemberReader,
        decisions: DecisionSource,
        archive: ArchiveSource,
        org: Sequence[TriageRule],
        activate_role: Role,
        actor: Callable[[], str],
        projects: Sequence[str],
        clock: Callable[[], datetime],
    ) -> None:
        self._store = store
        self._members = members
        self._decisions = decisions
        self._archive = archive
        self._org = org
        self._role = activate_role
        self._actor = actor
        self.projects = sorted(set(projects))
        self._clock = clock

    def known(self, project_id: str) -> bool:
        return project_id in self.projects

    def active(self, project_id: str) -> ActiveRules | None:
        return self._store.get_active(project_id)

    def view(self, project_id: str) -> RulesView:
        active = self._store.get_active(project_id)
        rules: tuple[TriageRule, ...] = ()
        error = None
        try:
            rules = read_project_rules(self._store, project_id, self._org).rules
        except (RuleError, ValueError) as e:
            error = str(e)
        proposals = sorted(
            self._store.list_proposals(project_id), key=lambda p: p.created_at, reverse=True
        )
        targets: list[str] = []
        if active is not None:
            for entry in reversed(active.history):
                for version in (entry.to_version, entry.from_version):
                    if version and version != active.version and version not in targets:
                        targets.append(version)
        return RulesView(
            project_id, active, rules, error, [self._proposal_view(p) for p in proposals], targets
        )

    def _proposal_view(self, proposal: Proposal) -> ProposalView:
        base = (
            self._store.get_version(proposal.project_id, proposal.base_version)
            if proposal.base_version
            else None
        )
        before = {r.rule_id for r in base.rules} if base else set()
        after = [r.rule_id for r in proposal.rules]
        return ProposalView(
            proposal,
            added=[i for i in after if i not in before],
            removed=sorted(before - set(after)) if base else [],
        )

    def evaluate(self, project_id: str, proposal_id: str, days: int = DEFAULT_WINDOW_DAYS) -> None:
        proposal = self._store.get_proposal(project_id, proposal_id)
        if proposal is None:
            raise RuleError(f"案 {proposal_id} がない（project={project_id}）")
        now = self._clock()
        since = now - timedelta(days=days)
        query = self._decisions.for_project_since(project_id, since)
        archive = self._archive.get_many({d.event_key for d in query.items})
        evaluate(self._store, proposal, query.items, archive, self._org, since, now)

    def activate(
        self, project_id: str, proposal_id: str, reason: str, accept_quieting: bool
    ) -> None:
        activate(
            self._store,
            self._members,
            self._role,
            project_id,
            proposal_id,
            self._actor(),
            _required(reason),
            self._clock(),
            accept_quieting=accept_quieting,
        )

    def rollback(self, project_id: str, to_version: str, reason: str) -> None:
        rollback(
            self._store,
            self._members,
            self._role,
            project_id,
            to_version or None,
            self._actor(),
            _required(reason),
            self._clock(),
        )


def _required(reason: str) -> str:
    if not reason.strip():
        raise RuleError("理由を書く")
    return reason.strip()


def describe_match(rule: TriageRule) -> str:
    """ルールの match を1行にする（type と、where の条件）。"""
    parts = [f"type={rule.match.type}"]
    for c in rule.match.where:
        operators = c.model_dump(exclude={"path"}, exclude_none=True)
        ((op, value),) = operators.items()
        parts.append(f"{c.path} {op} {value}")
    if rule.collapse is not None:
        keys, minutes = "、".join(rule.collapse.key), rule.collapse.window_minutes
        parts.append(f"まとめる（{keys} が同じ wake を {minutes} 分に1件）")
    return "、".join(parts)


def describe_verdict(v: Verdict) -> str:
    if v.by == "undetermined":
        return "未定（モデルに回る）"
    via = v.rule_id or ("モデル" if v.by == "model" else "-")
    return f"{v.decision}/{v.urgency}（{via}）"


def describe_actor(actor_id: str) -> str:
    return actor_id if actor_id == SEED_ACTOR else mask_actor(actor_id)


def rules_router(desk: RuleDesk, templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()
    templates.env.filters["match"] = describe_match
    templates.env.filters["verdict"] = describe_verdict
    templates.env.filters["actor"] = describe_actor

    def page(request: Request, project_id: str, *, error: str | None = None, status: int = 200):
        done = DONE_MESSAGES.get(request.query_params.get("done", ""))
        return templates.TemplateResponse(
            request,
            "rules.html",
            {
                "project_id": project_id,
                "view": desk.view(project_id),
                "error": error,
                "done": done,
                "days": DEFAULT_WINDOW_DAYS,
            },
            status_code=status,
        )

    def known(project_id: str) -> None:
        if not desk.known(project_id):
            raise HTTPException(404, f"プロジェクト {project_id!r} は担当の割り当てにない")

    def attempt(request: Request, project_id: str, done: str, action: Callable[[], None]):
        """unit A の関数が断ったら、理由を同じ画面に出す。成功したら画面を開き直す。"""
        known(project_id)
        try:
            action()
        except ActivationDenied as e:
            return page(request, project_id, error=f"権限がない: {e}", status=403)
        except (RuleError, RuleConflict, ValueError) as e:
            return page(request, project_id, error=f"{type(e).__name__}: {e}", status=409)
        return RedirectResponse(f"/rules/{project_id}?done={done}", status_code=303)

    @router.get("/rules")
    def rules_index(request: Request):
        rows = [(p, desk.active(p)) for p in desk.projects]
        return templates.TemplateResponse(request, "rules.html", {"projects": rows})

    @router.get("/rules/{project_id}")
    def rules_page(request: Request, project_id: str):
        known(project_id)
        return page(request, project_id)

    @router.post("/rules/{project_id}/evaluate")
    def evaluate_form(
        request: Request,
        project_id: str,
        proposal_id: str = Form(...),
        days: int = Form(DEFAULT_WINDOW_DAYS, ge=1, le=365),
    ):
        return attempt(
            request, project_id, "evaluated", lambda: desk.evaluate(project_id, proposal_id, days)
        )

    @router.post("/rules/{project_id}/activate")
    def activate_form(
        request: Request,
        project_id: str,
        proposal_id: str = Form(...),
        reason: str = Form(""),
        accept_quieting: str = Form(""),
    ):
        return attempt(
            request,
            project_id,
            "activated",
            lambda: desk.activate(project_id, proposal_id, reason, bool(accept_quieting)),
        )

    @router.post("/rules/{project_id}/rollback")
    def rollback_form(
        request: Request,
        project_id: str,
        to_version: str = Form(""),
        reason: str = Form(""),
    ):
        return attempt(
            request,
            project_id,
            "rolledback",
            lambda: desk.rollback(project_id, to_version, reason),
        )

    return router
