"""hosted agent `proactive-agent` の新しい version をコードからデプロイする。

agent/main.py、agent/requirements.txt、src/proactive_agent/tool_schemas.py を ZIP にして、
Foundry のリモートビルドに渡す。ツールの集合を変えたときも、この script で新しい version を作る。

使い方: uv run python scripts/deploy_agent.py [--idle-timeout-seconds 120]
"""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import sys
import time
import zipfile
from pathlib import Path

from azure.ai.projects import AIProjectClient
from azure.ai.projects.models import (
    CodeConfiguration,
    HostedAgentDefinition,
    ProtocolVersionRecord,
    SessionConfiguration,
)
from azure.identity import DefaultAzureCredential

from proactive_agent.config import DEFAULT_AGENT_NAME, Settings, load_azd_env

ROOT = Path(__file__).resolve().parent.parent
ZIP_FILES = {
    "main.py": ROOT / "agent" / "main.py",
    "requirements.txt": ROOT / "agent" / "requirements.txt",
    "tool_schemas.py": ROOT / "src" / "proactive_agent" / "tool_schemas.py",
}


def build_zip() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, path in ZIP_FILES.items():
            archive.write(path, name)
    return buffer.getvalue()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--idle-timeout-seconds", type=int, default=120)
    args = parser.parse_args()

    load_azd_env()
    settings = Settings.from_env()
    model = os.environ["AZURE_FOUNDRY_MODEL_DEPLOYMENT_NAME"]
    data = build_zip()
    project = AIProjectClient(
        endpoint=settings.foundry_project_endpoint, credential=DefaultAzureCredential()
    )
    created = project.agents.create_version_from_code(
        agent_name=DEFAULT_AGENT_NAME,
        definition=HostedAgentDefinition(
            cpu="0.25",
            memory="0.5Gi",
            code_configuration=CodeConfiguration(
                runtime="python_3_13",
                entry_point=["python", "main.py"],
                dependency_resolution="remote_build",
            ),
            protocol_versions=[ProtocolVersionRecord(protocol="responses", version="2.0.0")],
            environment_variables={
                "AZURE_AI_MODEL_DEPLOYMENT_NAME": model,
                "PYTHONNOUSERSITE": "1",
            },
            # 止め忘れた session の課金を短く切る。run の最後には worker が明示的に止める。
            session_configuration=SessionConfiguration(
                idle_timeout_seconds=args.idle_timeout_seconds
            ),
        ),
        code=("agent-code.zip", data, "application/zip"),
        code_zip_sha256=hashlib.sha256(data).hexdigest(),
        description="M4: memory、フォローアップ、チャット投稿のツールを worker に返すエージェント",
    )
    print(f"version {created.version} を作った。ビルドを待つ")
    while True:
        version = project.agents.get_version(
            agent_name=DEFAULT_AGENT_NAME, agent_version=created.version
        )
        print(version["status"], version.get("error") or "")
        if version["status"] == "active":
            return 0
        if version["status"] == "failed":
            return 1
        time.sleep(10)


if __name__ == "__main__":
    sys.exit(main())
