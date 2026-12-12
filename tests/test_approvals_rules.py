"""有効化と切り戻しのロール（M6）。config/approvals.yaml の rules_activate を読む。"""

import pytest

from fakes import real_policy
from proactive_agent.approvals import parse_approvals
from proactive_agent.tools import GATED_TOOLS

BASE = {
    "roles": ["leader", "pm"],
    "defaults": {tool: "leader" for tool in GATED_TOOLS},
}


def test_the_real_config_names_the_role_that_can_activate_rules():
    assert real_policy().rules_activate == "leader"


def test_the_activation_role_defaults_to_leader_and_can_be_changed():
    assert parse_approvals(BASE, GATED_TOOLS).rules_activate == "leader"
    assert parse_approvals({**BASE, "rules_activate": "pm"}, GATED_TOOLS).rules_activate == "pm"


def test_an_activation_role_that_is_not_in_roles_is_refused():
    with pytest.raises(ValueError, match="rules_activate"):
        parse_approvals({**BASE, "rules_activate": "owner"}, GATED_TOOLS)
