"""Process entry point (uvicorn --factory executor.main:build_from_env)."""

import os

import boto3
from botocore.config import Config
from dbops_core.db import make_engine
from dbops_core.scope import ScopeResolver
from fastapi import FastAPI

from executor.app import create_app
from executor.aws import RdsView, rds_client_factory
from executor.settings import check_profiles, load_settings
from executor.users import CognitoDirectory


def build_from_env() -> FastAPI:
    check_profiles(os.environ)
    settings = load_settings(os.environ)
    factory = rds_client_factory()
    # ttl_s=0: approve checks scope against a live read, not a cached one (spec 7.3 step 7)
    scope = ScopeResolver(factory, settings.aws_regions, settings.scope_tag_key, settings.scope_tag_value, ttl_s=0)
    directory = None
    if settings.auth.mode == "cognito":
        cfg = settings.auth
        directory = CognitoDirectory(
            boto3.client("cognito-idp", region_name=cfg.region, config=Config(retries={"mode": "adaptive"})),
            cfg.pool_id)
    return create_app(settings, make_engine(settings.database_url), rds_view=RdsView(factory), scope=scope,
                      clock=None, factory=factory, directory=directory)
