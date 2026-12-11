"""config/ の YAML（ソース登録簿、担当割り当て、ルール）を読む。

M2 では3つとも Git の YAML である。プロジェクトのルールを Cosmos DB に置くのは M6。
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel

from proactive_agent.gateway import SourceRegistry
from proactive_agent.memory import MemoryScope
from proactive_agent.rules import Assignment, RuleSet, TriageRule

CONFIG_DIR_ENV = "PROACTIVE_AGENT_CONFIG_DIR"
DEFAULT_CONFIG_DIR = "config"


@dataclass(frozen=True)
class Config:
    sources: SourceRegistry
    assignments: list[Assignment]
    ruleset: RuleSet


class _RulesFile(BaseModel):
    org: list[TriageRule] = []
    projects: dict[str, list[TriageRule]] = {}


def config_dir_from_env() -> Path:
    return Path(os.environ.get(CONFIG_DIR_ENV, DEFAULT_CONFIG_DIR))


def load_config(directory: Path) -> Config:
    sources = SourceRegistry.model_validate(_read(directory / "sources.yaml"))
    assignments = [
        Assignment.model_validate(a) for a in _read(directory / "assignments.yaml")["assignments"]
    ]
    for a in assignments:
        MemoryScope(a.tenant_id, a.project_id)  # memory の名前に使える ID かを、読み込みで確かめる
    return Config(sources, assignments, load_ruleset(_read(directory / "rules.yaml")))


def load_ruleset(raw: dict[str, Any]) -> RuleSet:
    """版は、検証して正規化した内容の SHA-256 の先頭12桁。コメントや書式を変えても変わらない。"""
    body = _RulesFile.model_validate(raw)
    placed = [("org", r) for r in body.org] + [
        ("project", r) for rules in body.projects.values() for r in rules
    ]
    for expected_layer, rule in placed:
        if rule.layer != expected_layer:
            raise ValueError(f"{rule.rule_id}: layer が置かれた場所（{expected_layer}）と違う")
    rule_ids = [rule.rule_id for _, rule in placed]
    if len(rule_ids) != len(set(rule_ids)):
        raise ValueError("rule_id が重複している")
    canonical = json.dumps(body.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    version = hashlib.sha256(canonical.encode()).hexdigest()[:12]
    return RuleSet(version=version, org=body.org, projects=body.projects)


def _read(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as f:
        loaded = yaml.safe_load(f)
    if not isinstance(loaded, dict):
        raise ValueError(f"{path} はマッピングではない")
    return loaded
