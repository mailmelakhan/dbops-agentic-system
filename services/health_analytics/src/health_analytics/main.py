"""Process entry point (uvicorn --factory health_analytics.main:build_from_env)."""

import logging
import os

from dbops_core.db import make_engine
from dbops_core.db import now as db_now
from dbops_core.scope import ScopeResolver
from fastapi import FastAPI

from health_analytics.alarms import Reconciler, scope_tag
from health_analytics.alerts import AlertWorker
from health_analytics.app import create_app
from health_analytics.aws import AwsReader, client_factory
from health_analytics.config import load_config
from health_analytics.poller import Poller
from health_analytics.settings import check_profiles, check_settings, load_settings


def _topic_region(topic_arn: str) -> str:
    """arn:aws:sns:<region>:<account>:<name>. SNS accepts publishes from any region, but the client must be in the
    topic's own."""
    parts = topic_arn.split(":")
    if len(parts) < 6 or parts[2] != "sns" or not parts[3]:
        raise RuntimeError(f"HEALTH_ALERTS_TOPIC_ARN is not an SNS topic ARN: {topic_arn!r}")
    return parts[3]


def build_from_env() -> FastAPI:
    """Refuses to start on a shared AWS profile, a region without a queue, a missing topic or a bad config."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    check_profiles(os.environ)
    settings = load_settings(os.environ)
    check_settings(settings)
    cfg = load_config(settings.config_path)
    sns_region = _topic_region(settings.topic_arn)
    rds, cloudwatch = client_factory("rds"), client_factory("cloudwatch")
    pi, sqs = client_factory("pi"), client_factory("sqs")
    sns = client_factory("sns")(sns_region)
    engine = make_engine(settings.database_url)
    # ttl_s=0: every poll reads the managed set live
    scope = ScopeResolver(rds, settings.aws_regions, settings.scope_tag_key, settings.scope_tag_value, ttl_s=0)
    reader = AwsReader(rds, cloudwatch, pi, settings.env_tag_key, window_days=cfg.window_days, fit_days=cfg.fit_days)
    poller = Poller(engine, scope, reader, cfg, settings, db_now, on_polled=lambda _poll_id: None)  # wired by the app
    reconciler = Reconciler(engine, cloudwatch, cfg, settings.aws_regions, db_now,
                            scope_tag(settings.scope_tag_key, settings.scope_tag_value))
    alert_worker = AlertWorker(engine, sqs, sns, settings.queue_urls, settings.topic_arn, cfg.cooldown_minutes, db_now)
    return create_app(settings, engine, cfg, poller=poller, reconciler=reconciler, alert_worker=alert_worker)
