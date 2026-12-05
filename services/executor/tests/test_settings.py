import pytest
from executor.settings import check_profiles, load_settings


def test_defaults():
    s = load_settings({})
    assert (s.workers, s.restore_timeout_min, s.snapshot_timeout_h, s.modify_timeout_h) == (4, 60, 12, 3)
    assert s.aws_regions == ("us-east-1",)


def test_overrides():
    s = load_settings({"EXECUTOR_WORKERS": "2", "RESTORE_TEST_TIMEOUT_MINUTES": "5", "SNAPSHOT_TIMEOUT_HOURS": "1",
                       "MODIFY_TIMEOUT_HOURS": "2", "DBOPS_AWS_REGIONS": "a, b"})
    assert (s.workers, s.restore_timeout_min, s.snapshot_timeout_h, s.modify_timeout_h) == (2, 5, 1, 2)
    assert s.aws_regions == ("a", "b")


@pytest.mark.parametrize("env", [
    {},
    {"EXECUTOR_AWS_PROFILE": ""},
    {"EXECUTOR_AWS_PROFILE": "p", "AGENT_API_AWS_PROFILE": "p"},
])
def test_check_profiles_missing_or_equal_raises(env):
    with pytest.raises(RuntimeError, match="executor must use its own AWS profile"):
        check_profiles(env)


def test_check_profiles_distinct_ok():
    check_profiles({"EXECUTOR_AWS_PROFILE": "x", "AGENT_API_AWS_PROFILE": "y"})


@pytest.mark.parametrize("var", ["AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "AWS_WEB_IDENTITY_TOKEN_FILE"])
def test_check_profiles_skipped_on_ecs(var):
    check_profiles({var: "/x"})
