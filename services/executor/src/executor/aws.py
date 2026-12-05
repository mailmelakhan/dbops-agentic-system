"""AWS reads for the executor: plain-dict results, error classification and readable messages (spec 7.2)."""

import threading
from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal

import boto3
from botocore.config import Config
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectTimeoutError,
    CredentialRetrievalError,
    EndpointConnectionError,
    InvalidConfigError,
    LoginError,
    MissingDependencyException,
    NoAuthTokenError,
    NoCredentialsError,
    PartialCredentialsError,
    ProfileNotFound,
    ReadTimeoutError,
    SSOTokenLoadError,
    TokenRetrievalError,
    UnauthorizedSSOTokenError,
)

_NOT_FOUND = ("DBInstanceNotFound", "DBInstanceNotFoundFault", "DBClusterNotFoundFault", "DBClusterNotFound",
              "DBSnapshotNotFound", "DBSnapshotNotFoundFault", "DBClusterSnapshotNotFoundFault",
              "DBClusterSnapshotNotFound")

_SENTENCES = {
    "AccessDenied": "The executor's AWS role isn't allowed to do that.",
    "AccessDeniedException": "The executor's AWS role isn't allowed to do that.",
    "UnauthorizedOperation": "The executor's AWS role isn't allowed to do that.",
    "InvalidDBInstanceState": "The database isn't in a state that allows this change.",
    "InvalidDBClusterStateFault": "The cluster isn't in a state that allows this change.",
    "InvalidDBSnapshotState": "The snapshot isn't in a state that allows this change.",
    "InvalidDBClusterSnapshotStateFault": "The cluster snapshot isn't in a state that allows this change.",
    "DBInstanceNotFound": "The database wasn't found.",
    "DBClusterNotFoundFault": "The cluster wasn't found.",
    "DBSnapshotNotFound": "The snapshot wasn't found.",
    "DBClusterSnapshotNotFoundFault": "The cluster snapshot wasn't found.",
    "DBInstanceAlreadyExists": "A database with that name already exists.",
    "DBSnapshotAlreadyExists": "A snapshot with that name already exists.",
    "DBClusterAlreadyExistsFault": "A cluster with that name already exists.",
    "InvalidParameterValue": "AWS rejected a parameter value.",
    "InvalidParameterCombination": "AWS rejected the combination of parameters.",
    "InstanceQuotaExceeded": "The account has reached its database instance quota.",
    "SnapshotQuotaExceeded": "The account has reached its snapshot quota.",
    "InsufficientDBInstanceCapacity": "AWS has no capacity for that instance class right now.",
    "ThrottlingException": "AWS is throttling requests.",
    "Throttling": "AWS is throttling requests.",
    "RequestLimitExceeded": "AWS is throttling requests.",
    "InternalFailure": "AWS had an internal error.",
    "ServiceUnavailable": "AWS is temporarily unavailable.",
    "EndpointConnectionError": "Couldn't connect to AWS.",
    "ReadTimeoutError": "AWS took too long to answer.",
    "ConnectTimeoutError": "Couldn't connect to AWS in time.",
}
_GENERIC = "AWS reported an error."
_CREDENTIALS = "The executor couldn't load its AWS credentials."

# botocore raises these before any request is sent: the profile, its credentials or a dependency of its credential
# provider (e.g. awscrt for `aws login` sessions) is the problem, not AWS; LoginError covers an expired `aws login`
# session (LoginRefreshRequired). Never transient.
CREDENTIAL_ERRORS = (NoCredentialsError, PartialCredentialsError, CredentialRetrievalError, MissingDependencyException,
                     TokenRetrievalError, SSOTokenLoadError, UnauthorizedSSOTokenError, NoAuthTokenError,
                     ProfileNotFound, InvalidConfigError, LoginError)

# One RDS call is bounded: every attempt waits at most CONNECT + READ, and botocore's retry backoff is capped at
# MAX_BACKOFF_S between attempts. CALL_BOUND_S is the worst case for one call (the cancel's settle window relies on
# it; the adaptive rate limiter's own sleeps are covered by the headroom there).
CONNECT_TIMEOUT_S = 10
READ_TIMEOUT_S = 30
MAX_ATTEMPTS = 3  # in total, the first try included (botocore's "max_attempts" would mean retries)
MAX_BACKOFF_S = 20  # botocore's cap on the retry delay
CALL_BOUND_S = MAX_ATTEMPTS * (CONNECT_TIMEOUT_S + READ_TIMEOUT_S) + (MAX_ATTEMPTS - 1) * MAX_BACKOFF_S  # 160


def rds_client_factory() -> Callable[[str], Any]:
    """One cached RDS client per region, all from one boto3 Session. Clients are thread-safe and shared by the
    RdsView, the scope resolver and every worker; Session.client() isn't, so creation is under a lock."""
    config = Config(retries={"mode": "adaptive", "total_max_attempts": MAX_ATTEMPTS}, connect_timeout=CONNECT_TIMEOUT_S,
                    read_timeout=READ_TIMEOUT_S)
    session = boto3.session.Session()
    clients: dict[str, Any] = {}
    lock = threading.Lock()

    def client(region: str) -> Any:
        with lock:
            if region not in clients:
                clients[region] = session.client("rds", region_name=region, config=config)
            return clients[region]

    return client


def _code(exc: BaseException) -> str:
    if isinstance(exc, ClientError):
        return str(exc.response.get("Error", {}).get("Code", "Unknown"))
    return type(exc).__name__


def is_credential_error(exc: BaseException | None) -> bool:
    """True when exc, or anything in its cause/context chain, is a credential-loading failure."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, CREDENTIAL_ERRORS):
            return True
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return False


def classify(exc: BaseException) -> Literal["transient", "permanent"]:
    if isinstance(exc, (EndpointConnectionError, ReadTimeoutError, ConnectTimeoutError)):
        return "transient"
    if isinstance(exc, ClientError):
        code = _code(exc)
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") or 0
        if code.startswith("Throttling") or code == "RequestLimitExceeded" or status >= 500:
            return "transient"
    return "permanent"


def readable(exc: BaseException) -> str:
    """The AWS error code plus our own sentence; the raw AWS message is never included."""
    code = _code(exc)
    if is_credential_error(exc):
        return f"{code}: {_CREDENTIALS}"
    return f"{code}: {_SENTENCES.get(code, _GENERIC)}"


def _missing(exc: ClientError) -> bool:
    return _code(exc) in _NOT_FOUND


class RdsView:
    """Read-only RDS lookups. Not-found gives None; every other AWS error propagates to the caller."""

    def __init__(self, factory: Callable[[str], Any]):
        self._factory = factory

    def _client(self, region: str) -> Any:
        return self._factory(region)

    def instance(self, region: str, identifier: str) -> dict | None:
        try:
            found = self._client(region).describe_db_instances(DBInstanceIdentifier=identifier)["DBInstances"]
        except ClientError as exc:
            if _missing(exc):
                return None
            raise
        return dict(found[0]) if found else None

    def cluster(self, region: str, identifier: str) -> dict | None:
        try:
            found = self._client(region).describe_db_clusters(DBClusterIdentifier=identifier)["DBClusters"]
        except ClientError as exc:
            if _missing(exc):
                return None
            raise
        return dict(found[0]) if found else None

    def tags(self, region: str, arn: str) -> dict[str, str]:
        listed = self._client(region).list_tags_for_resource(ResourceName=arn)["TagList"]
        return {t["Key"]: t["Value"] for t in listed}

    def snapshot(self, region: str, kind: str, identifier: str) -> dict | None:
        client = self._client(region)
        try:
            if kind == "cluster":
                found = client.describe_db_cluster_snapshots(DBClusterSnapshotIdentifier=identifier)[
                    "DBClusterSnapshots"]
            else:
                found = client.describe_db_snapshots(DBSnapshotIdentifier=identifier)["DBSnapshots"]
        except ClientError as exc:
            if _missing(exc):
                return None
            raise
        return dict(found[0]) if found else None

    def orderable(self, region: str, engine: str, engine_version: str | None, instance_class: str) -> bool:
        kw: dict[str, Any] = {"Engine": engine, "DBInstanceClass": instance_class}
        if engine_version:
            kw["EngineVersion"] = engine_version
        found = self._client(region).describe_orderable_db_instance_options(**kw)
        return bool(found.get("OrderableDBInstanceOptions"))

    def events(self, region: str, source_type: str, identifier: str, since: datetime) -> list[dict]:
        found = self._client(region).describe_events(
            SourceType=source_type, SourceIdentifier=identifier, StartTime=since)
        return [dict(e) for e in found.get("Events", [])]


AwsError = (ClientError, BotoCoreError)
