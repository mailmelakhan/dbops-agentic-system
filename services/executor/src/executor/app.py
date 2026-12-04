import sqlalchemy as sa
from dbops_core.errors import install_error_handlers
from dbops_core.identity import load_roles
from fastapi import FastAPI

from executor import routes
from executor.settings import ExecutorSettings


def create_app(settings: ExecutorSettings, engine: sa.Engine, *, rds_view, scope, clock) -> FastAPI:
    """rds_view, scope and clock are wired in by later tasks (approve and the workers)."""
    app = FastAPI(title="DB Ops executor")
    app.state.settings = settings
    app.state.engine = engine
    app.state.service_token = settings.service_token
    app.state.roles = load_roles(settings.users_file)
    app.state.rds_view = rds_view
    app.state.scope = scope
    app.state.clock = clock
    app.state.worker_count = 0
    install_error_handlers(app)

    @app.get("/healthz")
    def healthz():
        try:
            with engine.connect() as conn:
                conn.execute(sa.text("SELECT 1"))
            db_ok = True
        except sa.exc.SQLAlchemyError:
            db_ok = False
        return {"ok": db_ok, "workers": app.state.worker_count, "db": db_ok}

    app.include_router(routes.router)
    return app
