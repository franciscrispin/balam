import os

import pytest

from balam.approvals import (
    EDIT_CATEGORY,
    READ_CATEGORIES,
    Choice,
    PendingApprovals,
    PendingPicks,
    Verdict,
    decide,
    is_edit,
    is_within,
    request_target_paths,
)

# --- is_within: realpath prefix check -----------------------------------------


def test_is_within_direct_child(tmp_path) -> None:
    base = str(tmp_path)
    assert is_within(os.path.join(base, "src", "foo.py"), [base]) is True


def test_is_within_exact_dir() -> None:
    assert is_within("/work/proj", ["/work/proj"]) is True


def test_is_within_rejects_outside() -> None:
    assert is_within("/etc/passwd", ["/work/proj"]) is False


def test_is_within_rejects_prefix_sibling() -> None:
    # /work/proj2 must NOT count as within /work/proj.
    assert is_within("/work/proj2/x", ["/work/proj"]) is False


def test_is_within_any_of_several_dirs() -> None:
    assert is_within("/extra/lib.py", ["/work/proj", "/extra"]) is True


def test_is_within_resolves_symlink_escape(tmp_path) -> None:
    # A symlink pointing outside the workspace can't smuggle a path inside it.
    base = tmp_path / "work"
    base.mkdir()
    outside = tmp_path / "secret"
    outside.mkdir()
    (outside / "f.txt").write_text("x")
    link = base / "link"
    link.symlink_to(outside)
    assert is_within(str(link / "f.txt"), [str(base)]) is False


def test_is_within_empty_path() -> None:
    assert is_within("", ["/work"]) is False


# --- is_edit: classification by OpenCode permission category ------------------


def test_edit_is_the_only_mutation_category() -> None:
    # edit/write/apply_patch all report category "edit"; reads are their own set.
    assert EDIT_CATEGORY == "edit"
    assert "read" in READ_CATEGORIES


def test_is_edit_true_only_for_edit_category() -> None:
    assert is_edit("edit") is True
    assert is_edit("bash") is False
    assert is_edit("read") is False


# --- decide: the directory-boundary matrix (keyed on category) ----------------

DIRS = ["/work/proj"]


def test_read_in_workspace_auto_allows() -> None:
    assert decide("read", ["/work/proj/a.py"], allowed_dirs=DIRS, accept_all_edits=False) is (
        Verdict.ALLOW
    )


def test_read_out_of_workspace_asks() -> None:
    assert decide("read", ["/etc/hosts"], allowed_dirs=DIRS, accept_all_edits=False) is Verdict.ASK


def test_read_without_a_resolvable_path_asks() -> None:
    assert decide("read", [], allowed_dirs=DIRS, accept_all_edits=False) is Verdict.ASK


def test_glob_in_workspace_allows() -> None:
    assert (
        decide("glob", ["/work/proj"], allowed_dirs=DIRS, accept_all_edits=False) is Verdict.ALLOW
    )


def test_edit_in_workspace_asks_without_accept_all() -> None:
    assert decide("edit", ["/work/proj/a.py"], allowed_dirs=DIRS, accept_all_edits=False) is (
        Verdict.ASK
    )


def test_edit_in_workspace_allows_with_accept_all() -> None:
    assert decide("edit", ["/work/proj/a.py"], allowed_dirs=DIRS, accept_all_edits=True) is (
        Verdict.ALLOW
    )


def test_edit_multifile_with_one_out_of_scope_asks_even_with_accept_all() -> None:
    # A multi-file apply_patch: a single out-of-workspace target still prompts.
    v = decide("edit", ["/work/proj/a.py", "/etc/x"], allowed_dirs=DIRS, accept_all_edits=True)
    assert v is Verdict.ASK


def test_edit_without_paths_asks_even_with_accept_all() -> None:
    assert decide("edit", [], allowed_dirs=DIRS, accept_all_edits=True) is Verdict.ASK


def test_bash_category_always_asks() -> None:
    assert decide("bash", [], allowed_dirs=DIRS, accept_all_edits=True) is Verdict.ASK


def test_unknown_category_asks() -> None:
    assert decide("webfetch", [], allowed_dirs=DIRS, accept_all_edits=True) is Verdict.ASK


# --- decide(unattended=True): a scheduled run has nobody to ask (ADR-0016) ----


def test_unattended_still_allows_reads_in_workspace() -> None:
    # The one thing a scheduled run keeps: this is what the Chaska brief does.
    v = decide(
        "read", ["/work/proj/a.py"], allowed_dirs=DIRS, accept_all_edits=False, unattended=True
    )
    assert v is Verdict.ALLOW


def test_unattended_denies_read_outside_workspace() -> None:
    v = decide("read", ["/etc/hosts"], allowed_dirs=DIRS, accept_all_edits=False, unattended=True)
    assert v is Verdict.DENY


def test_unattended_denies_read_without_a_resolvable_path() -> None:
    assert decide("read", [], allowed_dirs=DIRS, accept_all_edits=False, unattended=True) is (
        Verdict.DENY
    )


def test_unattended_denies_bash() -> None:
    assert decide("bash", [], allowed_dirs=DIRS, accept_all_edits=True, unattended=True) is (
        Verdict.DENY
    )


def test_unattended_denies_edit_even_in_workspace() -> None:
    v = decide(
        "edit", ["/work/proj/a.py"], allowed_dirs=DIRS, accept_all_edits=False, unattended=True
    )
    assert v is Verdict.DENY


def test_unattended_denies_edit_even_with_accept_all_edits() -> None:
    # "Accept all edits" is a choice a human made for a session they were
    # watching; it must not carry into a turn nobody started.
    v = decide(
        "edit", ["/work/proj/a.py"], allowed_dirs=DIRS, accept_all_edits=True, unattended=True
    )
    assert v is Verdict.DENY


def test_attended_is_the_default_and_never_denies() -> None:
    # Every attended outcome is unchanged: DENY exists only for unattended turns.
    cases = [
        ("read", ["/work/proj/a.py"], False),
        ("read", ["/etc/hosts"], False),
        ("edit", ["/work/proj/a.py"], True),
        ("edit", [], True),
        ("bash", [], True),
        ("webfetch", [], False),
    ]
    for category, paths, accept_all in cases:
        assert (
            decide(category, paths, allowed_dirs=DIRS, accept_all_edits=accept_all)
            is not Verdict.DENY
        )


# --- request_target_paths: pull paths from the permission request -------------


def test_edit_paths_from_metadata_files() -> None:
    # apply_patch lists every touched file in metadata.files[].filePath.
    meta = {"files": [{"filePath": "/work/proj/a.py"}, {"filePath": "/work/proj/b.py"}]}
    assert request_target_paths("edit", meta, {}, "/work/proj") == [
        "/work/proj/a.py",
        "/work/proj/b.py",
    ]


def test_edit_paths_resolve_relative_metadata_filepath() -> None:
    paths = request_target_paths("edit", {"filepath": "sub/a.py"}, {}, "/work/proj")
    assert paths == ["/work/proj/sub/a.py"]


def test_edit_paths_fall_back_to_tool_input_filepath() -> None:
    paths = request_target_paths("edit", {}, {"filePath": "/work/proj/a.py"}, "/work/proj")
    assert paths == ["/work/proj/a.py"]


def test_read_paths_from_tool_input() -> None:
    assert request_target_paths("read", {}, {"filePath": "/work/proj/a.py"}, "/work/proj") == [
        "/work/proj/a.py"
    ]


def test_glob_path_defaults_to_workspace() -> None:
    assert request_target_paths("glob", {}, {"pattern": "*.py"}, "/work/proj") == ["/work/proj"]


def test_bash_has_no_target_paths() -> None:
    assert request_target_paths("bash", {}, {"command": "ls"}, "/work/proj") == []


# --- PendingApprovals ---------------------------------------------------------


async def test_register_and_resolve_allow() -> None:
    pending = PendingApprovals()
    token, future = pending.register("ses_1")
    assert pending.resolve(token, Choice.ALLOW) is True
    assert await future is Choice.ALLOW


async def test_resolve_all_sets_accept_all_edits() -> None:
    pending = PendingApprovals()
    token, future = pending.register("ses_1")
    assert pending.is_accept_all_edits("ses_1") is False
    pending.resolve(token, Choice.ALL)
    assert await future is Choice.ALL
    assert pending.is_accept_all_edits("ses_1") is True
    # Other sessions are unaffected.
    assert pending.is_accept_all_edits("ses_2") is False


async def test_resolve_unknown_token_returns_false() -> None:
    pending = PendingApprovals()
    assert pending.resolve("nope", Choice.ALLOW) is False


async def test_resolve_twice_returns_false_second_time() -> None:
    pending = PendingApprovals()
    token, _future = pending.register("ses_1")
    assert pending.resolve(token, Choice.DENY) is True
    assert pending.resolve(token, Choice.ALLOW) is False


async def test_discard_makes_token_unresolvable() -> None:
    pending = PendingApprovals()
    token, _future = pending.register("ses_1")
    pending.discard(token)
    assert pending.resolve(token, Choice.ALLOW) is False


# --- PendingPicks: /delete topic picker -----------------------------------


def test_deletions_register_starts_with_nothing_selected() -> None:
    pending = PendingPicks()
    token = pending.register(100, [(5, "First"), (7, "Second")])
    assert pending.chat_id(token) == 100
    assert pending.entries(token) == [(5, "First", False), (7, "Second", False)]
    assert pending.selected_ids(token) == []


def test_deletions_toggle_flips_and_reports_selection_in_order() -> None:
    pending = PendingPicks()
    token = pending.register(100, [(5, "First"), (7, "Second")])
    assert pending.toggle(token, 7) is True
    assert pending.toggle(token, 5) is True
    assert pending.toggle(token, 7) is False  # toggling again unselects
    # Reported in display order, not selection order.
    assert pending.selected_ids(token) == [5]
    assert pending.entries(token) == [(5, "First", True), (7, "Second", False)]


def test_deletions_toggle_unknown_thread_or_token_returns_none() -> None:
    pending = PendingPicks()
    token = pending.register(100, [(5, "First")])
    assert pending.toggle(token, 999) is None
    assert pending.toggle("nope", 5) is None


def test_deletions_discard_expires_the_token() -> None:
    pending = PendingPicks()
    token = pending.register(100, [(5, "First")])
    pending.discard(token)
    assert pending.entries(token) is None
    assert pending.selected_ids(token) is None
    assert pending.chat_id(token) is None


# --- the boundary fails closed (ADR-0019 Part 0) -------------------------------


def test_unresolvable_target_asks_rather_than_allows() -> None:
    verdict = decide(
        "read",
        ["/work/proj/a.py"],
        allowed_dirs=["/work/proj"],
        accept_all_edits=True,
        resolve=lambda p: None if p.endswith("a.py") else p,
    )
    assert verdict is Verdict.ASK


def test_unresolvable_target_is_denied_unattended() -> None:
    verdict = decide(
        "read",
        ["/work/proj/a.py"],
        allowed_dirs=["/work/proj"],
        accept_all_edits=False,
        unattended=True,
        resolve=lambda p: None if p.endswith("a.py") else p,
    )
    assert verdict is Verdict.DENY


def test_unresolvable_allowed_dir_contains_nothing() -> None:
    assert is_within("/work/proj/a.py", ["/work/proj"], resolve=lambda p: p) is True
    assert (
        is_within(
            "/work/proj/a.py", ["/work/proj"], resolve=lambda p: None if p == "/work/proj" else p
        )
        is False
    )


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_symlink_behind_an_unreadable_component_is_not_inside(tmp_path) -> None:
    """Non-strict realpath kept the literal name of a component it could not
    lstat, so this looked inside the workspace."""
    ws = tmp_path / "ws"
    (ws / "locked").mkdir(parents=True)
    (ws / "locked" / "escape").symlink_to("/etc")
    (ws / "locked").chmod(0)
    try:
        assert is_within(str(ws / "locked" / "escape" / "passwd"), [str(ws)]) is False
    finally:
        (ws / "locked").chmod(0o755)
