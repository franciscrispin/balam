"""Scheduled prompts (/schedule, ADR-0016).

Three things get their own attention here, because each is a silent failure if
wrong: the Python↔PTB weekday conversion, the timezone the times are read in, and
the missed-run catch-up window.
"""

import asyncio
import datetime as dt
import re
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from telegram.ext import JobQueue

from balam import schedules as S
from balam.agent.opencode_backend import OpenCodeBackend
from balam.approvals import PendingApprovals
from balam.contexts import ContextConfig, ContextsConfig
from balam.headless import HeadlessResult
from balam.router import Router, TopicRef
from balam.store import SessionStore
from balam.turns import TurnRegistry, start_prompt

SGT = ZoneInfo("Asia/Singapore")
SUPERGROUP = -1001234567890


# --- parse_when: the three v1 forms -------------------------------------------


def test_parse_daily() -> None:
    when = S.parse_when(["daily", "07:30"])
    assert (when.kind, when.hour, when.minute, when.days) == ("daily", 7, 30, ())
    assert when.days_csv is None


def test_parse_weekdays_is_monday_to_friday() -> None:
    when = S.parse_when(["weekdays", "09:00"])
    assert when.kind == "weekdays"
    assert when.days == (0, 1, 2, 3, 4)  # Python numbering: Mon=0
    assert when.days_csv == "0,1,2,3,4"


def test_parse_single_weekday() -> None:
    when = S.parse_when(["fri", "17:00"])
    assert (when.kind, when.hour, when.minute, when.days) == ("dow", 17, 0, (4,))


def test_parse_accepts_long_and_alternate_weekday_spellings() -> None:
    assert S.parse_when(["Monday", "08:00"]).days == (0,)
    assert S.parse_when(["tues", "08:00"]).days == (1,)
    assert S.parse_when(["THURS", "08:00"]).days == (3,)


def test_parse_accepts_a_single_digit_hour() -> None:
    assert S.parse_when(["daily", "7:05"]).at == "07:05"


@pytest.mark.parametrize(
    "tokens",
    [
        [],
        ["daily"],
        ["daily", "0730"],
        ["daily", "25:00"],
        ["daily", "07:99"],
        ["daily", "seven"],
        ["hourly", "07:30"],
        ["someday", "07:30"],
    ],
)
def test_parse_rejects_junk_with_the_examples(tokens: list[str]) -> None:
    with pytest.raises(S.ScheduleError) as exc:
        S.parse_when(tokens)
    # The error shows the accepted forms rather than a grammar dump.
    for example in S.WHEN_EXAMPLES:
        assert example in str(exc.value)


# --- describe ------------------------------------------------------------------


def test_describe_reads_back_each_form() -> None:
    assert S.describe(S.parse_when(["daily", "07:30"])) == "every day at 07:30"
    assert S.describe(S.parse_when(["weekdays", "09:00"])) == "Mon–Fri at 09:00"
    assert S.describe(S.parse_when(["fri", "17:00"])) == "every Fri at 17:00"


# --- the weekday conversion PTB gets backwards --------------------------------


def test_ptb_days_shifts_python_weekdays_onto_sunday_zero() -> None:
    # PTB's run_daily numbers 0-6 as Sunday-Saturday; datetime.weekday() is
    # Monday-Sunday. Getting this wrong shifts every schedule by one day.
    assert JobQueue._CRON_MAPPING == ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
    assert S._ptb_days((0,)) == (1,)  # Mon
    assert S._ptb_days((4,)) == (5,)  # Fri
    assert S._ptb_days((6,)) == (0,)  # Sun
    assert S._ptb_days(S.WORKWEEK) == (1, 2, 3, 4, 5)


def test_ptb_day_names_match_the_python_weekday_they_came_from() -> None:
    for python_day in range(7):
        (ptb_day,) = S._ptb_days((python_day,))
        # 2026-01-05 is a Monday, so +python_day lands on that weekday.
        date = dt.date(2026, 1, 5) + dt.timedelta(days=python_day)
        assert JobQueue._CRON_MAPPING[ptb_day] == date.strftime("%a").lower()


# --- previous_due --------------------------------------------------------------


def _at(year: int, month: int, day: int, hour: int, minute: int = 0, tz=SGT) -> dt.datetime:
    return dt.datetime(year, month, day, hour, minute, tzinfo=tz)


def test_previous_due_daily_before_the_time_is_yesterday() -> None:
    when = S.parse_when(["daily", "07:30"])
    assert S.previous_due(when, _at(2026, 7, 31, 7, 0)) == _at(2026, 7, 30, 7, 30)


def test_previous_due_daily_after_the_time_is_today() -> None:
    when = S.parse_when(["daily", "07:30"])
    assert S.previous_due(when, _at(2026, 7, 31, 8, 0)) == _at(2026, 7, 31, 7, 30)


def test_previous_due_at_exactly_the_due_minute_is_now() -> None:
    when = S.parse_when(["daily", "07:30"])
    assert S.previous_due(when, _at(2026, 7, 31, 7, 30)) == _at(2026, 7, 31, 7, 30)


def test_previous_due_weekdays_skips_back_over_the_weekend() -> None:
    when = S.parse_when(["weekdays", "09:00"])
    # 2026-08-02 is a Sunday; the last weekday run was Friday the 31st.
    assert S.previous_due(when, _at(2026, 8, 2, 12, 0)) == _at(2026, 7, 31, 9, 0)


def test_previous_due_single_weekday_goes_back_a_full_week() -> None:
    when = S.parse_when(["fri", "17:00"])
    # Friday 2026-07-31 at noon: today's 17:00 hasn't happened, so last week's did.
    assert S.previous_due(when, _at(2026, 7, 31, 12, 0)) == _at(2026, 7, 24, 17, 0)


def test_previous_due_follows_the_wall_clock_across_a_dst_change() -> None:
    # Singapore has no DST, but the tz-aware path must not assume that: a 07:30
    # schedule stays 07:30 local, so its UTC offset changes at the transition.
    ny = ZoneInfo("America/New_York")
    when = S.parse_when(["daily", "07:30"])
    # 2026-03-08 is spring-forward in the US.
    before = S.previous_due(when, _at(2026, 3, 7, 12, 0, tz=ny))
    after = S.previous_due(when, _at(2026, 3, 9, 12, 0, tz=ny))
    assert (before.hour, before.minute) == (7, 30)
    assert (after.hour, after.minute) == (7, 30)
    assert before.utcoffset() == dt.timedelta(hours=-5)  # EST
    assert after.utcoffset() == dt.timedelta(hours=-4)  # EDT


# --- due_catch_up: what a restart should and shouldn't re-run ------------------


def _schedule(**overrides) -> S.Schedule:
    base = dict(
        id=1,
        chat_id=SUPERGROUP,
        context="chaska",
        prompt="plan my day",
        kind="daily",
        hour=7,
        minute=30,
        days=(),
        enabled=True,
        created_at=0,
        last_run_at=None,
    )
    base.update(overrides)
    return S.Schedule(**base)  # type: ignore[arg-type]


def _ms(when: dt.datetime) -> int:
    return int(when.timestamp() * 1000)


def test_catch_up_fires_a_run_missed_minutes_ago() -> None:
    # The failure this exists for: a restart at 07:29 losing the 07:30 brief.
    now = _at(2026, 7, 31, 7, 45)
    assert S.due_catch_up(_schedule(), now) == _at(2026, 7, 31, 7, 30)


def test_catch_up_skips_a_run_already_stamped() -> None:
    due = _at(2026, 7, 31, 7, 30)
    schedule = _schedule(last_run_at=_ms(due))
    assert S.due_catch_up(schedule, _at(2026, 7, 31, 7, 45)) is None


def test_catch_up_still_fires_when_the_stamp_predates_this_occurrence() -> None:
    # Yesterday's run must not suppress today's.
    schedule = _schedule(last_run_at=_ms(_at(2026, 7, 30, 7, 30)))
    assert S.due_catch_up(schedule, _at(2026, 7, 31, 7, 45)) == _at(2026, 7, 31, 7, 30)


def test_catch_up_skips_outside_the_window() -> None:
    # A VM that was off for a week must not produce seven topics at boot.
    now = _at(2026, 7, 31, 20, 0)  # 12.5h after the 07:30 due time
    assert S.due_catch_up(_schedule(), now) is None


def test_catch_up_window_edge_is_inclusive() -> None:
    now = _at(2026, 7, 31, 7, 30) + S.CATCH_UP_WINDOW
    assert S.due_catch_up(_schedule(), now) is not None
    assert S.due_catch_up(_schedule(), now + dt.timedelta(seconds=1)) is None


def test_catch_up_ignores_a_disabled_schedule() -> None:
    assert S.due_catch_up(_schedule(enabled=False), _at(2026, 7, 31, 7, 45)) is None


# --- JobQueue registration -----------------------------------------------------


def _store_with(*schedules_kwargs: dict) -> SessionStore:
    store = SessionStore(":memory:")
    for kwargs in schedules_kwargs:
        base = {
            "chat_id": SUPERGROUP,
            "context": "chaska",
            "prompt": "plan my day",
            "kind": "daily",
            "hour": 7,
            "minute": 30,
            "days": None,
            "created_at": 0,
        }
        base.update(kwargs)
        store.add_schedule(**base)  # type: ignore[arg-type]
    return store


def test_register_one_names_the_job_after_the_schedule() -> None:
    queue = JobQueue()
    S.register_one(queue, _schedule(id=7), SGT)
    assert [job.name for job in queue.get_jobs_by_name("schedule:7")] == ["schedule:7"]


def test_re_registering_replaces_rather_than_duplicates() -> None:
    # An edit must not leave the old timer behind, or the prompt fires twice.
    queue = JobQueue()
    S.register_one(queue, _schedule(id=7), SGT)
    S.register_one(queue, _schedule(id=7, hour=9), SGT)
    assert len(queue.get_jobs_by_name("schedule:7")) == 1


def test_register_one_skips_a_disabled_schedule() -> None:
    queue = JobQueue()
    S.register_one(queue, _schedule(id=7, enabled=False), SGT)
    assert queue.get_jobs_by_name("schedule:7") == ()


def test_unregister_removes_the_timer_and_reports_how_many() -> None:
    queue = JobQueue()
    S.register_one(queue, _schedule(id=7), SGT)
    assert S.unregister(queue, 7) == 1
    assert queue.get_jobs_by_name("schedule:7") == ()
    assert S.unregister(queue, 7) == 0


def test_register_all_registers_only_the_enabled_ones() -> None:
    store = _store_with({}, {"hour": 9}, {})
    store.set_schedule_enabled(2, False)
    queue = JobQueue()
    assert S.register_all(queue, store, SGT) == 2
    assert queue.get_jobs_by_name("schedule:2") == ()
    assert len(queue.get_jobs_by_name("schedule:1")) == 1
    assert len(queue.get_jobs_by_name("schedule:3")) == 1


def test_registered_job_carries_the_configured_timezone() -> None:
    queue = JobQueue()
    S.register_one(queue, _schedule(id=7), SGT)
    (job,) = queue.get_jobs_by_name("schedule:7")
    assert job.job.trigger.timezone.key == "Asia/Singapore"


# --- monthly -------------------------------------------------------------------


def test_parse_monthly_takes_a_day_then_a_time() -> None:
    when = S.parse_when(["monthly", "15", "09:00"])
    assert (when.kind, when.hour, when.minute, when.month_day) == ("monthly", 9, 0, 15)
    assert when.days == ()
    assert when.days_csv == "15"
    assert when.token_count == 3
    assert S.parse_when(["daily", "07:30"]).token_count == 2


def test_parse_monthly_accepts_ordinals_and_last() -> None:
    assert S.parse_when(["monthly", "1st", "09:00"]).month_day == 1
    assert S.parse_when(["Monthly", "LAST", "09:00"]).month_day == S.LAST_DAY


@pytest.mark.parametrize(
    "tokens",
    [
        ["monthly", "09:00"],
        ["monthly", "0", "09:00"],
        ["monthly", "29", "09:00"],
        ["monthly", "31", "09:00"],
        ["monthly", "first", "09:00"],
        ["monthly", "15", "9am"],
    ],
)
def test_parse_monthly_rejects_days_not_in_every_month(tokens: list[str]) -> None:
    # 29-31 would be silently skipped by PTB in shorter months.
    with pytest.raises(S.ScheduleError):
        S.parse_when(tokens)


def test_describe_monthly() -> None:
    assert S.describe(S.parse_when(["monthly", "1", "09:00"])) == "monthly on the 1st at 09:00"
    assert S.describe(S.parse_when(["monthly", "22", "09:00"])) == "monthly on the 22nd at 09:00"
    assert S.describe(S.parse_when(["monthly", "12", "09:00"])) == "monthly on the 12th at 09:00"
    assert (
        S.describe(S.parse_when(["monthly", "last", "18:00"])) == "monthly on the last day at 18:00"
    )


def test_monthly_round_trips_through_the_store() -> None:
    when = S.parse_when(["monthly", "last", "18:00"])
    store = _store_with({"kind": when.kind, "hour": 18, "minute": 0, "days": when.days_csv})
    (row,) = store.all_schedules()
    assert S.Schedule.from_row(row).when == when


def test_previous_due_monthly_this_month_or_last() -> None:
    when = S.parse_when(["monthly", "15", "09:00"])
    assert S.previous_due(when, _at(2026, 7, 20, 12)) == _at(2026, 7, 15, 9)
    assert S.previous_due(when, _at(2026, 7, 15, 8)) == _at(2026, 6, 15, 9)
    # January wraps back to the previous December.
    assert S.previous_due(when, _at(2026, 1, 10, 12)) == _at(2025, 12, 15, 9)


def test_previous_due_monthly_last_day_follows_month_length() -> None:
    when = S.parse_when(["monthly", "last", "18:00"])
    assert S.previous_due(when, _at(2026, 3, 10, 12)) == _at(2026, 2, 28, 18)
    assert S.previous_due(when, _at(2028, 3, 10, 12)) == _at(2028, 2, 29, 18)  # leap year
    assert S.previous_due(when, _at(2026, 4, 30, 18)) == _at(2026, 4, 30, 18)


def test_catch_up_fires_a_missed_monthly_run() -> None:
    schedule = _schedule(kind="monthly", hour=9, minute=0, month_day=1)
    assert S.due_catch_up(schedule, _at(2026, 8, 1, 10)) == _at(2026, 8, 1, 9)
    assert S.due_catch_up(schedule, _at(2026, 8, 2, 10)) is None


def test_register_one_uses_a_monthly_trigger_on_that_day() -> None:
    queue = JobQueue()
    S.register_one(queue, _schedule(id=7, kind="monthly", month_day=S.LAST_DAY), SGT)
    (job,) = queue.get_jobs_by_name("schedule:7")
    fields = {f.name: str(f) for f in job.job.trigger.fields}
    assert fields["day"] == "last"
    assert (fields["hour"], fields["minute"]) == ("7", "30")
    assert job.job.trigger.timezone.key == "Asia/Singapore"


# --- firing: the integration seam ----------------------------------------------


class _FakeOpenCode:
    def __init__(self) -> None:
        self._n = 0

    async def create_session(self, title: str, **_: object) -> str:
        self._n += 1
        return f"ses_{self._n}"

    async def session_exists(self, session_id: str, **_: object) -> bool:
        return True

    async def update_session_permission(self, session_id: str, **_: object) -> None:
        return None


class _FakeBot:
    def __init__(self, *, new_thread_id: int = 555) -> None:
        self.id = 12345
        self._new_thread_id = new_thread_id
        self.created_topics: list[tuple[int, str]] = []
        self.sent: list[tuple[int, str, int | None]] = []

    async def create_forum_topic(self, *, chat_id: int, name: str) -> SimpleNamespace:
        self.created_topics.append((chat_id, name))
        return SimpleNamespace(message_thread_id=self._new_thread_id, name=name)

    async def send_message(
        self, *, chat_id: int, text: str, message_thread_id: int | None = None, **_: object
    ) -> None:
        self.sent.append((chat_id, text, message_thread_id))


class _FailingTopicBot(_FakeBot):
    async def create_forum_topic(self, *, chat_id: int, name: str):
        raise RuntimeError("not a forum supergroup")


def _fire_env(bot: _FakeBot | None = None, store: SessionStore | None = None):
    """A (context, store, bot, turns) tuple wired the way a job callback sees it."""
    bot = bot or _FakeBot()
    store = store or _store_with({})
    contexts = ContextsConfig(
        default_context="chaska",
        contexts={"chaska": ContextConfig(directory="/work/chaska", description="Chaska")},
    )
    router = Router(store, _FakeOpenCode(), contexts)
    turns = TurnRegistry()
    queue = JobQueue()
    application = SimpleNamespace(
        bot_data={
            "router": router,
            "store": store,
            "turns": turns,
            "backend": OpenCodeBackend(_FakeOpenCode()),
            "pending": PendingApprovals(),
            "config": SimpleNamespace(timezone=SGT, tool_stream="collapsed"),
        },
        job_queue=queue,
    )
    context = SimpleNamespace(application=application, bot=bot)
    return context, store, bot, turns


async def test_run_schedule_opens_a_topic_and_starts_an_unattended_turn(monkeypatch) -> None:
    captured: dict[str, object] = {}

    async def fake_stream_reply(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    context, store, bot, turns = _fire_env()
    assert await S.run_schedule(context, S.Schedule.from_row(store.get_schedule(1))) is True

    turn = turns.get(SUPERGROUP, 555)
    assert turn is not None
    await turn.task

    # A fresh topic, named after the prompt exactly as /new <ctx> <prompt> names it.
    assert bot.created_topics == [(SUPERGROUP, "chaska: plan my day")]
    # It is bound to the schedule's context, and the prompt ran there.
    assert (
        context.application.bot_data["router"].current_context_name(TopicRef(SUPERGROUP, 555, "t"))
        == "chaska"
    )
    assert captured["prompt"] == "plan my day"
    assert captured["thread_id"] == 555
    assert captured["directory"] == "/work/chaska"
    # The whole point of §6: nobody is watching this turn.
    assert captured["unattended"] is True


async def test_run_schedule_stamps_the_run_before_starting_the_turn(monkeypatch) -> None:
    # Written at the start, not the end: a crash mid-turn must not make catch-up
    # re-fire the whole thing on restart. Read the stamp from *inside* the turn.
    context, store, _bot, turns = _fire_env()
    seen: dict[str, object] = {}

    async def fake_stream_reply(**_: object) -> None:
        seen["last_run_at"] = store.get_schedule(1).last_run_at  # type: ignore[union-attr]
        raise RuntimeError("turn dies here")

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)
    await S.run_schedule(context, S.Schedule.from_row(store.get_schedule(1)))
    await turns.get(SUPERGROUP, 555).task  # type: ignore[union-attr]

    assert seen["last_run_at"] is not None
    # And it survives the failed turn, so the restart won't repeat it.
    assert store.get_schedule(1).last_run_at is not None  # type: ignore[union-attr]


async def test_run_schedule_parks_a_schedule_whose_context_vanished() -> None:
    # config.yaml can lose a context under a schedule that names it. Raising into
    # the JobQueue's error handler would hide that from the owner forever.
    context, store, bot, turns = _fire_env()
    store.add_schedule(
        chat_id=SUPERGROUP,
        context="gone",
        prompt="p",
        kind="daily",
        hour=7,
        minute=30,
        days=None,
        created_at=0,
    )
    schedule = S.Schedule.from_row(store.get_schedule(2))
    S.register_one(context.application.job_queue, schedule, SGT)

    assert await S.run_schedule(context, schedule) is False

    assert store.get_schedule(2).enabled == 0  # type: ignore[union-attr]
    assert context.application.job_queue.get_jobs_by_name("schedule:2") == ()
    assert any("parked" in text for _chat, text, _thread in bot.sent)
    assert bot.created_topics == []
    assert turns.get(SUPERGROUP, 555) is None


async def test_run_schedule_reports_a_topic_it_could_not_open() -> None:
    context, store, _bot, turns = _fire_env(bot=_FailingTopicBot())
    bot = context.bot
    assert await S.run_schedule(context, S.Schedule.from_row(store.get_schedule(1))) is False
    assert any("Schedule #1" in text for _chat, text, _thread in bot.sent)
    assert turns.get(SUPERGROUP, 555) is None


async def test_run_schedule_marks_a_catch_up_run_as_late(monkeypatch) -> None:
    async def fake_stream_reply(**_: object) -> None:
        return None

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)
    context, store, bot, turns = _fire_env()
    await S.run_schedule(
        context,
        S.Schedule.from_row(store.get_schedule(1)),
        late_for=_at(2026, 7, 31, 7, 30),
    )
    await turns.get(SUPERGROUP, 555).task  # type: ignore[union-attr]

    # The note lands in the new topic, so a 09:12 brief doesn't read as 09:12 work.
    assert any("Late run" in text and thread == 555 for _chat, text, thread in bot.sent)


async def test_fire_skips_a_deleted_schedule() -> None:
    context, store, bot, _turns = _fire_env()
    store.delete_schedule(1)
    context.job = SimpleNamespace(data=1)
    await S.fire(context)
    assert bot.created_topics == []


async def test_fire_skips_a_disabled_schedule() -> None:
    context, store, bot, _turns = _fire_env()
    store.set_schedule_enabled(1, False)
    context.job = SimpleNamespace(data=1)
    await S.fire(context)
    assert bot.created_topics == []


async def test_fire_does_not_double_run_an_occurrence_catch_up_already_took() -> None:
    # Boot inside the due minute is the one window where the timer and catch-up
    # can both claim the same occurrence.
    context, store, bot, _turns = _fire_env()
    due = S.previous_due(S.parse_when(["daily", "07:30"]), dt.datetime.now(SGT))
    store.mark_schedule_run(1, _ms(due))
    context.job = SimpleNamespace(data=1)
    await S.fire(context)
    assert bot.created_topics == []


async def test_catch_up_runs_only_what_is_due(monkeypatch) -> None:
    async def fake_stream_reply(**_: object) -> None:
        return None

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    now = dt.datetime.now(SGT).replace(microsecond=0)
    due_recently = (now - dt.timedelta(minutes=15)).timetz()
    long_past = (now - dt.timedelta(hours=10)).timetz()
    store = _store_with(
        {"hour": due_recently.hour, "minute": due_recently.minute},
        {"hour": long_past.hour, "minute": long_past.minute},
    )
    context, store, bot, _turns = _fire_env(store=store)

    assert await S.catch_up(context, now=now) == 1
    assert len(bot.created_topics) == 1
    # Only the recent one is stamped; the stale one is left alone for its timer.
    assert store.get_schedule(1).last_run_at is not None  # type: ignore[union-attr]
    assert store.get_schedule(2).last_run_at is None  # type: ignore[union-attr]

    # Idempotent: a second boot in the same window doesn't repeat the run.
    assert await S.catch_up(context, now=now) == 0


async def test_catch_up_survives_one_broken_schedule(monkeypatch) -> None:
    # One bad schedule must not abort boot or block the others.
    async def fake_stream_reply(**_: object) -> None:
        return None

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    now = dt.datetime.now(SGT).replace(microsecond=0)
    recent = (now - dt.timedelta(minutes=5)).timetz()
    store = _store_with(
        {"hour": recent.hour, "minute": recent.minute},
        {"hour": recent.hour, "minute": recent.minute},
    )
    context, store, bot, _turns = _fire_env(store=store)

    original = S.run_schedule

    async def exploding(ctx, schedule, **kwargs):
        if schedule.id == 1:
            raise RuntimeError("boom")
        return await original(ctx, schedule, **kwargs)

    monkeypatch.setattr(S, "run_schedule", exploding)
    assert await S.catch_up(context, now=now) == 1
    assert len(bot.created_topics) == 1


def test_summarize_collapses_and_truncates() -> None:
    assert S.summarize("plan  my\nday") == "plan my day"
    assert S.summarize("x" * 100, limit=10) == "x" * 9 + "…"


# --- headless schedules (ADR-0016 amendment) -----------------------------------


async def _run_headless_schedule(monkeypatch, result, **kwargs):
    """Run schedule #1 headless, with ``run_headless`` stubbed to ``result``."""
    seen: dict[str, object] = {}

    async def fake_run_headless(backend, resolved, prompt, **_):
        seen.update(resolved=resolved, prompt=prompt)
        return result

    monkeypatch.setattr("balam.schedules.run_headless", fake_run_headless)
    context, store, bot, turns = _fire_env()
    store.set_schedule_mode(1, "headless")
    started = await S.run_schedule(context, S.Schedule.from_row(store.get_schedule(1)), **kwargs)
    await asyncio.gather(*context.application.bot_data.get("headless_tasks", set()))
    return started, seen, store, bot, turns


async def test_headless_schedule_opens_no_topic_and_is_silent_when_it_works(monkeypatch) -> None:
    started, seen, store, bot, turns = await _run_headless_schedule(
        monkeypatch, HeadlessResult(answer="filled 4")
    )
    assert started is True
    assert bot.created_topics == []
    assert bot.sent == []
    assert turns.get(SUPERGROUP, 555) is None
    # It ran the prompt in the schedule's context, and was stamped like any run.
    assert seen["prompt"] == "plan my day"
    assert seen["resolved"].directory == "/work/chaska"  # type: ignore[attr-defined]
    assert store.get_schedule(1).last_run_at is not None  # type: ignore[union-attr]


async def test_headless_failure_is_reported_in_general(monkeypatch) -> None:
    result = HeadlessResult(answer="got halfway", error="rate limited", blocked=["denied write"])
    _started, _seen, _store, bot, _turns = await _run_headless_schedule(monkeypatch, result)
    assert len(bot.sent) == 1
    chat, text, thread = bot.sent[0]
    assert (chat, thread) == (SUPERGROUP, None)
    assert "#1 failed" in text and "rate limited" in text and "denied write" in text
    assert "got halfway" in text


async def test_headless_alert_is_reported_in_general(monkeypatch) -> None:
    result = HeadlessResult(answer="ALERT: WhatsApp bridge is logged out")
    _started, _seen, _store, bot, _turns = await _run_headless_schedule(monkeypatch, result)
    assert len(bot.sent) == 1
    chat, text, thread = bot.sent[0]
    assert (chat, thread) == (SUPERGROUP, None)
    assert "#1 raised an alert" in text and "logged out" in text


async def test_headless_alert_prefix_only_counts_at_the_start(monkeypatch) -> None:
    result = HeadlessResult(answer="All healthy, no ALERT: needed")
    _started, _seen, _store, bot, _turns = await _run_headless_schedule(monkeypatch, result)
    assert bot.sent == []


async def test_manual_headless_run_reports_success_where_it_was_asked(monkeypatch) -> None:
    _started, _seen, _store, bot, _turns = await _run_headless_schedule(
        monkeypatch, HeadlessResult(answer="filled 4"), report_thread=42, announce=True
    )
    assert len(bot.sent) == 1
    _chat, text, thread = bot.sent[0]
    assert thread == 42
    assert "finished" in text and "filled 4" in text


def test_headless_report_marks_a_late_run_and_trims_a_long_answer() -> None:
    schedule = S.Schedule.from_row(_store_with({}).get_schedule(1))  # type: ignore[arg-type]
    text = S.headless_report(
        schedule, HeadlessResult(answer="x" * 5000, error="boom"), late_for=_at(2026, 7, 31, 7, 30)
    )
    assert "late run, due 07:30" in text
    assert len(text) < 1200


# --- topic titles (ADR-0016 amendment) -----------------------------------------


def test_bare_date_renders_as_weekday_day_month() -> None:
    moment = _at(2026, 11, 9, 7, 0)
    assert S.render_title("Food log, {date}", "charlie", moment) == "Food log, Mon, 9 Nov"


def test_date_takes_strftime_codes_and_context_fills_in() -> None:
    moment = _at(2026, 11, 9, 7, 0)
    assert S.render_title("{context} {date:%d/%m}", "charlie", moment) == "charlie 09/11"


def test_rendered_title_fits_telegrams_limit() -> None:
    name = S.render_title("x" * 200, "charlie", _at(2026, 11, 9, 7, 0))
    assert len(name) == 128
    assert name.endswith("...")


@pytest.mark.parametrize(
    ("template", "problem"),
    [
        ("", "blank"),
        ("   ", "blank"),
        ("Food log, {day}", "Unknown placeholder {day}"),
        ("Food log, {}", "Unknown placeholder {}"),
        ("Food log, {date.year}", "Unknown placeholder {date.year}"),
        ("Food log, {date", "isn't a valid title"),
        ("{date:}", None),
    ],
)
def test_validate_title(template: str, problem: str | None) -> None:
    if problem is None:
        assert S.validate_title(template) == template
        return
    with pytest.raises(S.ScheduleError, match=re.escape(problem)):
        S.validate_title(template)


def test_validate_title_strips_and_keeps_literal_braces() -> None:
    assert S.validate_title("  {{log}} {date}  ") == "{{log}} {date}"
    assert S.render_title("{{log}} {date}", "c", _at(2026, 11, 9, 7, 0)) == "{log} Mon, 9 Nov"


async def test_a_titled_schedule_names_its_topic_from_the_template(monkeypatch) -> None:
    async def fake_stream_reply(**_: object) -> None:
        return None

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)
    monkeypatch.setattr(S, "_timezone", lambda _context: SGT)
    context, store, bot, turns = _fire_env()
    store.set_schedule_title(1, "Plan, {date:%Y}")
    await S.run_schedule(context, S.Schedule.from_row(store.get_schedule(1)))
    await turns.get(SUPERGROUP, 555).task  # type: ignore[union-attr]

    year = dt.datetime.now(SGT).year
    assert bot.created_topics == [(SUPERGROUP, f"Plan, {year}")]
    # Marked auto-named, so the first turn doesn't rename it after the prompt.
    assert store.is_auto_named(SUPERGROUP, 555)


async def test_a_late_titled_run_carries_the_date_it_was_due(monkeypatch) -> None:
    async def fake_stream_reply(**_: object) -> None:
        return None

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)
    context, store, bot, turns = _fire_env()
    store.set_schedule_title(1, "Food log, {date}")
    await S.run_schedule(
        context,
        S.Schedule.from_row(store.get_schedule(1)),
        late_for=_at(2026, 11, 9, 23, 30),
    )
    await turns.get(SUPERGROUP, 555).task  # type: ignore[union-attr]
    assert bot.created_topics == [(SUPERGROUP, "Food log, Mon, 9 Nov")]


# --- same-topic schedules (ADR-0016 amendment) ---------------------------------


class _TopicsBot(_FakeBot):
    """Hands out a new thread id per topic, and refuses sends to deleted ones."""

    def __init__(self) -> None:
        super().__init__(new_thread_id=554)
        self.deleted: set[int] = set()
        self.renamed: list[tuple[int, str]] = []

    async def create_forum_topic(self, *, chat_id: int, name: str) -> SimpleNamespace:
        self._new_thread_id += 1
        return await super().create_forum_topic(chat_id=chat_id, name=name)

    async def send_message(self, *, message_thread_id: int | None = None, **kwargs) -> None:
        if message_thread_id in self.deleted:
            raise RuntimeError("Message thread not found")
        await super().send_message(message_thread_id=message_thread_id, **kwargs)

    async def edit_forum_topic(self, *, chat_id: int, message_thread_id: int, name: str) -> None:
        self.renamed.append((message_thread_id, name))


def _same_env(monkeypatch):
    """A fire env whose schedule reuses its topic, plus the turns it streamed."""
    streamed: list[dict] = []

    async def fake_stream_reply(**kwargs: object) -> None:
        streamed.append(kwargs)

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)
    context, store, bot, turns = _fire_env(bot=_TopicsBot())
    store.set_schedule_mode(1, S.MODE_SAME)

    async def run(**kwargs) -> int:
        assert await S.run_schedule(context, S.Schedule.from_row(store.get_schedule(1)), **kwargs)
        thread_id = store.get_schedule(1).thread_id
        turn = turns.get(SUPERGROUP, thread_id)
        if turn is not None:
            await turn.task
        return thread_id

    return context, store, bot, turns, streamed, run


async def test_same_schedule_continues_its_topics_conversation(monkeypatch) -> None:
    _context, store, bot, _turns, streamed, run = _same_env(monkeypatch)
    assert await run() == 555
    assert await run() == 555

    assert len(bot.created_topics) == 1
    assert [call["thread_id"] for call in streamed] == [555, 555]
    assert all(call["unattended"] for call in streamed)
    assert streamed[0]["session_id"] == streamed[1]["session_id"]
    assert store.get_row(SUPERGROUP, 555) == (streamed[1]["session_id"], "chaska")
    assert sum("New run of schedule #1" in text for _c, text, t in bot.sent if t == 555) == 1


async def test_switching_to_same_carries_on_in_the_last_runs_topic(monkeypatch) -> None:
    _context, store, bot, _turns, _streamed, run = _same_env(monkeypatch)
    store.set_schedule_mode(1, S.MODE_TOPIC)
    assert await run() == 555
    assert await run() == 556
    store.set_schedule_mode(1, S.MODE_SAME)
    assert await run() == 556
    assert len(bot.created_topics) == 2


async def test_reset_gives_a_same_schedule_a_new_conversation(monkeypatch) -> None:
    context, _store, bot, _turns, streamed, run = _same_env(monkeypatch)
    await run()
    await context.application.bot_data["router"].reset_topic_session(TopicRef(SUPERGROUP, 555, "t"))
    assert await run() == 555
    assert len(bot.created_topics) == 1
    assert streamed[0]["session_id"] != streamed[1]["session_id"]


@pytest.mark.parametrize("through_balam", [True, False])
async def test_same_schedule_replaces_a_deleted_topic(monkeypatch, through_balam) -> None:
    _context, store, bot, _turns, _streamed, run = _same_env(monkeypatch)
    await run()
    bot.deleted.add(555)
    if through_balam:
        store.purge(SUPERGROUP, 555)

    assert await run() == 556
    assert await run() == 556
    assert store.get_row(SUPERGROUP, 555) is None


async def test_same_schedule_waits_for_a_busy_topic(monkeypatch) -> None:
    context, store, bot, turns, _streamed, run = _same_env(monkeypatch)
    await run()
    before = store.get_row(SUPERGROUP, 555)
    release = asyncio.Event()
    calls: list[dict] = []

    async def blocking_stream_reply(**kwargs: object) -> None:
        calls.append(kwargs)
        if len(calls) == 1:
            await release.wait()

    monkeypatch.setattr("balam.turns.stream_reply", blocking_stream_reply)
    assert await start_prompt(context, SUPERGROUP, 555, "owner's question", title="t")
    owner_turn = turns.get(SUPERGROUP, 555)
    await asyncio.sleep(0)

    assert await S.run_schedule(context, S.Schedule.from_row(store.get_schedule(1)))
    assert turns.queue_len(SUPERGROUP, 555) == 1
    assert any("topic is busy" in text for _c, text, _t in bot.sent)

    release.set()
    await owner_turn.task
    queued_turn = turns.get(SUPERGROUP, 555)
    if queued_turn is not None:  # it may already have finished
        await queued_turn.task
    assert [call["prompt"] for call in calls] == ["owner's question", "plan my day"]
    assert [call["session_id"] for call in calls] == [before[0], before[0]]
    assert calls[1]["unattended"] is True


async def test_same_schedule_renames_its_topic_only_for_a_dated_title(monkeypatch) -> None:
    _context, store, bot, _turns, _streamed, run = _same_env(monkeypatch)
    store.set_schedule_title(1, "Food log")
    await run()
    await run()
    assert bot.renamed == []

    store.set_schedule_title(1, "Food log, {date}")
    await run(late_for=_at(2026, 11, 9, 7, 30))
    assert bot.renamed == [(555, "Food log, Mon, 9 Nov")]
