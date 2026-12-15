"""Persistence for conversations, messages, runs and run events (design §8). Sync SQLAlchemy 2 Core."""

import uuid

import sqlalchemy as sa
from dbops_core.db import iso as _iso
from dbops_core.db import make_engine
from dbops_core.db import now as _now
from dbops_core.schema import conversations, messages, metadata, run_events, runs  # noqa: F401
from sqlalchemy.exc import IntegrityError


class RunActive(Exception):
    """The conversation already has a running run."""


class ConversationGone(Exception):
    """Not the user's conversation, or hidden (possibly between the route's check and the write)."""


# A hidden (deleted) conversation, its messages and runs act as if they didn't exist (hide-chat design).
_VISIBLE = conversations.c.deleted_at.is_(None)
_VISIBLE_IDS = sa.select(conversations.c.id).where(_VISIBLE)


def _conversation(row) -> dict:
    return {"id": row.id, "title": row.title, "created_at": _iso(row.created_at),
            "updated_at": _iso(row.updated_at)}


def _run(row) -> dict:
    return {"run_id": row.run_id, "conversation_id": row.conversation_id, "status": row.status,
            "started_at": _iso(row.started_at), "error": row.error}


class Store:
    def __init__(self, url: str):
        self.engine = make_engine(url)

    # conversations and messages
    def create_conversation(self, user: str) -> dict:
        now = _now()
        conv_id = f"conv-{uuid.uuid4().hex[:8]}"
        with self.engine.begin() as c:
            c.execute(conversations.insert().values(id=conv_id, username=user, title="New chat",
                                                    created_at=now, updated_at=now))
        return {"id": conv_id, "title": "New chat", "created_at": _iso(now), "updated_at": _iso(now)}

    def list_conversations(self, user: str) -> list[dict]:
        with self.engine.connect() as c:
            rows = c.execute(sa.select(conversations).where(conversations.c.username == user, _VISIBLE)
                             .order_by(conversations.c.updated_at.desc(), conversations.c.id)).all()
        return [_conversation(r) for r in rows]

    def get_conversation(self, id: str, user: str) -> dict | None:
        with self.engine.connect() as c:
            row = c.execute(sa.select(conversations).where(conversations.c.id == id,
                                                           conversations.c.username == user, _VISIBLE)).first()
        return _conversation(row) if row else None

    def hide_conversation(self, id: str, user: str) -> bool:
        """False if it isn't the user's or is already hidden; RunActive while one of its runs is running."""
        with self.engine.begin() as c:
            # Write first, as start_run does, so a concurrent start and hide on one conversation serialise.
            hidden = c.execute(conversations.update().where(conversations.c.id == id, conversations.c.username == user,
                                                            _VISIBLE).values(deleted_at=_now())).rowcount
            if hidden and c.execute(sa.select(runs.c.run_id).where(runs.c.conversation_id == id,
                                                                   runs.c.status == "running")).first():
                raise RunActive  # rolls the hide back
        return bool(hidden)

    def add_message(self, conversation_id: str, msg: dict) -> None:
        with self.engine.begin() as c:
            self._insert_message(c, conversation_id, msg)
            c.execute(conversations.update().where(conversations.c.id == conversation_id)
                      .values(updated_at=_now()))

    @staticmethod
    def _insert_message(c, conversation_id: str, msg: dict) -> None:
        c.execute(messages.insert().values(
            conversation_id=conversation_id, role=msg["role"], text=msg["text"],
            tool_steps=msg.get("tool_steps", []), change_request_ids=msg.get("change_request_ids", []),
            run_id=msg.get("run_id"), created_at=_now()))

    def list_messages(self, conversation_id: str) -> list[dict]:
        with self.engine.connect() as c:
            rows = c.execute(sa.select(messages).where(messages.c.conversation_id == conversation_id)
                             .order_by(messages.c.id)).all()
        return [{"role": r.role, "text": r.text, "tool_steps": r.tool_steps,
                 "change_request_ids": r.change_request_ids, "run_id": r.run_id} for r in rows]

    # runs
    def start_run(self, conversation_id: str, user: str, message: str, title_if_first: str) -> str:
        run_id = f"run-{uuid.uuid4().hex[:8]}"
        now = _now()
        try:
            with self.engine.begin() as c:
                # Write first: takes the write lock (sqlite) or the conversation row lock (Postgres),
                # so concurrent starts, and a start and a hide, on one conversation serialise. The write
                # re-checks owner and visibility, so a hide that commits first stops the run.
                touched = c.execute(conversations.update().where(
                    conversations.c.id == conversation_id, conversations.c.username == user, _VISIBLE,
                ).values(updated_at=now)).rowcount
                if not touched:
                    raise ConversationGone(conversation_id)
                first = c.execute(sa.select(sa.func.count()).select_from(messages)
                                  .where(messages.c.conversation_id == conversation_id)).scalar_one() == 0
                if first:
                    c.execute(conversations.update().where(conversations.c.id == conversation_id)
                              .values(title=title_if_first))
                self._insert_message(c, conversation_id, {"role": "user", "text": message})
                c.execute(runs.insert().values(run_id=run_id, conversation_id=conversation_id, username=user,
                                               status="running", cancel_requested=False, started_at=now))
        except IntegrityError as e:
            raise RunActive(conversation_id) from e
        return run_id

    def append_event(self, run_id: str, event: dict) -> dict:
        for attempt in range(5):
            try:
                with self.engine.begin() as c:
                    top = c.execute(sa.select(sa.func.max(run_events.c.seq))
                                    .where(run_events.c.run_id == run_id)).scalar()
                    now = _now()
                    full = {**event, "seq": (top or 0) + 1, "ts": _iso(now)}
                    c.execute(run_events.insert().values(run_id=run_id, seq=full["seq"], payload=full,
                                                         created_at=now))
                return full
            except IntegrityError:
                if attempt == 4:
                    raise
        raise AssertionError("unreachable")

    def events_after(self, run_id: str, after_seq: int) -> list[dict]:
        with self.engine.connect() as c:
            rows = c.execute(sa.select(run_events.c.payload).where(run_events.c.run_id == run_id,
                                                                    run_events.c.seq > after_seq)
                             .order_by(run_events.c.seq)).all()
        return [r.payload for r in rows]

    def get_run(self, run_id: str, user: str) -> dict | None:
        with self.engine.connect() as c:
            row = c.execute(sa.select(runs).where(runs.c.run_id == run_id, runs.c.username == user,
                                                  runs.c.conversation_id.in_(_VISIBLE_IDS))).first()
        return _run(row) if row else None

    def list_runs(self, conversation_id: str, user: str, status: str | None = None) -> list[dict]:
        q = sa.select(runs).where(runs.c.conversation_id == conversation_id, runs.c.username == user,
                                  runs.c.conversation_id.in_(_VISIBLE_IDS))
        if status is not None:
            q = q.where(runs.c.status == status)
        with self.engine.connect() as c:
            rows = c.execute(q.order_by(runs.c.started_at, runs.c.run_id)).all()
        return [_run(r) for r in rows]

    def finish_run(self, run_id: str, status: str, error: str | None) -> None:
        with self.engine.begin() as c:
            c.execute(runs.update().where(runs.c.run_id == run_id)
                      .values(status=status, error=error, ended_at=_now()))

    def request_cancel(self, run_id: str) -> None:
        with self.engine.begin() as c:
            c.execute(runs.update().where(runs.c.run_id == run_id).values(cancel_requested=True))

    def cancel_requested(self, run_id: str) -> bool:
        with self.engine.connect() as c:
            return bool(c.execute(sa.select(runs.c.cancel_requested).where(runs.c.run_id == run_id)).scalar())

    def fail_running_runs(self, error: str) -> int:
        with self.engine.begin() as c:
            return c.execute(runs.update().where(runs.c.status == "running")
                             .values(status="failed", error=error, ended_at=_now())).rowcount
