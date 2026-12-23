import sqlite3

from balam.store import GENERAL_THREAD_ID, SessionStore


def fresh_store() -> SessionStore:
    # Each test gets its own in-memory DB — no file, no cross-test bleed.
    return SessionStore(":memory:")


def test_returns_none_for_unmapped_topic() -> None:
    store = fresh_store()
    assert store.get_row(100, 5) is None


def test_round_trips_a_mapping() -> None:
    store = fresh_store()
    store.set(100, 5, "ses_abc", 1_700_000_000_000)
    assert store.get_row(100, 5) == ("ses_abc", None)


def test_keys_are_scoped_per_chat_and_thread() -> None:
    store = fresh_store()
    store.set(100, 5, "ses_a", 1)
    store.set(100, 6, "ses_b", 2)
    store.set(200, 5, "ses_c", 3)
    assert store.get_row(100, 5)[0] == "ses_a"
    assert store.get_row(100, 6)[0] == "ses_b"
    assert store.get_row(200, 5)[0] == "ses_c"


def test_set_overwrites_existing_mapping() -> None:
    store = fresh_store()
    store.set(100, 5, "ses_old", 1)
    store.set(100, 5, "ses_new", 2)
    assert store.get_row(100, 5)[0] == "ses_new"


def test_delete_removes_mapping() -> None:
    store = fresh_store()
    store.set(100, 5, "ses_abc", 1)
    store.delete(100, 5)
    assert store.get_row(100, 5) is None


def test_general_topic_maps_to_catch_all_key() -> None:
    store = fresh_store()
    store.set(100, None, "ses_general", 1)
    assert store.get_row(100, None) == ("ses_general", None)
    assert store.get_row(100, GENERAL_THREAD_ID) == ("ses_general", None)


def test_thread_key_normalizes_none() -> None:
    assert SessionStore.thread_key(None) == GENERAL_THREAD_ID
    assert SessionStore.thread_key(7) == 7


def test_get_row_returns_session_and_context() -> None:
    store = fresh_store()
    store.set(100, 5, "ses_abc", 1, context="balam")
    assert store.get_row(100, 5) == ("ses_abc", "balam")


def test_get_row_is_none_for_unmapped() -> None:
    assert fresh_store().get_row(100, 5) is None


def test_context_defaults_to_none_when_omitted() -> None:
    store = fresh_store()
    store.set(100, 5, "ses_abc", 1)  # legacy 4-arg call
    assert store.get_row(100, 5) == ("ses_abc", None)


def test_set_overwrites_context() -> None:
    store = fresh_store()
    store.set(100, 5, "ses_abc", 1, context="balam")
    store.set(100, 5, "ses_def", 2, context="scratch")
    assert store.get_row(100, 5) == ("ses_def", "scratch")


def test_auto_named_marker_can_precede_session() -> None:
    store = fresh_store()

    store.mark_auto_named(100, 5)
    store.set(100, 5, "ses_abc", 1, context="balam")

    assert store.is_auto_named(100, 5) is True


def test_auto_named_survives_session_recreation() -> None:
    store = fresh_store()
    store.set(100, 5, "ses_old", 1, context="balam")
    store.mark_auto_named(100, 5)

    # A vanished session is cleared and recreated; the name must carry across.
    store.delete(100, 5)
    store.set(100, 5, "ses_new", 2, context="balam")

    assert store.is_auto_named(100, 5) is True


def test_migrates_legacy_auto_named_column(tmp_path) -> None:
    # A DB written by the earlier schema, with auto-naming on a topic_sessions
    # column, is carried over into the marker table for the named rows only.
    path = str(tmp_path / "legacy.db")
    db = sqlite3.connect(path)
    db.execute(
        """
        CREATE TABLE topic_sessions (
            chat_id INTEGER, thread_id INTEGER, session_id TEXT, created_at INTEGER,
            context TEXT, auto_named INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (chat_id, thread_id)
        )
        """
    )
    db.execute("INSERT INTO topic_sessions VALUES (100, 5, 'ses_named', 1, 'balam', 1)")
    db.execute("INSERT INTO topic_sessions VALUES (100, 6, 'ses_fresh', 1, 'balam', 0)")
    db.commit()
    db.close()

    store = SessionStore(path)
    assert store.is_auto_named(100, 5) is True
    assert store.is_auto_named(100, 6) is False


def test_migrates_pre_auto_naming_schema(tmp_path) -> None:
    # A DB predating auto-naming has no column; every existing topic is treated
    # as already named so the upgrade doesn't unexpectedly retitle it.
    path = str(tmp_path / "old.db")
    db = sqlite3.connect(path)
    db.execute(
        """
        CREATE TABLE topic_sessions (
            chat_id INTEGER, thread_id INTEGER, session_id TEXT, created_at INTEGER,
            context TEXT, PRIMARY KEY (chat_id, thread_id)
        )
        """
    )
    db.execute("INSERT INTO topic_sessions VALUES (100, 5, 'ses_old', 1, 'balam')")
    db.commit()
    db.close()

    store = SessionStore(path)
    assert store.is_auto_named(100, 5) is True

    # The backfill is one-time: a topic later marked nameable stays nameable
    # across a reopen (the migration does not re-run and re-mark it).
    store.close()
    store = SessionStore(path)
    assert store.is_auto_named(100, 6) is False


# --- plan mode (/plan) ----------------------------------------------------------
# --- model/effort overrides ----------------------------------------------------


def test_overrides_default_to_unset() -> None:
    store = fresh_store()
    assert store.get_overrides(1, 7) == (None, None, None)


def test_model_override_round_trips_and_resets() -> None:
    store = fresh_store()

    store.set_model_override(1, 7, "anthropic", "claude-sonnet-4")
    assert store.get_overrides(1, 7) == ("anthropic", "claude-sonnet-4", None)

    store.reset_model_override(1, 7)
    assert store.get_overrides(1, 7) == (None, None, None)


def test_effort_override_round_trips_and_resets() -> None:
    store = fresh_store()

    store.set_effort_override(1, 7, "high")
    assert store.get_overrides(1, 7) == (None, None, "high")

    store.reset_effort_override(1, 7)
    assert store.get_overrides(1, 7) == (None, None, None)


def test_overrides_are_scoped_per_chat_and_thread() -> None:
    store = fresh_store()

    store.set_model_override(1, 7, "anthropic", "claude-sonnet-4")
    store.set_effort_override(1, 8, "low")
    store.set_effort_override(2, 7, "max")

    assert store.get_overrides(1, 7) == ("anthropic", "claude-sonnet-4", None)
    assert store.get_overrides(1, 8) == (None, None, "low")
    assert store.get_overrides(2, 7) == (None, None, "max")


def test_overrides_survive_session_recreation() -> None:
    store = fresh_store()
    store.set(1, 7, "ses_old", 1, context="balam")
    store.set_model_override(1, 7, "anthropic", "claude-sonnet-4")
    store.set_effort_override(1, 7, "medium")

    store.delete(1, 7)
    store.set(1, 7, "ses_new", 2, context="balam")

    assert store.get_overrides(1, 7) == ("anthropic", "claude-sonnet-4", "medium")


def test_override_reset_is_idempotent() -> None:
    store = fresh_store()
    store.reset_model_override(1, 7)
    store.reset_effort_override(1, 7)
    assert store.get_overrides(1, 7) == (None, None, None)


def test_overrides_normalize_general_thread() -> None:
    store = fresh_store()
    store.set_model_override(1, None, "anthropic", "claude-sonnet-4")
    store.set_effort_override(1, None, "xhigh")

    assert store.get_overrides(1, GENERAL_THREAD_ID) == (
        "anthropic",
        "claude-sonnet-4",
        "xhigh",
    )


# --- titles + /delete picker ---------------------------------------------------


def _titles(store: SessionStore, chat_id: int) -> dict[int, str | None]:
    return {thread_id: title for thread_id, title, _ in store.list_topics(chat_id)}


def test_set_persists_title() -> None:
    store = fresh_store()
    store.set(100, 5, "ses_abc", 1, context="balam", title="My topic")
    assert _titles(store, 100) == {5: "My topic"}


def test_set_without_title_preserves_existing() -> None:
    # persist_session re-saves the row without a title; the stored one must stay.
    store = fresh_store()
    store.set(100, 5, "ses_abc", 1, context="balam", title="My topic")
    store.set(100, 5, "ses_def", 2, context="balam")
    assert _titles(store, 100) == {5: "My topic"}


def test_set_title_updates_in_place() -> None:
    store = fresh_store()
    store.set(100, 5, "ses_abc", 1, context="balam", title="Old")
    store.set_title(100, 5, "New")
    assert _titles(store, 100) == {5: "New"}


def test_set_title_noop_for_unmapped_topic() -> None:
    store = fresh_store()
    store.set_title(100, 5, "Whatever")  # no row yet — must not raise or create one
    assert store.list_topics(100) == []


def test_list_topics_excludes_general_and_orders_newest_first() -> None:
    store = fresh_store()
    store.set(100, None, "ses_general", 1, context="balam", title="General")
    store.set(100, 7, "ses_b", 3, context="scratch", title="Second")
    store.set(100, 5, "ses_a", 2, context="balam", title="First")
    assert store.list_topics(100) == [(7, "Second", "scratch"), (5, "First", "balam")]


def test_list_topics_is_scoped_per_chat() -> None:
    store = fresh_store()
    store.set(100, 5, "ses_a", 1, context="balam", title="A")
    store.set(200, 6, "ses_b", 1, context="balam", title="B")
    assert store.list_topics(100) == [(5, "A", "balam")]


def test_purge_clears_every_per_topic_table() -> None:
    store = fresh_store()
    store.set(100, 5, "ses_abc", 1, context="balam", title="Doomed")
    store.mark_auto_named(100, 5)
    store.set_effort_override(100, 5, "high")

    store.purge(100, 5)

    assert store.get_row(100, 5) is None
    assert store.is_auto_named(100, 5) is False
    assert store.get_overrides(100, 5) == (None, None, None)
    assert store.list_topics(100) == []


def test_migrates_schema_without_title_column(tmp_path) -> None:
    # A DB predating the title column gains it on open, with NULL for old rows.
    path = str(tmp_path / "no_title.db")
    db = sqlite3.connect(path)
    db.execute(
        """
        CREATE TABLE topic_sessions (
            chat_id INTEGER, thread_id INTEGER, session_id TEXT, created_at INTEGER,
            context TEXT, PRIMARY KEY (chat_id, thread_id)
        )
        """
    )
    db.execute("INSERT INTO topic_sessions VALUES (100, 5, 'ses_old', 1, 'balam')")
    db.commit()
    db.close()

    store = SessionStore(path)
    assert store.list_topics(100) == [(5, None, "balam")]
    store.set_title(100, 5, "Backfilled")
    assert _titles(store, 100) == {5: "Backfilled"}


# --- schedules (/schedule, ADR-0016) ------------------------------------------


def _add(store: SessionStore, **overrides) -> int:
    base = {
        "chat_id": 100,
        "context": "chaska",
        "prompt": "plan my day",
        "kind": "daily",
        "hour": 7,
        "minute": 30,
        "days": None,
        "created_at": 1_700_000_000_000,
    }
    base.update(overrides)
    return store.add_schedule(**base)  # type: ignore[arg-type]


def test_add_schedule_round_trips() -> None:
    store = fresh_store()
    schedule_id = _add(store)
    row = store.get_schedule(schedule_id)
    assert row is not None
    assert (row.chat_id, row.context, row.prompt) == (100, "chaska", "plan my day")
    assert (row.kind, row.hour, row.minute, row.days) == ("daily", 7, 30, None)
    # New schedules are on, and have never run.
    assert row.enabled == 1
    assert row.last_run_at is None


def test_schedule_days_are_stored_as_csv() -> None:
    store = fresh_store()
    row = store.get_schedule(_add(store, kind="weekdays", days="0,1,2,3,4"))
    assert row is not None and row.days == "0,1,2,3,4"


def test_list_schedules_is_scoped_per_chat_and_ordered_by_id() -> None:
    store = fresh_store()
    first = _add(store)
    second = _add(store, hour=9)
    _add(store, chat_id=200)
    assert [row.id for row in store.list_schedules(100)] == [first, second]
    assert [row.chat_id for row in store.list_schedules(200)] == [200]


def test_all_schedules_spans_chats() -> None:
    # What boot registration walks: the JobQueue is global, not per chat.
    store = fresh_store()
    _add(store)
    _add(store, chat_id=200)
    assert {row.chat_id for row in store.all_schedules()} == {100, 200}


def test_get_schedule_is_none_when_unknown() -> None:
    assert fresh_store().get_schedule(999) is None


def test_delete_schedule_reports_whether_it_existed() -> None:
    store = fresh_store()
    schedule_id = _add(store)
    assert store.delete_schedule(schedule_id) is True
    assert store.delete_schedule(schedule_id) is False
    assert store.get_schedule(schedule_id) is None


def test_set_schedule_enabled_toggles_without_losing_the_row() -> None:
    store = fresh_store()
    schedule_id = _add(store)
    assert store.set_schedule_enabled(schedule_id, False) is True
    assert store.get_schedule(schedule_id).enabled == 0  # type: ignore[union-attr]
    store.set_schedule_enabled(schedule_id, True)
    assert store.get_schedule(schedule_id).enabled == 1  # type: ignore[union-attr]
    assert store.set_schedule_enabled(999, False) is False


def test_mark_schedule_run_stamps_the_row() -> None:
    store = fresh_store()
    schedule_id = _add(store)
    store.mark_schedule_run(schedule_id, 1_700_000_123_000)
    assert store.get_schedule(schedule_id).last_run_at == 1_700_000_123_000  # type: ignore[union-attr]


def test_fresh_db_lands_on_schema_version_7() -> None:
    store = fresh_store()
    assert store._db.execute("PRAGMA user_version").fetchone()[0] == 8


def test_migrates_v2_database_to_schedules(tmp_path) -> None:
    # An existing DB at the title-column level (v2) gains the schedules table
    # without touching the rows it already holds.
    path = str(tmp_path / "v2.db")
    db = sqlite3.connect(path)
    db.execute(
        """
        CREATE TABLE topic_sessions (
            chat_id INTEGER, thread_id INTEGER, session_id TEXT, created_at INTEGER,
            context TEXT, title TEXT, PRIMARY KEY (chat_id, thread_id)
        )
        """
    )
    db.execute("INSERT INTO topic_sessions VALUES (100, 5, 'ses_old', 1, 'balam', 'Old')")
    db.execute("PRAGMA user_version = 2")
    db.commit()
    db.close()

    store = SessionStore(path)
    assert store._db.execute("PRAGMA user_version").fetchone()[0] == 8
    assert store.list_topics(100) == [(5, "Old", "balam")]
    assert store.all_schedules() == []
    schedule_id = _add(store)
    assert store.get_schedule(schedule_id) is not None


def test_migrates_v3_schedules_to_modes(tmp_path) -> None:
    # The live DB: a v3 schedules table holding the briefing, and no mode column.
    # The row survives and keeps opening topics, so an upgrade changes nothing.
    path = str(tmp_path / "v3.db")
    db = sqlite3.connect(path)
    db.execute(
        """
        CREATE TABLE schedules (
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
            context TEXT NOT NULL, prompt TEXT NOT NULL, kind TEXT NOT NULL,
            hour INTEGER NOT NULL, minute INTEGER NOT NULL, days TEXT,
            enabled INTEGER NOT NULL DEFAULT 1, created_at INTEGER NOT NULL,
            last_run_at INTEGER
        )
        """
    )
    db.execute(
        "INSERT INTO schedules (chat_id, context, prompt, kind, hour, minute, created_at)"
        " VALUES (100, 'jambo', 'brief', 'daily', 8, 0, 1)"
    )
    db.execute("PRAGMA user_version = 3")
    db.commit()
    db.close()

    store = SessionStore(path)
    assert store._db.execute("PRAGMA user_version").fetchone()[0] == 8
    row = store.get_schedule(1)
    assert row is not None
    assert (row.prompt, row.mode) == ("brief", "topic")
    assert store.set_schedule_mode(1, "headless")
    assert store.get_schedule(1).mode == "headless"  # type: ignore[union-attr]


def test_migrates_v6_integration_messages_to_idempotency_keys(tmp_path) -> None:
    # A v6 DB already holds a posted card. It survives without a key, and new
    # posts can be found by theirs.
    path = str(tmp_path / "v6.db")
    SessionStore(path)._db.close()
    db = sqlite3.connect(path)
    db.execute("DROP INDEX IF EXISTS integration_messages_by_key")
    db.execute("ALTER TABLE integration_messages DROP COLUMN idempotency_key")
    db.execute(
        "INSERT INTO integration_messages VALUES (-100, 41, 'inbox', 7, 'old card', NULL, NULL, 1)"
    )
    db.execute("PRAGMA user_version = 6")
    db.commit()
    db.close()

    store = SessionStore(path)
    assert store._db.execute("PRAGMA user_version").fetchone()[0] == 8
    old = store.get_integration_message(-100, 41)
    assert old is not None and old.text == "old card"
    store.add_integration_message(old._replace(message_id=42), idempotency_key="n-1")
    found = store.integration_message_by_key(-100, "inbox", "n-1")
    assert found is not None and found.message_id == 42
    assert store.integration_message_by_key(-100, "other", "n-1") is None


def test_add_schedule_stores_its_mode() -> None:
    store = SessionStore(":memory:")
    schedule_id = store.add_schedule(
        chat_id=100,
        context="jambo",
        prompt="sync",
        kind="daily",
        hour=7,
        minute=30,
        days=None,
        created_at=0,
        mode="headless",
    )
    assert store.get_schedule(schedule_id).mode == "headless"  # type: ignore[union-attr]
    assert store.set_schedule_mode(999, "headless") is False


def test_migrates_v4_database_to_integrations(tmp_path) -> None:
    # The live DB before integrations (ADR-0018): it gains the three tables and
    # keeps its schedules.
    path = str(tmp_path / "v4.db")
    SessionStore(path).close()
    db = sqlite3.connect(path)
    for table in ("integration_topics", "integration_messages", "integration_buttons"):
        db.execute(f"DROP TABLE {table}")
    db.execute("PRAGMA user_version = 4")
    db.commit()
    db.close()

    store = SessionStore(path)
    assert store._db.execute("PRAGMA user_version").fetchone()[0] == 8
    store.set_integration_topic(100, "Payments", 7)
    assert store.integration_topic(100, "Payments") == 7
    assert store.claim_integration_button("missing") is None


def test_migrates_v5_schedules_to_titles(tmp_path) -> None:
    # The live DB before schedule titles: a schedules table with no title column.
    # Its rows survive untitled, so their topics keep the prompt-based name.
    path = str(tmp_path / "v5.db")
    db = sqlite3.connect(path)
    db.execute(
        """
        CREATE TABLE schedules (
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
            context TEXT NOT NULL, prompt TEXT NOT NULL, kind TEXT NOT NULL,
            hour INTEGER NOT NULL, minute INTEGER NOT NULL, days TEXT,
            enabled INTEGER NOT NULL DEFAULT 1, created_at INTEGER NOT NULL,
            last_run_at INTEGER, mode TEXT NOT NULL DEFAULT 'topic'
        )
        """
    )
    db.execute(
        "INSERT INTO schedules (chat_id, context, prompt, kind, hour, minute, created_at)"
        " VALUES (100, 'charlie', 'Food log.', 'daily', 7, 0, 1)"
    )
    db.execute("PRAGMA user_version = 5")
    db.commit()
    db.close()

    store = SessionStore(path)
    assert store._db.execute("PRAGMA user_version").fetchone()[0] == 8
    row = store.get_schedule(1)
    assert row is not None
    assert (row.prompt, row.mode, row.title) == ("Food log.", "topic", None)


def test_set_schedule_title_sets_and_clears() -> None:
    store = fresh_store()
    schedule_id = _add(store)
    assert store.set_schedule_title(schedule_id, "Food log, {date}")
    assert store.get_schedule(schedule_id).title == "Food log, {date}"  # type: ignore[union-attr]
    assert store.set_schedule_title(schedule_id, None)
    assert store.get_schedule(schedule_id).title is None  # type: ignore[union-attr]
    assert store.set_schedule_title(999, "x") is False


def test_migrates_v7_schedules_to_threads(tmp_path) -> None:
    path = str(tmp_path / "v7.db")
    old = SessionStore(path)
    schedule_id = _add(old)
    old._db.execute("ALTER TABLE schedules DROP COLUMN thread_id")
    old._db.execute("PRAGMA user_version = 7")
    old._db.commit()
    old.close()

    store = SessionStore(path)
    assert store._db.execute("PRAGMA user_version").fetchone()[0] == 8
    assert store.get_schedule(schedule_id).thread_id is None  # type: ignore[union-attr]
    store.set_schedule_thread(schedule_id, 555)
    assert store.get_schedule(schedule_id).thread_id == 555  # type: ignore[union-attr]
