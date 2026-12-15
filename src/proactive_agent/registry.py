"""config/ の YAML（ソース登録簿、担当割り当て、組織のルール）を読む。

3つとも Git の YAML である。プロジェクトのルール（project と learned の層）は M6 から Cosmos DB に
版で置く（rulestore.py）。YAML の `projects` は、`demo/rules/` の seed の元にだけ残る。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict

from proactive_agent.gateway import SourceRegistry
from proactive_agent.github_target import scopes_by_project
from proactive_agent.memory import MemoryScope
from proactive_agent.rules import Assignment, RuleSet, TriageRule, rules_version

CONFIG_DIR_ENV = "PROACTIVE_AGENT_CONFIG_DIR"
DEFAULT_CONFIG_DIR = "config"


@dataclass(frozen=True)
class Config:
    sources: SourceRegistry
    assignments: list[Assignment]
    ruleset: RuleSet


class _OrgRulesFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org: list[TriageRule] = []


class ProjectRulesFile(BaseModel):
    """demo/rules/<project>.yaml。プロジェクトのルールの全体（seed と、人の案の元）。"""

    model_config = ConfigDict(extra="forbid")

    rules: list[TriageRule]


def config_dir_from_env() -> Path:
    return Path(os.environ.get(CONFIG_DIR_ENV, DEFAULT_CONFIG_DIR))


def load_config(directory: Path) -> Config:
    sources = SourceRegistry.model_validate(_read(directory / "sources.yaml"))
    assignments = [
        Assignment.model_validate(a) for a in _read(directory / "assignments.yaml")["assignments"]
    ]
    for a in assignments:
        MemoryScope(a.tenant_id, a.project_id)  # memory の名前に使える ID かを、読み込みで確かめる
        if a.source not in sources.sources:
            raise ValueError(f"{a.assignment_id}: 送り元 {a.source} がソース登録簿にない")
    scopes_by_project(
        assignments
    )  # github の実行先の食い違いと、repo の二重の担当を、読み込みで確かめる
    return Config(sources, assignments, load_ruleset(_read(directory / "rules.yaml")))


def load_ruleset(raw: dict[str, Any]) -> RuleSet:
    """組織のルールを検証する。版は正規化した内容の SHA-256 の先頭12桁（書式では変わらない）。"""
    body = _OrgRulesFile.model_validate(raw)
    for rule in body.org:
        if rule.layer != "org":
            raise ValueError(f"{rule.rule_id}: layer が置かれた場所（org）と違う")
    rule_ids = [rule.rule_id for rule in body.org]
    if len(rule_ids) != len(set(rule_ids)):
        raise ValueError("rule_id が重複している")
    return RuleSet(version=rules_version(body.org), org=body.org)


def load_project_rules_file(path: Path) -> list[TriageRule]:
    """プロジェクトのルールの YAML を読む。org のルールとの重複は、版にする側が検査する。"""
    return ProjectRulesFile.model_validate(_read(path)).rules


def _read(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as f:
        loaded = yaml.safe_load(f)
    if not isinstance(loaded, dict):
        raise ValueError(f"{path} はマッピングではない")
    return loaded
