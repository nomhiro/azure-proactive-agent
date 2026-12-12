"""模擬の GitHub（設計書 18章）。M5 では、承認した書き込みは本物の GitHub ではなくここに記録する。

Cosmos DB の `github_sim`（/repo）に、id = call_id の文書を「なければ作る」。同じ call_id で
何度呼ばれても書き込みは1回で、2回目以降は最初に書いた文書の出力をそのまま返す。
本物の GitHub（M7）には冪等キーがないので、実行の直後、記録の前に落ちる窓では少なくとも1回になる。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from azure.cosmos import ContainerProxy
from azure.cosmos.exceptions import CosmosResourceExistsError

GITHUB_SIM = "github_sim"


def _output(tool: str, arguments: dict[str, Any], call_id: str) -> str:
    target = f"{arguments['repo']}#{arguments['number']}"
    if tool == "github_comment":
        return f"Done. The comment was posted to {target} (simulated GitHub, record {call_id})."
    assignees = ", ".join(arguments["assignees"])
    return (
        f"Done. The assignees of {target} were set to {assignees} "
        f"(simulated GitHub, record {call_id})."
    )


class CosmosSimulatedGitHub:
    def __init__(self, container: ContainerProxy) -> None:
        self._container = container

    def execute(self, call_id: str, tool: str, arguments: dict[str, Any]) -> str:
        document = {
            "id": call_id,
            "repo": arguments["repo"],
            "tool": tool,
            "arguments": arguments,
            "output": _output(tool, arguments, call_id),
            "created_at": datetime.now(UTC).isoformat(),
        }
        try:
            self._container.create_item(document)
        except CosmosResourceExistsError:
            # すでに実行している。最初の文書の出力を返すので、やり直しても同じ出力になる。
            document = self._container.read_item(call_id, partition_key=arguments["repo"])
        return document["output"]

    def rows(self, repo: str | None = None) -> list[dict[str, Any]]:
        """確認用。書き込んだ文書の一覧。"""
        if repo is None:
            return list(
                self._container.query_items("SELECT * FROM c", enable_cross_partition_query=True)
            )
        return list(
            self._container.query_items(
                "SELECT * FROM c WHERE c.repo = @repo",
                parameters=[{"name": "@repo", "value": repo}],
                partition_key=repo,
            )
        )
