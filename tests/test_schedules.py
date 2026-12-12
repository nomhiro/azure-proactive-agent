from pathlib import Path

import pytest

from fakes import REPO_ROOT
from proactive_agent.schedules import load_schedules


def write(tmp_path: Path, body: str) -> Path:
    (tmp_path / "schedules.yaml").write_text(body, encoding="utf-8")
    return tmp_path


def test_the_real_config_has_the_weekday_morning_brief_in_tokyo_for_the_two_briefing_projects():
    schedules = load_schedules(REPO_ROOT / "config")
    assert {(s.project_id, s.timer_id) for s in schedules.specs} == {
        ("checkout-demo", "sched-morning-brief"),
        ("demo", "sched-morning-brief"),
    }
    for brief in schedules.specs:
        assert (brief.cron, brief.timezone, brief.include_pending) == (
            "0 9 * * 1-5",
            "Asia/Tokyo",
            True,
        )
        assert str(schedules.timezone_of(brief.project_id)) == "Asia/Tokyo"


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
