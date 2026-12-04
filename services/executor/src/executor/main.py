"""Process entry point (uvicorn --factory executor.main:build_from_env)."""

import os

from dbops_core.db import make_engine
from fastapi import FastAPI

from executor.app import create_app
from executor.settings import check_profiles, load_settings


def build_from_env() -> FastAPI:
    check_profiles(os.environ)
    settings = load_settings(os.environ)
    return create_app(settings, make_engine(settings.database_url), rds_view=None, scope=None, clock=None)
