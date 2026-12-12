"""Triage が、プロジェクトの有効な版のルールを読む（設計書 4.2、19章）。

有効な版の印（Cosmos DB の `rulesets` の active）をプロジェクトごとに短い間隔で読み直す。
版の中身は変わらないので、印が指す版が変わったときだけ読む。デプロイなしで、有効化と切り戻しが効く。

読めない、または検査に通らないときは、最後に読めた版を使い続けて警告する。一度も読めていない
プロジェクトでは例外にする（Triage はメッセージを放棄して再配信に任せる）。印がない
プロジェクトは、プロジェクトのルールなしとして扱う（組織のルールとモデルだけ）。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from proactive_agent.rule_admin import load_version
from proactive_agent.rules import ProjectRules, TriageRule
from proactive_agent.rulestore import RuleStore

log = logging.getLogger(__name__)

DEFAULT_TTL_SECONDS = 30.0


class RulesUnavailable(Exception):
    """プロジェクトのルールを一度も読めていない。"""


@dataclass
class _Entry:
    rules: ProjectRules
    checked_at: float


class CachedProjectRules:
    """`ProjectRulesSource`。ttl 秒より古い印は、次の `get` と `refresh_due` で読み直す。"""

    def __init__(
        self,
        store: RuleStore,
        org: Sequence[TriageRule],
        *,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store = store
        self._org = list(org)
        self._ttl = ttl_seconds
        self._clock = clock
        self._entries: dict[str, _Entry] = {}

    def get(self, project_id: str) -> ProjectRules:
        entry = self._entries.get(project_id)
        if entry is None or self._clock() - entry.checked_at >= self._ttl:
            entry = self._reload(project_id, entry)
        return entry.rules

    def refresh_due(self) -> None:
        """読んだことのあるプロジェクトのうち、古いものを読み直す。受信の待ち時間のたびに呼ぶ。

        メッセージが来ない間も、有効化と切り戻しを読み直すため（Triage は 0 まで縮むので、
        動いている間だけ意味がある）。
        """
        for project_id, entry in list(self._entries.items()):
            if self._clock() - entry.checked_at >= self._ttl:
                self._reload(project_id, entry)

    def _reload(self, project_id: str, previous: _Entry | None) -> _Entry:
        try:
            rules = self._read(project_id, previous.rules if previous else None)
        except Exception as e:
            if previous is None:
                raise RulesUnavailable(
                    f"project={project_id} のルールを読めず、最後に読めた版もない: {e}"
                ) from e
            log.warning(
                "project=%s のルールを読めない。最後に読めた版 %s を使い続ける: %s",
                project_id,
                previous.rules.version,
                e,
            )
            rules = previous.rules
        entry = _Entry(rules, self._clock())
        self._entries[project_id] = entry
        return entry

    def _read(self, project_id: str, previous: ProjectRules | None) -> ProjectRules:
        active = self._store.get_active(project_id)
        if active is None:
            rules = ProjectRules(project_id, None)
        elif previous is not None and previous.version == active.version:
            rules = previous  # 版は変わらないので、中身は読み直さない
        else:
            rules = load_version(self._store, project_id, active.version, self._org)
        if previous is None or previous.version != rules.version:
            log.info(
                "プロジェクトのルールを読んだ project=%s version=%s 前=%s",
                project_id,
                rules.version,
                previous.version if previous else "(初回)",
            )
        return rules
