import pytest

from proactive_agent.sim_auth import (
    PRINCIPAL_ID_HEADER,
    SIM_WRITER_ENV,
    check_sim_writer,
    sim_writer_principal_id,
)

JOB = "aaaaaaaa-1111-2222-3333-444444444444"
OTHER = "bbbbbbbb-1111-2222-3333-444444444444"


def test_the_configured_principal_is_accepted_whatever_the_case_or_spacing():
    assert check_sim_writer({PRINCIPAL_ID_HEADER: JOB}, JOB) == "ok"
    assert check_sim_writer({PRINCIPAL_ID_HEADER: f" {JOB.upper()} "}, JOB) == "ok"


def test_another_principal_is_forbidden_and_a_missing_header_is_unauthenticated():
    assert check_sim_writer({PRINCIPAL_ID_HEADER: OTHER}, JOB) == "forbidden"
    assert check_sim_writer({PRINCIPAL_ID_HEADER: "not-a-guid"}, JOB) == "forbidden"
    assert check_sim_writer({}, JOB) == "unauthenticated"
    assert check_sim_writer({PRINCIPAL_ID_HEADER: ""}, JOB) == "unauthenticated"


def test_nothing_is_accepted_when_no_job_is_configured():
    assert check_sim_writer({PRINCIPAL_ID_HEADER: JOB}, None) == "forbidden"
    assert check_sim_writer({}, None) == "forbidden"


@pytest.mark.parametrize("raw", [None, "", "   ", "not-a-guid", "1234"])
def test_a_missing_or_malformed_setting_means_no_job(raw):
    env = {} if raw is None else {SIM_WRITER_ENV: raw}
    assert sim_writer_principal_id(env) is None


def test_the_setting_is_normalized_to_a_lowercase_uuid():
    assert sim_writer_principal_id({SIM_WRITER_ENV: f" {JOB.upper()} "}) == JOB
