import pytest
from botocore.exceptions import (
    ClientError,
    EndpointConnectionError,
    LoginRefreshRequired,
    MissingDependencyException,
    NoCredentialsError,
    PartialCredentialsError,
    ProfileNotFound,
    TokenRetrievalError,
)
from executor.aws import RdsView, classify, is_credential_error, readable


def client_error(code: str, status: int = 400, message: str = "raw aws text arn:aws:rds:xx secret") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message},
                        "ResponseMetadata": {"HTTPStatusCode": status}}, "DescribeDBInstances")


@pytest.mark.parametrize("exc,expected", [
    (client_error("ThrottlingException"), "transient"),
    (client_error("RequestLimitExceeded"), "transient"),
    (client_error("InternalFailure", 500), "transient"),
    (client_error("ServiceUnavailable", 503), "transient"),
    (EndpointConnectionError(endpoint_url="https://rds.example"), "transient"),
    (client_error("AccessDenied", 403), "permanent"),
    (client_error("InvalidDBInstanceState"), "permanent"),
    (client_error("DBInstanceNotFound", 404), "permanent"),
    (ValueError("x"), "permanent"),
])
def test_classify_transient_and_permanent(exc, expected):
    assert classify(exc) == expected


def test_readable_has_code_and_no_raw_message():
    text = readable(client_error("InvalidDBInstanceState"))
    assert text.startswith("InvalidDBInstanceState: ")
    assert "raw aws text" not in text and "secret" not in text
    generic = readable(client_error("SomethingNew"))
    assert generic.startswith("SomethingNew: ") and "raw aws text" not in generic


def test_view_not_found_is_none_and_other_errors_propagate():
    from dbops_core_testing.fakes_rds import FakeRds
    fake = FakeRds()
    view = RdsView(lambda region: fake)
    assert view.instance("us-east-1", "nope") is None
    assert view.cluster("us-east-1", "nope") is None
    assert view.snapshot("us-east-1", "instance", "nope") is None
    assert view.snapshot("us-east-1", "cluster", "nope") is None
    fake.fail_next("describe_db_instances", "AccessDenied")
    with pytest.raises(ClientError):
        view.instance("us-east-1", "nope")


def test_view_reads_plain_dicts():
    from datetime import UTC, datetime

    from dbops_core_testing.fakes_rds import FakeRds
    fake = FakeRds()
    inst = fake.add_instance("db1", tags={"a": "1"})
    fake.add_event("db1", "db-instance", "hello")
    view = RdsView(lambda region: fake)
    assert view.instance("us-east-1", "db1")["DBInstanceClass"] == "db.t4g.micro"
    assert view.tags("us-east-1", inst["DBInstanceArn"]) == {"a": "1"}
    assert view.orderable("us-east-1", "postgres", "16.4", "db.t4g.micro") is True
    assert view.orderable("us-east-1", "postgres", "16.4", "db.nope.huge") is False
    events = view.events("us-east-1", "db-instance", "db1", datetime(2020, 1, 1, tzinfo=UTC))
    assert events[0]["Message"] == "hello"


def test_factory_caches_one_client_per_region_from_one_session(monkeypatch):
    """I-4: building a boto3 client per call is slow and not thread-safe via the default session; clients are."""
    import boto3
    from executor import aws
    sessions = []
    real = boto3.session.Session

    def counting(*a, **kw):
        sessions.append(1)
        return real(*a, **kw)

    monkeypatch.setattr(boto3.session, "Session", counting)
    factory = aws.rds_client_factory()
    east = factory("us-east-1")
    assert factory("us-east-1") is east
    assert factory("us-west-2") is not east and factory("us-west-2") is factory("us-west-2")
    assert len(sessions) == 1


def test_factory_concurrent_first_calls_create_one_client(monkeypatch):
    import threading
    import time

    import boto3
    from executor import aws
    made = []
    real = boto3.session.Session

    class SlowSession(real):
        def client(self, *a, **kw):
            made.append(kw.get("region_name"))
            time.sleep(0.05)  # widen the race window
            return super().client(*a, **kw)

    monkeypatch.setattr(boto3.session, "Session", SlowSession)
    factory = aws.rds_client_factory()
    barrier = threading.Barrier(8)
    got = []

    def call():
        barrier.wait()
        got.append(factory("us-east-1"))

    threads = [threading.Thread(target=call) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert made == ["us-east-1"]
    assert len({id(c) for c in got}) == 1


CREDENTIAL_ERRORS = [
    MissingDependencyException(msg='pip install "botocore[crt]"'),
    NoCredentialsError(),
    PartialCredentialsError(provider="env", cred_var="AWS_SECRET_ACCESS_KEY"),
    TokenRetrievalError(provider="sso", error_msg="expired"),
    ProfileNotFound(profile="missing"),
    LoginRefreshRequired(),
]


@pytest.mark.parametrize("exc", CREDENTIAL_ERRORS)
def test_credential_errors_are_permanent_and_say_so(exc):
    assert is_credential_error(exc)
    assert classify(exc) == "permanent"
    assert readable(exc) == f"{type(exc).__name__}: The executor couldn't load its AWS credentials."


def test_credential_error_found_through_the_cause_chain():
    try:
        try:
            raise MissingDependencyException(msg="crt")
        except MissingDependencyException as inner:
            raise RuntimeError("wrapped") from inner
    except RuntimeError as outer:
        assert is_credential_error(outer)
    assert not is_credential_error(client_error("ThrottlingException"))
    assert not is_credential_error(EndpointConnectionError(endpoint_url="https://rds.example"))
