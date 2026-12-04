"""Process entry point: builds every collaborator from the environment (uvicorn --factory)."""

import os
from functools import partial

import boto3
import yaml
from dbops_core.scope import ScopeResolver
from fastapi import FastAPI

from agent_api.app import create_app
from agent_api.audit_sink import AuditSink
from agent_api.llm_check import check_llm_credentials
from agent_api.mcp import aws_tools_provider
from agent_api.proposals import Proposer
from agent_api.runner import Runner
from agent_api.settings import load_settings
from agent_api.store import Store


def build_from_env() -> FastAPI:
    settings = load_settings(os.environ)
    check_llm_credentials(settings.llm_model, settings.llm_api_key)
    store = Store(settings.database_url)
    rds = partial(boto3.client, "rds")  # boto3 clients are created per region on first use, not at build time

    def rds_client(region: str):
        return rds(region_name=region)

    scope = ScopeResolver(rds_client, settings.aws_regions, settings.scope_tag_key, settings.scope_tag_value)
    audit = AuditSink(store.engine)
    prices = yaml.safe_load(settings.prices_file.read_text()) or {}
    proposer = Proposer(scope, rds_client, store.engine, prices, regions=settings.aws_regions,
                        scope_tag_key=settings.scope_tag_key, scope_tag_value=settings.scope_tag_value)
    runner = Runner(settings, store, scope, proposer, audit, aws_tools_provider(settings))
    return create_app(settings, store, runner, rds_client_factory=rds_client)
