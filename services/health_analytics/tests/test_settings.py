import pytest
from health_analytics.settings import check_profiles, check_settings, load_settings


def test_defaults():
    s = load_settings({})
    assert (s.env_tag_key, s.poll_seconds, s.queue_urls, s.topic_arn) == ("env", 300, {}, "")
    assert str(s.config_path) == "/config/health.yaml"


def test_queue_urls_parsed():
    s = load_settings({"HEALTH_ALERTS_QUEUE_URLS": "us-east-1=https://q1, eu-west-1=https://q2"})
    assert s.queue_urls == {"us-east-1": "https://q1", "eu-west-1": "https://q2"}


@pytest.mark.parametrize("bad", ["us-east-1", "us-east-1=", "=https://q", "us-east-1=https://q1,oops"])
def test_malformed_queue_pair_rejected(bad):
    with pytest.raises(ValueError, match="HEALTH_ALERTS_QUEUE_URLS"):
        load_settings({"HEALTH_ALERTS_QUEUE_URLS": bad})


def test_malformed_pair_is_named():
    with pytest.raises(ValueError, match="oops"):
        load_settings({"HEALTH_ALERTS_QUEUE_URLS": "us-east-1=https://q1,oops"})


def test_check_settings_names_missing_region():
    s = load_settings({"DBOPS_AWS_REGIONS": "us-east-1,eu-west-1", "HEALTH_ALERTS_QUEUE_URLS": "us-east-1=https://q1",
                       "HEALTH_ALERTS_TOPIC_ARN": "arn:aws:sns:us-east-1:1:t"})
    with pytest.raises(RuntimeError, match="eu-west-1"):
        check_settings(s)


def test_check_settings_empty_topic():
    s = load_settings({"HEALTH_ALERTS_QUEUE_URLS": "us-east-1=https://q1"})
    with pytest.raises(RuntimeError, match="TOPIC_ARN"):
        check_settings(s)


def test_check_settings_ok():
    check_settings(load_settings({"HEALTH_ALERTS_QUEUE_URLS": "us-east-2=https://q1", "HEALTH_ALERTS_TOPIC_ARN": "t"}))


@pytest.mark.parametrize("env", [
    {"HEALTH_AWS_PROFILE": "p", "AGENT_API_AWS_PROFILE": "p"},
    {"HEALTH_AWS_PROFILE": "p", "EXECUTOR_AWS_PROFILE": "p"},
    {},
])
def test_profiles_must_differ(env):
    with pytest.raises(RuntimeError, match="own AWS profile"):
        check_profiles(env)


def test_profiles_distinct_ok():
    check_profiles({"HEALTH_AWS_PROFILE": "h", "AGENT_API_AWS_PROFILE": "a", "EXECUTOR_AWS_PROFILE": "e"})


@pytest.mark.parametrize("var", ["AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "AWS_WEB_IDENTITY_TOKEN_FILE"])
def test_profiles_skipped_on_ecs(var):
    check_profiles({var: "/x"})


def test_managed_regions_default_to_us_east_2():
    s = load_settings({"HEALTH_ALERTS_QUEUE_URLS": "us-east-2=https://q", "HEALTH_ALERTS_TOPIC_ARN": "arn:aws:sns:us-east-2:111111111111:t"})
    assert s.aws_regions == ("us-east-2",)
