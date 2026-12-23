"""Persistent topic→session map (ADR-0009).

Each Telegram forum topic maps to exactly one OpenCode session. We persist the
mapping in SQLite so threads survive a backend restart while the sessions stay
warm in the long-lived OpenCode server (ADR-0001). The stdlib ``sqlite3`` module
keeps this dependency-free.

Telegram's "General" topic carries no ``message_thread_id``; we normalize that
absence to thread id ``0`` (the catch-all session, ADR-0009) so the key is
always a concrete integer pair.
"""

from __future__ import annotations

import sqlite3
from typing import NamedTuple

#: Sentinel thread id for the General topic (no ``message_thread_id``).
GENERAL_THREAD_ID = 0


class ScheduleRow(NamedTuple):
    """One row of the ``schedules`` table, exactly as stored (ADR-0016).

    Deliberately raw — ``days`` is still CSV and ``enabled`` still an integer.
    :class:`balam.schedules.Schedule` is the parsed form the rest of the code
    uses; keeping the split means the store depends on nothing above it.
    """

    id: int
    chat_id: int
    context: str
    prompt: str
    kind: str
    hour: int
    minute: int
    #: CSV of Python weekday numbers (``Mon=0`` … ``Sun=6``), or ``None`` for daily.
    #: For ``kind='monthly'`` it is instead the day of the month (``-1`` = last).
    days: str | None
    enabled: int
    created_at: int
    #: Epoch ms of the last run's *start*, or ``None`` until it first fires.
    last_run_at: int | None
    #: ``"topic"`` (a fresh forum topic per run), ``"same"`` (every run in one
    #: topic) or ``"headless"`` (no topic; the chat hears about a run only on a
    #: failure or an alert). ADR-0016 amendments.
    mode: str = "topic"
    #: Template for the topic each run opens (``{date}`` / ``{context}``), or
    #: ``None`` to name it after the prompt like any other topic. ADR-0016 amendment.
    title: str | None = None
    #: The topic the last run used, or ``None`` before one has. Only a ``"same"``
    #: schedule reads it, but every topic run records it, so switching an existing
    #: schedule to ``"same"`` carries on in its latest topic. ADR-0016 amendment.
    thread_id: int | None = None


_SCHEDULE_COLUMNS = ", ".join(ScheduleRow._fields)


class IntegrationMessageRow(NamedTuple):
    """A message an integration posted through Balam (ADR-0018), kept so it can
    be edited later and so a tap knows which integration to tell."""

    chat_id: int
    message_id: int
    integration: str
    thread_id: int | None
    #: The text as last sent, so a tap can show "Working..." under it without
    #: reading the message back from Telegram.
    text: str
    parse_mode: str | None
    #: The photo sent just before the text, when the post carried an image.
    image_message_id: int | None
    created_at: int


class IntegrationButtonRow(NamedTuple):
    """One live button on an integration's message. ``token`` is what travels in
    the callback data (``int:<token>``); everything else stays here, so the
    payload is never limited by Telegram's 64 bytes."""

    token: str
    chat_id: int
    message_id: int
    position: int
    label: str
    action: str
    #: The button's ``data``, as JSON text.
    data: str


_INTEGRATION_MESSAGE_COLUMNS = ", ".join(IntegrationMessageRow._fields)
_INTEGRATION_BUTTON_COLUMNS = ", ".join(IntegrationButtonRow._fields)


def _schedule_row(row: tuple) -> ScheduleRow:
    return ScheduleRow(*row)


class SessionStore:
    def __init__(self, path: str) -> None:
        # check_same_thread=False: PTB's asyncio loop may touch this from the
        # main thread and job-queue workers; access is serialized by the GIL and
        # our short, committed statements.
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode = WAL;")
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS topic_sessions (
                chat_id    INTEGER NOT NULL,
                thread_id  INTEGER NOT NULL,
                session_id TEXT    NOT NULL,
                created_at INTEGER NOT NULL,
                context    TEXT,
                title      TEXT,
                PRIMARY KEY (chat_id, thread_id)
            );
            """
        )
        # Auto-naming state lives in its own table — the single source of truth.
        # It is keyed independently of ``topic_sessions`` so a topic can be marked
        # (e.g. manually renamed via ``/rename``) before it has a session, and so
        # the flag survives a session being recreated (``delete`` leaves it alone).
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS topic_auto_names (
                chat_id   INTEGER NOT NULL,
                thread_id INTEGER NOT NULL,
                PRIMARY KEY (chat_id, thread_id)
            );
            """
        )
        # Per-topic model/effort overrides. Kept separate from ``topic_sessions``
        # so they can be set before a session exists and survive session
        # recreation when a stale session row is deleted.
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS topic_overrides (
                chat_id        INTEGER NOT NULL,
                thread_id      INTEGER NOT NULL,
                model_provider TEXT,
                model          TEXT,
                effort         TEXT,
                PRIMARY KEY (chat_id, thread_id)
            );
            """
        )
        # Saved ``(when, context, prompt)`` triples driving /schedule (ADR-0016).
        # Not keyed by topic: a schedule *opens* a topic when it fires, so it
        # belongs to the chat, and outlives every topic it has ever created.
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS schedules (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id     INTEGER NOT NULL,
                context     TEXT    NOT NULL,
                prompt      TEXT    NOT NULL,
                kind        TEXT    NOT NULL,
                hour        INTEGER NOT NULL,
                minute      INTEGER NOT NULL,
                days        TEXT,
                enabled     INTEGER NOT NULL DEFAULT 1,
                created_at  INTEGER NOT NULL,
                last_run_at INTEGER,
                mode        TEXT    NOT NULL DEFAULT 'topic',
                title       TEXT,
                thread_id   INTEGER
            );
            """
        )
        # Integrations (ADR-0018): the topics they post into, the messages they
        # posted, and each message's live buttons. A button row is deleted the
        # moment it is tapped, along with its siblings, which is what makes a
        # second tap impossible.
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS integration_topics (
                chat_id   INTEGER NOT NULL,
                name      TEXT    NOT NULL,
                thread_id INTEGER NOT NULL,
                PRIMARY KEY (chat_id, name)
            );
            """
        )
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS integration_messages (
                chat_id          INTEGER NOT NULL,
                message_id       INTEGER NOT NULL,
                integration      TEXT    NOT NULL,
                thread_id        INTEGER,
                text             TEXT    NOT NULL,
                parse_mode       TEXT,
                image_message_id INTEGER,
                created_at       INTEGER NOT NULL,
                PRIMARY KEY (chat_id, message_id)
            );
            """
        )
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS integration_buttons (
                token      TEXT    PRIMARY KEY,
                chat_id    INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                position   INTEGER NOT NULL,
                label      TEXT    NOT NULL,
                action     TEXT    NOT NULL,
                data       TEXT    NOT NULL
            );
            """
        )
        self._db.execute(
            """
            CREATE INDEX IF NOT EXISTS integration_buttons_by_message
                ON integration_buttons (chat_id, message_id);
            """
        )
        self._migrate_auto_named()
        self._migrate_title()
        self._migrate_schedules()
        self._migrate_schedule_mode()
        self._migrate_integrations()
        self._migrate_schedule_title()
        self._migrate_integration_idempotency()
        self._migrate_schedule_thread()
        self._db.commit()

    def _migrate_auto_named(self) -> None:
        """One-time backfill of :class:`topic_auto_names` from earlier schemas.

        Older databases tracked auto-naming on a now-removed ``topic_sessions``
        column (or not at all). Run once, guarded by ``PRAGMA user_version``, to
        seed the marker table so the next message after an upgrade does not
        unexpectedly retitle topics that were already named:

          * a DB that predates auto-naming entirely (no column) → treat every
            existing topic as already named;
          * a DB with the legacy ``auto_named`` column → carry over the rows it
            marked named (``auto_named = 1``).
        """
        if self._db.execute("PRAGMA user_version").fetchone()[0] >= 1:
            return
        columns = {
            row[1] for row in self._db.execute("PRAGMA table_info(topic_sessions)").fetchall()
        }
        select = "SELECT chat_id, thread_id FROM topic_sessions"
        if "auto_named" in columns:
            select += " WHERE auto_named = 1"
        self._db.execute(f"INSERT OR IGNORE INTO topic_auto_names (chat_id, thread_id) {select}")
        self._db.execute("PRAGMA user_version = 1")

    def _migrate_title(self) -> None:
        """Add the ``title`` column to :class:`topic_sessions` for databases created
        before topic titles were tracked. The column drives the ``/delete`` picker
        (:meth:`list_topics` labels each topic by it); older rows simply carry a
        ``NULL`` title until the topic is next (re)named."""
        if self._db.execute("PRAGMA user_version").fetchone()[0] >= 2:
            return
        columns = {
            row[1] for row in self._db.execute("PRAGMA table_info(topic_sessions)").fetchall()
        }
        if "title" not in columns:
            self._db.execute("ALTER TABLE topic_sessions ADD COLUMN title TEXT")
        self._db.execute("PRAGMA user_version = 2")

    def _migrate_schedules(self) -> None:
        """Record that the schema has reached the :class:`schedules` level (v3).

        The table itself is created idempotently in ``__init__`` — it is new, so
        unlike the two migrations above there is nothing to backfill. The version
        bump is what a later migration reads to know this rung of the ladder has
        been passed.
        """
        if self._db.execute("PRAGMA user_version").fetchone()[0] >= 3:
            return
        self._db.execute("PRAGMA user_version = 3")

    def _migrate_schedule_mode(self) -> None:
        """Add ``schedules.mode`` (v4) to a table that predates headless runs.
        Existing schedules keep opening a topic: the default is ``'topic'``."""
        if self._db.execute("PRAGMA user_version").fetchone()[0] >= 4:
            return
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(schedules)").fetchall()}
        if "mode" not in columns:
            self._db.execute("ALTER TABLE schedules ADD COLUMN mode TEXT NOT NULL DEFAULT 'topic'")
        self._db.execute("PRAGMA user_version = 4")

    def _migrate_integrations(self) -> None:
        """Record that the schema has reached the integrations level (v5). The
        three tables are new and created idempotently above, so, as with v3,
        there is nothing to backfill."""
        if self._db.execute("PRAGMA user_version").fetchone()[0] >= 5:
            return
        self._db.execute("PRAGMA user_version = 5")

    def _migrate_schedule_title(self) -> None:
        """Add ``schedules.title`` (v6) to a table that predates titled runs.
        Existing schedules keep naming their topic after the prompt (``NULL``)."""
        if self._db.execute("PRAGMA user_version").fetchone()[0] >= 6:
            return
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(schedules)").fetchall()}
        if "title" not in columns:
            self._db.execute("ALTER TABLE schedules ADD COLUMN title TEXT")
        self._db.execute("PRAGMA user_version = 6")

    def _migrate_integration_idempotency(self) -> None:
        """Add ``integration_messages.idempotency_key`` (v7): a post that names a
        key it already used gets the message it made the first time, so a
        service that retries a post after a timeout never shows the card twice.
        Rows from before have no key."""
        if self._db.execute("PRAGMA user_version").fetchone()[0] >= 7:
            return
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(integration_messages)")}
        if "idempotency_key" not in columns:
            self._db.execute("ALTER TABLE integration_messages ADD COLUMN idempotency_key TEXT")
        self._db.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS integration_messages_by_key
                ON integration_messages (chat_id, integration, idempotency_key)
                WHERE idempotency_key IS NOT NULL;
            """
        )
        self._db.execute("PRAGMA user_version = 7")

    def _migrate_schedule_thread(self) -> None:
        """Add ``schedules.thread_id`` (v8) to a table that predates runs sharing
        a topic. Existing schedules have none recorded until they next run."""
        if self._db.execute("PRAGMA user_version").fetchone()[0] >= 8:
            return
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(schedules)").fetchall()}
        if "thread_id" not in columns:
            self._db.execute("ALTER TABLE schedules ADD COLUMN thread_id INTEGER")
        self._db.execute("PRAGMA user_version = 8")

    @staticmethod
    def thread_key(thread_id: int | None) -> int:
        """Normalize an optional ``message_thread_id`` to a concrete key."""
        return GENERAL_THREAD_ID if thread_id is None else thread_id

    def get_row(self, chat_id: int, thread_id: int | None) -> tuple[str, str | None] | None:
        """Resolve a topic to ``(session_id, context)``, or ``None`` if unmapped.

        ``context`` is the bound context name (``None`` for rows created before
        contexts existed, or never bound — the caller then uses the default)."""
        row = self._db.execute(
            "SELECT session_id, context FROM topic_sessions WHERE chat_id = ? AND thread_id = ?",
            (chat_id, self.thread_key(thread_id)),
        ).fetchone()
        return (row[0], row[1]) if row else None

    def set(
        self,
        chat_id: int,
        thread_id: int | None,
        session_id: str,
        created_at: int,
        context: str | None = None,
        title: str | None = None,
    ) -> None:
        """Map a topic to a session (and the context it was created in),
        overwriting any existing mapping — used both for first creation and for
        recreating a session that vanished server-side.

        Auto-naming state is tracked separately (:meth:`mark_auto_named`) and is
        deliberately untouched here, so recreating a vanished session keeps a
        topic's existing name. ``title`` is likewise preserved when omitted: a
        title-less call (e.g. :meth:`balam.router.Router.persist_session`) keeps
        any title already stored, so only :meth:`set_title` and explicit
        creation/recreation titles change it."""
        self._db.execute(
            """
            INSERT INTO topic_sessions (chat_id, thread_id, session_id, created_at, context, title)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (chat_id, thread_id)
            DO UPDATE SET
                session_id = excluded.session_id,
                created_at = excluded.created_at,
                context = excluded.context,
                title = COALESCE(excluded.title, topic_sessions.title)
            """,
            (chat_id, self.thread_key(thread_id), session_id, created_at, context, title),
        )
        self._db.commit()

    def set_title(self, chat_id: int, thread_id: int | None, title: str) -> None:
        """Record a topic's current Telegram title (set on create, auto-name,
        ``/rename``, and manual ``forum_topic_edited`` updates) so the ``/delete``
        picker can label it. No-op for an unmapped topic."""
        self._db.execute(
            "UPDATE topic_sessions SET title = ? WHERE chat_id = ? AND thread_id = ?",
            (title, chat_id, self.thread_key(thread_id)),
        )
        self._db.commit()

    def list_topics(self, chat_id: int) -> list[tuple[int, str | None, str | None]]:
        """All mapped topics in a chat as ``(thread_id, title, context)``, newest
        first. The General topic (``GENERAL_THREAD_ID``) is excluded — it cannot be
        deleted via the Bot API, so it never appears in the picker. Newest-first
        ordering ensures the /delete picker's cap surfaces the topics most likely to
        need cleanup (recent throwaway ones) rather than the oldest, unreachable."""
        return [
            (row[0], row[1], row[2])
            for row in self._db.execute(
                """
                SELECT thread_id, title, context
                FROM topic_sessions
                WHERE chat_id = ? AND thread_id != ?
                ORDER BY created_at DESC
                """,
                (chat_id, GENERAL_THREAD_ID),
            ).fetchall()
        ]

    def is_auto_named(self, chat_id: int, thread_id: int | None) -> bool:
        """Whether automatic topic naming has already been applied or skipped."""
        marker = self._db.execute(
            "SELECT 1 FROM topic_auto_names WHERE chat_id = ? AND thread_id = ?",
            (chat_id, self.thread_key(thread_id)),
        ).fetchone()
        return marker is not None

    def mark_auto_named(self, chat_id: int, thread_id: int | None) -> None:
        """Record that this topic should not be auto-renamed again."""
        self._db.execute(
            """
            INSERT INTO topic_auto_names (chat_id, thread_id)
            VALUES (?, ?)
            ON CONFLICT (chat_id, thread_id) DO NOTHING
            """,
            (chat_id, self.thread_key(thread_id)),
        )
        self._db.commit()

    def get_overrides(
        self, chat_id: int, thread_id: int | None
    ) -> tuple[str | None, str | None, str | None]:
        """Return ``(provider, model, effort)`` overrides for a topic."""
        row = self._db.execute(
            """
            SELECT model_provider, model, effort
            FROM topic_overrides
            WHERE chat_id = ? AND thread_id = ?
            """,
            (chat_id, self.thread_key(thread_id)),
        ).fetchone()
        return (row[0], row[1], row[2]) if row else (None, None, None)

    def set_model_override(
        self, chat_id: int, thread_id: int | None, provider: str, model: str
    ) -> None:
        """Set this topic's model override."""
        self._db.execute(
            """
            INSERT INTO topic_overrides (chat_id, thread_id, model_provider, model)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (chat_id, thread_id)
            DO UPDATE SET
                model_provider = excluded.model_provider,
                model = excluded.model
            """,
            (chat_id, self.thread_key(thread_id), provider, model),
        )
        self._db.commit()

    def reset_model_override(self, chat_id: int, thread_id: int | None) -> None:
        """Clear this topic's model override."""
        self._db.execute(
            """
            UPDATE topic_overrides
            SET model_provider = NULL, model = NULL
            WHERE chat_id = ? AND thread_id = ?
            """,
            (chat_id, self.thread_key(thread_id)),
        )
        self._delete_empty_override(chat_id, thread_id)
        self._db.commit()

    def set_effort_override(self, chat_id: int, thread_id: int | None, effort: str) -> None:
        """Set this topic's effort override."""
        self._db.execute(
            """
            INSERT INTO topic_overrides (chat_id, thread_id, effort)
            VALUES (?, ?, ?)
            ON CONFLICT (chat_id, thread_id)
            DO UPDATE SET effort = excluded.effort
            """,
            (chat_id, self.thread_key(thread_id), effort),
        )
        self._db.commit()

    def reset_effort_override(self, chat_id: int, thread_id: int | None) -> None:
        """Clear this topic's effort override."""
        self._db.execute(
            """
            UPDATE topic_overrides
            SET effort = NULL
            WHERE chat_id = ? AND thread_id = ?
            """,
            (chat_id, self.thread_key(thread_id)),
        )
        self._delete_empty_override(chat_id, thread_id)
        self._db.commit()

    def _delete_empty_override(self, chat_id: int, thread_id: int | None) -> None:
        self._db.execute(
            """
            DELETE FROM topic_overrides
            WHERE chat_id = ?
              AND thread_id = ?
              AND model_provider IS NULL
              AND model IS NULL
              AND effort IS NULL
            """,
            (chat_id, self.thread_key(thread_id)),
        )

    def delete(self, chat_id: int, thread_id: int | None) -> None:
        """Drop a mapping, e.g. when its session no longer exists server-side.

        Touches only ``topic_sessions`` — the auto-naming / plan-mode / override
        tables are left intact so a recreated session keeps its name and settings.
        For deleting a topic outright, use :meth:`purge`."""
        self._db.execute(
            "DELETE FROM topic_sessions WHERE chat_id = ? AND thread_id = ?",
            (chat_id, self.thread_key(thread_id)),
        )
        self._db.commit()

    def purge(self, chat_id: int, thread_id: int | None) -> None:
        """Forget a topic entirely — used when the Telegram forum topic itself is
        deleted (``/delete`` picker), so every trace is removed from all three
        per-topic tables."""
        key = self.thread_key(thread_id)
        for table in ("topic_sessions", "topic_auto_names", "topic_overrides"):
            self._db.execute(
                f"DELETE FROM {table} WHERE chat_id = ? AND thread_id = ?",
                (chat_id, key),
            )
        self._db.commit()

    # --- schedules (ADR-0016) -------------------------------------------------

    def add_schedule(
        self,
        *,
        chat_id: int,
        context: str,
        prompt: str,
        kind: str,
        hour: int,
        minute: int,
        days: str | None,
        created_at: int,
        mode: str = "topic",
    ) -> int:
        """Save a new schedule; return its id. ``days`` is a CSV of Python
        weekday numbers (``Mon=0`` … ``Sun=6``, i.e. :meth:`datetime.date.weekday`)
        or ``None`` for a daily schedule — or, for a monthly one, the day of the
        month (``-1`` for the last day)."""
        cursor = self._db.execute(
            """
            INSERT INTO schedules
                (chat_id, context, prompt, kind, hour, minute, days, enabled, created_at, mode)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (chat_id, context, prompt, kind, hour, minute, days, created_at, mode),
        )
        self._db.commit()
        return int(cursor.lastrowid or 0)

    def list_schedules(self, chat_id: int) -> list[ScheduleRow]:
        """Every schedule in a chat, oldest first (so ids read in order)."""
        return [
            _schedule_row(row)
            for row in self._db.execute(
                f"SELECT {_SCHEDULE_COLUMNS} FROM schedules WHERE chat_id = ? ORDER BY id",
                (chat_id,),
            ).fetchall()
        ]

    def all_schedules(self) -> list[ScheduleRow]:
        """Every schedule across every chat — what boot registration walks."""
        return [
            _schedule_row(row)
            for row in self._db.execute(
                f"SELECT {_SCHEDULE_COLUMNS} FROM schedules ORDER BY id"
            ).fetchall()
        ]

    def get_schedule(self, schedule_id: int) -> ScheduleRow | None:
        row = self._db.execute(
            f"SELECT {_SCHEDULE_COLUMNS} FROM schedules WHERE id = ?", (schedule_id,)
        ).fetchone()
        return _schedule_row(row) if row else None

    def delete_schedule(self, schedule_id: int) -> bool:
        """Drop a schedule; ``False`` if it was already gone."""
        cursor = self._db.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
        self._db.commit()
        return cursor.rowcount > 0

    def set_schedule_enabled(self, schedule_id: int, enabled: bool) -> bool:
        """Pause or resume a schedule without losing it; ``False`` if unknown."""
        cursor = self._db.execute(
            "UPDATE schedules SET enabled = ? WHERE id = ?",
            (1 if enabled else 0, schedule_id),
        )
        self._db.commit()
        return cursor.rowcount > 0

    def set_schedule_mode(self, schedule_id: int, mode: str) -> bool:
        """Switch a schedule between ``"topic"``, ``"same"`` and ``"headless"``
        runs; ``False`` if unknown."""
        cursor = self._db.execute("UPDATE schedules SET mode = ? WHERE id = ?", (mode, schedule_id))
        self._db.commit()
        return cursor.rowcount > 0

    def set_schedule_time(self, schedule_id: int, hour: int, minute: int) -> bool:
        """Move a schedule to a new time of day, keeping its recurrence;
        ``False`` if unknown."""
        cursor = self._db.execute(
            "UPDATE schedules SET hour = ?, minute = ? WHERE id = ?",
            (hour, minute, schedule_id),
        )
        self._db.commit()
        return cursor.rowcount > 0

    def set_schedule_title(self, schedule_id: int, title: str | None) -> bool:
        """Set (or, with ``None``, clear) the topic-name template a schedule's
        runs use; ``False`` if unknown."""
        cursor = self._db.execute(
            "UPDATE schedules SET title = ? WHERE id = ?", (title, schedule_id)
        )
        self._db.commit()
        return cursor.rowcount > 0

    def set_schedule_thread(self, schedule_id: int, thread_id: int) -> None:
        """Record the topic a run used, for a ``"same"`` schedule's next one."""
        self._db.execute(
            "UPDATE schedules SET thread_id = ? WHERE id = ?", (thread_id, schedule_id)
        )
        self._db.commit()

    def mark_schedule_run(self, schedule_id: int, when_ms: int) -> None:
        """Stamp a run. Written when the run *starts*, not when its turn ends, so
        a crash mid-turn can't make the missed-run catch-up re-fire the whole
        thing on restart."""
        self._db.execute(
            "UPDATE schedules SET last_run_at = ? WHERE id = ?", (when_ms, schedule_id)
        )
        self._db.commit()

    # --- integrations (ADR-0018) ---------------------------------------------

    def integration_topic(self, chat_id: int, name: str) -> int | None:
        """The thread id of the integration topic called ``name``, if Balam made one."""
        row = self._db.execute(
            "SELECT thread_id FROM integration_topics WHERE chat_id = ? AND name = ?",
            (chat_id, name),
        ).fetchone()
        return int(row[0]) if row else None

    def set_integration_topic(self, chat_id: int, name: str, thread_id: int) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO integration_topics (chat_id, name, thread_id) VALUES (?, ?, ?)",
            (chat_id, name, thread_id),
        )
        self._db.commit()

    def forget_integration_topic(self, chat_id: int, name: str) -> None:
        """Drop a topic someone deleted, so the next post makes a fresh one."""
        self._db.execute(
            "DELETE FROM integration_topics WHERE chat_id = ? AND name = ?", (chat_id, name)
        )
        self._db.commit()

    def add_integration_message(
        self, row: IntegrationMessageRow, *, idempotency_key: str | None = None
    ) -> None:
        self._db.execute(
            f"INSERT OR REPLACE INTO integration_messages "
            f"({_INTEGRATION_MESSAGE_COLUMNS}, idempotency_key) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (*row, idempotency_key),
        )
        self._db.commit()

    def integration_message_by_key(
        self, chat_id: int, integration: str, idempotency_key: str
    ) -> IntegrationMessageRow | None:
        """The message an integration posted with this idempotency key, if any."""
        row = self._db.execute(
            f"SELECT {_INTEGRATION_MESSAGE_COLUMNS} FROM integration_messages "
            "WHERE chat_id = ? AND integration = ? AND idempotency_key = ?",
            (chat_id, integration, idempotency_key),
        ).fetchone()
        return IntegrationMessageRow(*row) if row else None

    def get_integration_message(
        self, chat_id: int, message_id: int
    ) -> IntegrationMessageRow | None:
        row = self._db.execute(
            f"SELECT {_INTEGRATION_MESSAGE_COLUMNS} FROM integration_messages "
            "WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        ).fetchone()
        return IntegrationMessageRow(*row) if row else None

    def set_integration_message_text(
        self, chat_id: int, message_id: int, text: str, parse_mode: str | None
    ) -> None:
        self._db.execute(
            "UPDATE integration_messages SET text = ?, parse_mode = ? "
            "WHERE chat_id = ? AND message_id = ?",
            (text, parse_mode, chat_id, message_id),
        )
        self._db.commit()

    def replace_integration_buttons(
        self, chat_id: int, message_id: int, buttons: list[IntegrationButtonRow]
    ) -> None:
        """Make ``buttons`` the message's only live buttons. Old tokens die here,
        so a stale keyboard still on screen can no longer be tapped."""
        self._db.execute(
            "DELETE FROM integration_buttons WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        )
        self._db.executemany(
            f"INSERT INTO integration_buttons ({_INTEGRATION_BUTTON_COLUMNS}) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [tuple(button) for button in buttons],
        )
        self._db.commit()

    def integration_buttons(self, chat_id: int, message_id: int) -> list[IntegrationButtonRow]:
        return [
            IntegrationButtonRow(*row)
            for row in self._db.execute(
                f"SELECT {_INTEGRATION_BUTTON_COLUMNS} FROM integration_buttons "
                "WHERE chat_id = ? AND message_id = ? ORDER BY position",
                (chat_id, message_id),
            ).fetchall()
        ]

    def get_integration_button(self, token: str) -> IntegrationButtonRow | None:
        row = self._db.execute(
            f"SELECT {_INTEGRATION_BUTTON_COLUMNS} FROM integration_buttons WHERE token = ?",
            (token,),
        ).fetchone()
        return IntegrationButtonRow(*row) if row else None

    def claim_integration_button(self, token: str) -> IntegrationButtonRow | None:
        """Spend a tapped button: return it and delete every button on its
        message, or ``None`` if it was already spent. One synchronous transaction
        with no ``await`` inside, so of two taps only one can ever win."""
        button = self.get_integration_button(token)
        if button is None:
            return None
        self._db.execute(
            "DELETE FROM integration_buttons WHERE chat_id = ? AND message_id = ?",
            (button.chat_id, button.message_id),
        )
        self._db.commit()
        return button

    def close(self) -> None:
        self._db.close()
