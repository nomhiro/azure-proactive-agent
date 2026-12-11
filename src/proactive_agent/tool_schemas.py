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
    "followup_set": {
        "description": (
            "Set a follow-up for the current project: a reminder that wakes you at due_at with "
            "your note, so you can check on something later (for example whether a reviewer "
            "replied). due_at must be between 1 minute and 30 days from now and must carry a "
            "timezone offset. Returns the timer_id. Executed by the worker."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "due_at": {
                    "type": "string",
                    "description": "ISO 8601 time with offset, such as 2026-12-12T09:00:00+09:00",
                },
                "note": {
                    "type": "string",
                    "description": (
                        "What to check or do when you wake up. Write it so a future run, "
                        "which remembers nothing else, can act on it."
                    ),
                },
            },
            "required": ["due_at", "note"],
        },
    },
    "followup_cancel": {
        "description": (
            "Cancel an active follow-up of the current project so it never wakes you. "
            "Executed by the worker."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "timer_id": {"type": "string", "description": "The id followup_set returned"},
            },
            "required": ["timer_id"],
        },
    },
    "followup_list": {
        "description": (
            "List the active follow-ups of the current project, soonest first, with timer_id, "
            "due_at and note. Executed by the worker."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
}
