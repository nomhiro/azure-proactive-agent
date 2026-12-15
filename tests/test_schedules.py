from pathlib import Path

import pytest

from fakes import REPO_ROOT
from proactive_agent.schedules import load_schedules


def write(tmp_path: Path, body: str) -> Path:
    (tmp_path / "schedules.yaml").write_text(body, encoding="utf-8")
    return tmp_path


def test_the_real_config_has_no_briefs_but_keeps_the_projects_for_the_chat_app():
    # M8 の単位 1 を始めるときに demo と checkout-demo の朝の brief を止めた（設計書 21.14）。
    schedules = load_schedules(REPO_ROOT / "config")
    assert schedules.specs == []
    assert {"demo", "checkout-demo"} <= set(schedules.tenants)
    assert str(schedules.timezone_of("demo")) == "Asia/Tokyo"


def test_project_without_a_timezone_entry_is_utc():
    assert str(load_schedules(REPO_ROOT / "config").timezone_of("unknown")) == "UTC"


@pytest.mark.parametrize(
    "body",
    [
        "projects:\n  demo:\n    tenant_id: t\n    timezone: Mars/Base\n",
        "projects:\n  demo:\n    tenant_id: t\n    timezone: UTC\n    schedules:\n"
        "      - {schedule_id: a, cron: nope, note: x}\n",
        "projects:\n  demo:\n    tenant_id: t\n    timezone: UTC\n    schedules:\n"
        "      - {schedule_id: A_B, cron: '0 9 * * *', note: x}\n",
        "projects:\n  demo:\n    tenant_id: t\n    timezone: UTC\n    schedules:\n"
        "      - {schedule_id: a, cron: '0 9 * * *', note: x}\n"
        "      - {schedule_id: a, cron: '0 10 * * *', note: y}\n",
        "projects:\n  '../x':\n    tenant_id: t\n    timezone: UTC\n",
        "projects:\n  demo:\n    tenant_id: t\n    timezone: UTC\n    extra: 1\n",
    ],
)
def test_a_wrong_config_is_rejected_at_load(tmp_path: Path, body: str):
    with pytest.raises(Exception):  # noqa: B017 - 型は pydantic、ValueError、MemoryAccessError のどれか
        load_schedules(write(tmp_path, body))
