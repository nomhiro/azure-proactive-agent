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
    "post_message": {
        "description": (
            "Post a message to the project's chat channel, in the thread named by thread_key. "
            "Use it only when the members should hear something; finishing a run without posting "
            "is normal. The message is queued and delivered after this run succeeds, so you do not "
            "see it in the thread yet. Up to 10 posts per run. Executed by the worker."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "thread_key": {
                    "type": "string",
                    "description": (
                        "Topic key, 1 to 64 characters of lowercase letters, digits and hyphens, "
                        "starting with a letter or digit, such as ci-checkout-web-main or "
                        "pr-checkout-web-142. The same key continues the same thread. "
                        "Call list_threads first and reuse an existing key for a follow-up."
                    ),
                },
                "text": {
                    "type": "string",
                    "description": "The message for the members, in the language of charter.md",
                },
            },
            "required": ["thread_key", "text"],
        },
    },
    "list_threads": {
        "description": (
            "List the project's recent chat threads, newest activity first, with key, title and "
            "last_message_at. Use it to find the key of an existing topic before post_message. "
            "Executed by the worker."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "How many threads to return (default 10, at most 30)",
                },
            },
        },
    },
    "github_comment": {
        "description": (
            "Write a comment on an issue or pull request of one of the project's repositories. "
            "This changes GitHub, so a person with the approver role must approve it first. "
            "Calling it does not run it: the worker shows an approval card with your exact "
            "arguments in the chat thread named by thread_key, and the run ends after this turn. "
            "When a person decides, you get the result (or the rejection) in a later turn. "
            "Use one call per comment and put the whole comment in body."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "repo": {
                    "type": "string",
                    "description": "owner/name of one of the project's repositories (charter.md)",
                },
                "number": {"type": "integer", "description": "Issue or pull request number"},
                "body": {"type": "string", "description": "The full comment text"},
                "thread_key": {
                    "type": "string",
                    "description": (
                        "Chat thread for the approval card, same format as post_message. For a "
                        "member_message use exactly the thread_key of the event."
                    ),
                },
            },
            "required": ["repo", "number", "body", "thread_key"],
        },
    },
    "github_set_assignees": {
        "description": (
            "Set the assignees of an issue or pull request of one of the project's repositories "
            "(replaces the current assignees). This changes GitHub, so a person with the approver "
            "role must approve it first. Calling it does not run it: the worker shows an approval "
            "card with your exact arguments in the chat thread named by thread_key, and the run "
            "ends after this turn. When a person decides, you get the result (or the rejection) "
            "in a later turn."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "repo": {
                    "type": "string",
                    "description": "owner/name of one of the project's repositories (charter.md)",
                },
                "number": {"type": "integer", "description": "Issue or pull request number"},
                "assignees": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "GitHub logins, 1 to 10",
                },
                "thread_key": {
                    "type": "string",
                    "description": (
                        "Chat thread for the approval card, same format as post_message. For a "
                        "member_message use exactly the thread_key of the event."
                    ),
                },
            },
            "required": ["repo", "number", "assignees", "thread_key"],
        },
    },
}
