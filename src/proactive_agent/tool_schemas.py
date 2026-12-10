"""worker 側ツールの定義。名前、説明、JSON Schema の正本はこのファイル1つ。

hosted agent のコード（agent/main.py）は、デプロイの ZIP にこのファイルを同梱して読む。
そのため標準ライブラリ以外に依存しない。
"""

from __future__ import annotations

from typing import Any

TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "memory_read": {
        "description": (
            "Read one memory file of the current project. Returns the file text, "
            "or an error if the file does not exist. Executed by the worker."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Relative path such as charter.md or notes/decisions.md",
                },
            },
            "required": ["path"],
        },
    },
    "memory_list": {
        "description": (
            "List memory file paths of the current project under a prefix. Executed by the worker."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "prefix": {
                    "type": "string",
                    "description": "Relative directory such as notes/. Empty lists everything.",
                },
            },
        },
    },
    "memory_write": {
        "description": (
            "Create or overwrite one memory file of the current project. "
            "charter.md is read-only and cannot be written. Executed by the worker."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative path such as notes/a.md"},
                "content": {"type": "string", "description": "Full new text of the file"},
            },
            "required": ["path", "content"],
        },
    },
}
