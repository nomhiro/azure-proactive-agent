"""プロジェクトのルールの運用（M6、設計書 19章）。案を作り、影の評価をして、有効にし、切り戻す。

プロジェクトのルール（project と learned の層）は Cosmos DB の rulesets に版で置く。組織のルールは
Git（config/rules.yaml の org）のままで、ここでは触らない。自分の Entra ID（az login）で入る。

  seed              demo/rules/<project>.yaml を、最初の版として置いて有効にする（移行。一度だけ）
  seed-check        有効な版のルールが、元の YAML のルールと同じ内容、同じ順番かを確かめる
                    （--from-ref <ref>:config/rules.yaml は、移行前の YAML の projects を読む）
  propose-from-yaml YAML（ルールの全体）から、人の案を作る
  propose-from-log  判断ログの集計から、learned のルールの案を作り、影の評価を付ける（決まった計算）
  shadow            案を、いまの有効な版と比べて、判断ログを再生する。変わるイベントの一覧を出す
  activate          案を有効にする。members で rules_activate のロールを持つ人だけ
  rollback          有効な版を前の版（または --to の版）に戻す。影の評価は通さない
  show              有効な版、履歴、版、案を出す

人の ID（oid）は先頭の数文字だけ表示する。操作する人は az login の本人で、実行のたびに引く。

使い方:
  uv run python scripts/rules.py seed --project verify-m6
  uv run python scripts/rules.py propose-from-yaml --project verify-m6 \
      --file demo/rules/verify-m6-v2.yaml
  uv run python scripts/rules.py shadow --project verify-m6 --proposal prop-...
  uv run python scripts/rules.py activate --project verify-m6 --proposal prop-... --reason "..."
  uv run python scripts/rules.py rollback --project verify-m6 --reason "..."
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml
from azure.identity import DefaultAzureCredential

from proactive_agent.approvals import load_approvals, mask_actor
from proactive_agent.config import CosmosSettings, load_azd_env
from proactive_agent.identity import signed_in_oid
from proactive_agent.proposals import (
    DEFAULT_EXPIRY_DAYS,
    DEFAULT_MIN_CONFIDENCE,
    DEFAULT_MIN_COUNT,
    DEFAULT_WINDOW_DAYS,
    AggregationParams,
    NoChange,
    aggregate,
    make_proposal,
)
from proactive_agent.registry import (
    config_dir_from_env,
    load_config,
    load_project_rules_file,
)
from proactive_agent.rule_admin import (
    RuleError,
    activate,
    evaluate,
    read_project_rules,
    rollback,
    seed,
)
from proactive_agent.rules import ProjectRules, TriageRule, rules_version
from proactive_agent.rulestore import Proposal, RuleConflict
from proactive_agent.shadow import ShadowReport, Verdict
from proactive_agent.store import Containers
from proactive_agent.tools import GATED_TOOLS

DEMO_RULES = Path(__file__).resolve().parent.parent / "demo" / "rules"


def say(message: str = "") -> None:
    print(message, flush=True)


def describe(v: Verdict) -> str:
    if v.by == "undetermined":
        return "未定（モデルに回る）"
    via = v.rule_id or ("モデル" if v.by == "model" else "-")
    return f"{v.decision}/{v.urgency}（{via}）"


def print_report(report: ShadowReport, rows_limit: int = 50) -> None:
    say(
        f"影の評価 project={report.project_id} base={report.base_version} "
        f"candidate={report.candidate_version} since={report.since:%Y-%m-%d %H:%M}Z"
    )
    say(
        f"  再生 {report.replayed} 件、再生できない（本文がない）{report.unreplayable} 件、"
        f"判断が変わる {len(report.changed)} 件"
    )
    say(
        f"  モデル→ルール {report.model_to_rule} 件、ルール→未定 {report.rule_to_model} 件、"
        f"静かになる {report.quieting} 件（うち要注意 {report.caution} 件）"
    )
    for row in report.changed[:rows_limit]:
        flag = "【要注意】" if row.caution else ("（静かになる）" if row.quieting else "")
        say(f"  - {row.event_key} {row.event_type} {flag}")
        say(f"      記録: {describe(row.recorded)}")
        say(f"      base: {describe(row.base)}")
        say(f"      候補: {describe(row.candidate)}")
    if len(report.changed) > rows_limit:
        say(f"  …ほか {len(report.changed) - rows_limit} 件")


def print_proposal(p: Proposal) -> None:
    say(
        f"案 {p.id} status={p.status} origin={p.origin} base={p.base_version} "
        f"candidate={p.candidate_version} ルール {len(p.rules)} 件"
    )
    for e in p.evidence:
        say(
            f"  根拠 {e.event_type}: {e.decision} が {e.count} 件、"
            f"確率の平均 {e.mean_probability}、"
            f"数えなかった {e.excluded} 件（{e.since:%m-%d}〜{e.until:%m-%d}）"
        )


class Env:
    def __init__(self) -> None:
        load_azd_env()
        self.containers = Containers(CosmosSettings.from_env(), DefaultAzureCredential())
        self.config = load_config(config_dir_from_env())
        self.org = self.config.ruleset.org
        self.activate_role = load_approvals(config_dir_from_env(), GATED_TOOLS).rules_activate

    def base(self, project: str) -> ProjectRules:
        return read_project_rules(self.containers.rules, project, self.org)

    def run_shadow(self, proposal: Proposal, days: int, now: datetime) -> Proposal:
        since = now - timedelta(days=days)
        query = self.containers.decisions.for_project_since(proposal.project_id, since)
        keys = {d.event_key for d in query.items}
        archive = self.containers.archive.get_many(keys)
        say(
            f"判断ログの問い合わせ（パーティションをまたぐ）: {len(query.items)} 件、"
            f"{query.pages} ページ、{query.request_charge:.2f} RU。"
            f"控えの読み取り {len(keys)} 件（見つかった {len(archive)} 件）"
        )
        evaluated = evaluate(
            self.containers.rules, proposal, query.items, archive, self.org, since, now
        )
        assert evaluated.shadow is not None
        print_report(evaluated.shadow)
        return evaluated


def cmd_seed(env: Env, args: argparse.Namespace) -> None:
    path = Path(args.file) if args.file else DEMO_RULES / f"{args.project}.yaml"
    rules = load_project_rules_file(path)
    version, created = seed(env.containers.rules, args.project, rules, env.org, datetime.now(UTC))
    say(
        f"{'置いて有効にした' if created else 'すでに有効（変更なし）'}: {args.project} "
        f"version={version.version} ルール {len(rules)} 件（{path.name}）"
    )


def git_rules(spec: str, project: str) -> list[TriageRule]:
    """`<ref>:<path>` の YAML の projects[project] を、git から読む（移行前の rules.yaml）。"""
    text = subprocess.run(
        ["git", "show", spec], check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout
    raw = yaml.safe_load(text)["projects"][project]
    return [TriageRule.model_validate(r) for r in raw]


def cmd_seed_check(env: Env, args: argparse.Namespace) -> None:
    expected = git_rules(args.from_ref, args.project) if args.from_ref else None
    if expected is None:
        expected = load_project_rules_file(Path(args.file or DEMO_RULES / f"{args.project}.yaml"))
    active = env.base(args.project)
    same = list(active.rules) == expected  # モデルとして、順番も含めて比べる
    source = args.from_ref or args.file or f"demo/rules/{args.project}.yaml"
    say(
        f"{'一致' if same else '不一致'}: Cosmos DB の有効な版 {active.version}"
        f"（ルール {len(active.rules)} 件）と {source}（{len(expected)} 件、"
        f"版 {rules_version(expected)}）"
    )
    if not same:
        sys.exit(1)


def cmd_propose_from_yaml(env: Env, args: argparse.Namespace) -> None:
    rules = load_project_rules_file(Path(args.file))
    base = env.base(args.project)
    try:
        proposal = make_proposal(
            args.project,
            base,
            rules,
            env.org,
            origin="human",
            created_by=signed_in_oid(),
            now=datetime.now(UTC),
        )
    except NoChange as e:
        sys.exit(str(e))
    existing = env.containers.rules.get_proposal(args.project, proposal.id)
    if existing is not None:
        proposal = existing
        say("同じ案がすでにある")
    else:
        env.containers.rules.put_proposal(proposal)
    print_proposal(proposal)


def cmd_propose_from_log(env: Env, args: argparse.Namespace) -> None:
    now = datetime.now(UTC)
    params = AggregationParams(args.days, args.min_count, args.min_confidence, args.expiry_days)
    base = env.base(args.project)
    since = now - timedelta(days=args.days)
    query = env.containers.decisions.for_project_since(args.project, since)
    say(
        f"集計 project={args.project} 期間 {args.days} 日、{args.min_count} 件以上、"
        f"確率の平均 {args.min_confidence} 以上、判断ログ {len(query.items)} 件"
    )
    candidates = aggregate(args.project, query.items, base, params, now)
    if not candidates:
        say("案になる種類のイベントはなかった")
        return
    for candidate in candidates:
        proposal = make_proposal(
            args.project,
            base,
            candidate.rules,
            env.org,
            origin="aggregation",
            created_by="aggregation",
            now=now,
            evidence=[candidate.evidence],
        )
        env.containers.rules.put_proposal(proposal)
        print_proposal(proposal)
        env.run_shadow(proposal, args.days, now)


def cmd_shadow(env: Env, args: argparse.Namespace) -> None:
    proposal = env.containers.rules.get_proposal(args.project, args.proposal)
    if proposal is None:
        sys.exit(f"案 {args.proposal} がない")
    print_proposal(proposal)
    env.run_shadow(proposal, args.days, datetime.now(UTC))


def cmd_activate(env: Env, args: argparse.Namespace) -> None:
    actor = signed_in_oid()
    active = activate(
        env.containers.rules,
        env.containers.members,
        env.activate_role,
        args.project,
        args.proposal,
        actor,
        args.reason,
        datetime.now(UTC),
        accept_quieting=args.accept_quieting,
    )
    say(f"有効にした: {args.project} version={active.version} by={mask_actor(actor)}")


def cmd_rollback(env: Env, args: argparse.Namespace) -> None:
    actor = signed_in_oid()
    active = rollback(
        env.containers.rules,
        env.containers.members,
        env.activate_role,
        args.project,
        args.to,
        actor,
        args.reason,
        datetime.now(UTC),
    )
    say(f"切り戻した: {args.project} version={active.version} by={mask_actor(actor)}")


def cmd_show(env: Env, args: argparse.Namespace) -> None:
    store = env.containers.rules
    active = store.get_active(args.project)
    if active is None:
        say(f"{args.project}: 有効な版の印がない（プロジェクトのルールなし）")
    else:
        say(f"{args.project}: 有効な版 {active.version}（印を書いた時刻 _ts={active.written_ts}）")
        for h in active.history:
            say(
                f"  {h.at:%m-%d %H:%M:%S}Z {h.kind:8} {h.from_version} → {h.to_version} "
                f"by={mask_actor(h.by) if h.by != 'seed' else 'seed'} {h.reason}"
            )
    for v in store.list_versions(args.project):
        say(
            f"  版 {v.version} origin={v.origin} parent={v.parent} ルール {len(v.rules)} 件 "
            f"{[r.rule_id for r in v.rules]}"
        )
    for p in store.list_proposals(args.project):
        print_proposal(p)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=sorted(COMMANDS))
    parser.add_argument("--project", required=True)
    parser.add_argument("--file", help="seed と propose-from-yaml の YAML")
    parser.add_argument("--from-ref", help="seed-check: 移行前の YAML を git から（<ref>:<path>）")
    parser.add_argument("--proposal", help="案の ID（prop-…）")
    parser.add_argument("--to", help="rollback の戻り先の版（省くと前の版）")
    parser.add_argument("--reason", default="", help="activate と rollback の理由（必須）")
    parser.add_argument("--accept-quieting", action="store_true", help="静かになる変更を確認した")
    parser.add_argument("--days", type=int, default=DEFAULT_WINDOW_DAYS, help="集計と再生の期間")
    parser.add_argument("--min-count", type=int, default=DEFAULT_MIN_COUNT)
    parser.add_argument("--min-confidence", type=float, default=DEFAULT_MIN_CONFIDENCE)
    parser.add_argument("--expiry-days", type=int, default=DEFAULT_EXPIRY_DAYS)
    args = parser.parse_args()
    if args.command in ("shadow", "activate") and not args.proposal:
        parser.error(f"{args.command} には --proposal が要る")
    if args.command in ("activate", "rollback") and not args.reason.strip():
        parser.error(f"{args.command} には --reason が要る")
    if args.command == "propose-from-yaml" and not args.file:
        parser.error("propose-from-yaml には --file が要る")

    try:
        COMMANDS[args.command](Env(), args)
    except (RuleError, RuleConflict) as e:
        sys.exit(f"断った: {type(e).__name__}: {e}")


COMMANDS = {
    "seed": cmd_seed,
    "seed-check": cmd_seed_check,
    "propose-from-yaml": cmd_propose_from_yaml,
    "propose-from-log": cmd_propose_from_log,
    "shadow": cmd_shadow,
    "activate": cmd_activate,
    "rollback": cmd_rollback,
    "show": cmd_show,
}


if __name__ == "__main__":
    main()
