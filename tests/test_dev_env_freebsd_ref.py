"""An env's freebsd-ports moves only when asked, to a commit of its branch (poly-xsab).

Against real git: an upstream with a 2026Q4 branch and a main branch, a
mirror cloned from it the way RepoCache makes one, and an env checkout
cloned from the mirror the way create does, held at the second commit.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from dports_dev_env import update
from dports_dev_env.errors import UsageError
from dports_dev_env.repos import RepoCache


def git(repo: Path, *args: str) -> str:
    # gpgsign is set globally on some dev boxes and breaks commits over a
    # non-tty; force it off per-invocation rather than touching a gitconfig.
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args],
        text=True, capture_output=True, check=True,
    )
    return result.stdout.strip()


def commit(repo: Path, files: dict[str, str], message: str) -> str:
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


def make_upstream(path: Path) -> tuple[dict[int, str], str]:
    """Commits 1-4 on 2026Q4, and one on main that 2026Q4 does not have."""
    path.mkdir()
    git(path, "init", "-q", "-b", "2026Q4")
    git(path, "config", "user.email", "test@example.invalid")
    git(path, "config", "user.name", "Test")
    c = {1: commit(path, {"Mk/bsd.port.mk": "1\n", "devel/foo/Makefile": "1\n",
                          "www/bar/Makefile": "1\n", "net/baz/Makefile": "1\n"}, "c1")}
    c[2] = commit(path, {"www/bar/Makefile": "2\n"}, "c2")
    c[3] = commit(path, {"Mk/bsd.port.mk": "3\n", "devel/foo/distinfo": "3\n"}, "c3")
    c[4] = commit(path, {"net/baz/Makefile": "4\n", "devel/Makefile": "4\n"}, "c4")
    git(path, "checkout", "-q", "-b", "main", c[1])
    other = commit(path, {"devel/other/Makefile": "m\n"}, "m1")
    git(path, "checkout", "-q", "2026Q4")
    return c, other


@pytest.fixture
def fbsd(tmp_path, monkeypatch):
    upstream = tmp_path / "upstream"
    c, other = make_upstream(upstream)
    config = SimpleNamespace(repos_dir=tmp_path / "repos", locks_dir=tmp_path / "locks",
                             freebsd_ports_url=str(upstream))
    mirror = RepoCache(config).refresh_remote_mirror("freebsd-ports", config.freebsd_ports_url)
    writable = tmp_path / "writable"
    checkout = writable / "work" / "freebsd-ports"
    subprocess.run(["git", "clone", "-q", "--single-branch", "--branch", "2026Q4",
                    str(mirror), str(checkout)], check=True)
    git(checkout, "reset", "-q", "--hard", c[2])
    (writable / "work" / "ports-main" / "ports" / "devel" / "foo").mkdir(parents=True)

    state = SimpleNamespace(
        repos=SimpleNamespace(freebsd_branch="2026Q4"),
        source=SimpleNamespace(delta_root=str(tmp_path), tool_root=str(tmp_path)),
    )
    store = SimpleNamespace(load=lambda name: state, writable_dir=lambda name: writable,
                            env_dir=lambda name: tmp_path / "env")
    world = SimpleNamespace(upstream=upstream, mirror=mirror, checkout=checkout, c=c,
                            other=other, busy=[], local_mirrors=[])
    monkeypatch.setattr(update, "busy_findings",
                        lambda state, env_dir, unmounting=True: list(world.busy))
    # DeltaPorts and polytropos have no checkout here, so the pull loop skips
    # them; their mirrors come from host trees these tests do not build.
    monkeypatch.setattr(RepoCache, "refresh_local_mirror",
                        lambda self, name, root: world.local_mirrors.append(name))
    world.update = lambda **kw: update.update_env(config, store, "e", **kw)
    world.move = lambda ref, **kw: world.update(freebsd_ref=ref, **kw)
    world.head = lambda: git(checkout, "rev-parse", "HEAD")
    world.branch = lambda: git(checkout, "symbolic-ref", "--short", "HEAD")
    return world


def test_a_move_forward_keeps_the_branch_checked_out_for_compose(fbsd, capsys):
    from dportsv3.compose_models import ComposeStageResult
    from dportsv3.compose_stages import _check_freebsd_git_state

    assert fbsd.move(fbsd.c[4]) == 0
    assert fbsd.head() == fbsd.c[4]
    assert fbsd.branch() == "2026Q4"
    stage = ComposeStageResult(name="seed")
    assert _check_freebsd_git_state(stage=stage, freebsd_root=fbsd.checkout,
                                    target_branch="2026Q4") == (True, True)
    assert stage.errors == []
    err = capsys.readouterr().err
    assert "2 commit(s) forward" in err
    assert "until the next full compose" in err
    assert fbsd.local_mirrors == []  # --freebsd-ref alone updates nothing else


def test_a_move_back_is_allowed(fbsd, capsys):
    fbsd.move(fbsd.c[1])
    assert fbsd.head() == fbsd.c[1]
    assert fbsd.branch() == "2026Q4"
    assert "1 commit(s) back" in capsys.readouterr().err


def test_tip_and_only_freebsd_ports_take_the_newest_commit_of_the_branch(fbsd):
    newest = commit(fbsd.upstream, {"www/bar/Makefile": "5\n"}, "c5")
    fbsd.move("tip")
    assert fbsd.head() == newest
    fbsd.move(fbsd.c[2])
    fbsd.update(only=["freebsd-ports"])
    assert fbsd.head() == newest


def test_a_commit_of_another_branch_is_refused(fbsd):
    with pytest.raises(UsageError, match="is not on branch 2026Q4"):
        fbsd.move(fbsd.other)
    assert fbsd.head() == fbsd.c[2]


@pytest.mark.parametrize("ref, complaint", [("0" * 40, "no commit"), ("--orphan", "not a commit")])
def test_a_ref_that_is_not_a_commit_is_refused(fbsd, ref, complaint):
    with pytest.raises(UsageError, match=complaint):
        fbsd.move(ref)
    assert fbsd.head() == fbsd.c[2]


def test_a_dirty_checkout_is_refused(fbsd):
    (fbsd.checkout / "www" / "bar" / "Makefile").write_text("local\n")
    with pytest.raises(UsageError, match="uncommitted changes"):
        fbsd.move(fbsd.c[4])
    assert fbsd.head() == fbsd.c[2]


def test_a_busy_env_is_refused_before_anything_changes(fbsd):
    fbsd.busy = ["2 dsynth worker mount(s) under /work/dsynth/build"]
    with pytest.raises(UsageError, match="is busy; nothing was changed"):
        fbsd.update(only=["DeltaPorts"], freebsd_ref=fbsd.c[4])
    assert fbsd.head() == fbsd.c[2]
    assert fbsd.local_mirrors == []


def test_a_job_that_starts_during_the_fetch_stops_the_move(fbsd, monkeypatch, capsys):
    """Jobs take no lock on the env; the check is asked again before the reset,
    after the checkout's own fetch, so the window left is the reset alone."""
    newest = commit(fbsd.upstream, {"www/bar/Makefile": "5\n"}, "c5")
    answers = iter([[], ["/work/DeltaPorts points at job-patch-abc123, not ports-main"]])
    monkeypatch.setattr(update, "busy_findings", lambda *args, **kwargs: next(answers))
    with pytest.raises(UsageError, match="became busy; freebsd-ports was not moved"):
        fbsd.move(newest)
    assert fbsd.head() == fbsd.c[2]
    assert git(fbsd.checkout, "rev-parse", "origin/2026Q4") == newest  # fetched first
    assert "job-patch-abc123" in capsys.readouterr().err


def commit_locally(checkout: Path) -> str:
    git(checkout, "config", "user.email", "test@example.invalid")
    git(checkout, "config", "user.name", "Test")
    return commit(checkout, {"www/bar/files/patch-local": "mine\n"}, "local")


def test_commits_of_its_own_are_refused(fbsd):
    mine = commit_locally(fbsd.checkout)
    with pytest.raises(UsageError, match="1 commit\\(s\\) of its own .* would drop"):
        fbsd.move(fbsd.c[4])
    assert fbsd.head() == mine


def test_dry_run_counts_from_where_commits_of_its_own_branch_off(fbsd, capsys):
    commit_locally(fbsd.checkout)
    assert fbsd.move(fbsd.c[4], dry_run=True) == 1
    err = capsys.readouterr().err
    assert "2 commit(s) forward" in err  # c2 -> c4; the local commit is not in the mirror
    assert "of its own" in err and "the move would refuse" in err


def test_force_moves_over_commits_of_its_own(fbsd, capsys):
    mine = commit_locally(fbsd.checkout)
    assert fbsd.move(fbsd.c[4], force=True) == 0
    assert fbsd.head() == fbsd.c[4]
    assert "the reflog keeps them" in capsys.readouterr().err
    assert mine in git(fbsd.checkout, "reflog", "--format=%H")


def test_force_keeps_a_local_change_the_move_does_not_touch(fbsd):
    (fbsd.checkout / "www" / "bar" / "Makefile").write_text("local\n")  # c3, c4 leave it
    assert fbsd.move(fbsd.c[4], force=True) == 0
    assert fbsd.head() == fbsd.c[4]
    assert (fbsd.checkout / "www" / "bar" / "Makefile").read_text() == "local\n"


def test_force_still_refuses_a_local_change_the_move_would_overwrite(fbsd):
    (fbsd.checkout / "net" / "baz" / "Makefile").write_text("local\n")  # c4 changes it
    with pytest.raises(UsageError, match="freebsd-ports was not moved: reset --keep refused"):
        fbsd.move(fbsd.c[4], force=True)
    assert fbsd.head() == fbsd.c[2]
    assert (fbsd.checkout / "net" / "baz" / "Makefile").read_text() == "local\n"


def test_a_checkout_off_the_envs_branch_is_left_to_a_person(fbsd):
    git(fbsd.checkout, "checkout", "-q", "--detach")
    with pytest.raises(UsageError, match="compose needs 2026Q4 checked out"):
        fbsd.move(fbsd.c[4])


def test_dry_run_says_what_the_move_brings_and_changes_nothing(fbsd, capsys):
    tracking = git(fbsd.checkout, "rev-parse", "origin/2026Q4")
    newest = commit(fbsd.upstream, {"www/bar/Makefile": "5\n"}, "c5")

    assert fbsd.move(newest, dry_run=True) == 0

    assert fbsd.head() == fbsd.c[2]
    assert git(fbsd.checkout, "rev-parse", "origin/2026Q4") == tracking
    err = capsys.readouterr().err
    assert "nothing is changed" in err
    assert "3 commit(s) forward" in err
    assert "ports    3 touched" in err  # devel/foo, net/baz, www/bar; not devel/Makefile
    assert "Mk/      1 file(s) changed; reaches every port" in err
    assert "overlaid 1 of the touched ports" in err
    assert "    devel/foo" in err
    assert "blocked  no" in err


def test_dry_run_on_a_blocked_move_says_why_and_exits_1(fbsd, capsys):
    fbsd.busy = ["/work/DeltaPorts points at job-patch-abc123, not ports-main"]
    (fbsd.checkout / "www" / "bar" / "Makefile").write_text("local\n")
    assert fbsd.move(fbsd.c[4], dry_run=True) == 1
    err = capsys.readouterr().err
    assert "the move would refuse" in err
    assert "uncommitted changes" in err and "job-patch-abc123" in err


def test_a_plain_update_fetches_freebsd_ports_without_moving_it(fbsd, capsys):
    newest = commit(fbsd.upstream, {"www/bar/Makefile": "5\n"}, "c5")

    assert fbsd.update() == 0

    assert fbsd.head() == fbsd.c[2]
    assert git(fbsd.checkout, "rev-parse", "origin/2026Q4") == newest
    assert fbsd.local_mirrors == ["deltaports", "polytropos"]
    assert f"left at {fbsd.c[2][:12]} (branch 2026Q4), 3 commit(s) behind" in capsys.readouterr().err
    where = update.checkout_info(fbsd.checkout)
    assert (where["behind"], where["branch"]) == (3, "2026Q4")
    assert where["fetched_at"] is not None


def test_behind_is_as_of_the_last_fetch(fbsd):
    """A fresh clone has no FETCH_HEAD: behind counts from the clone."""
    commit(fbsd.upstream, {"www/bar/Makefile": "5\n"}, "c5")
    where = update.checkout_info(fbsd.checkout)
    assert where["behind"] == 2
    assert where["fetched_at"] is None
    assert where["commit"] == fbsd.c[2][:12] and where["dirty"] is False
    # list leaves out the one value that walks the whole tree.
    assert "dirty" not in update.checkout_info(fbsd.checkout, dirty=False)


def test_freebsd_origins_are_category_port_pairs_not_the_framework():
    paths = ["Mk/Uses/cmake.mk", "devel/foo/Makefile", "devel/foo/files/patch-a",
             "devel/Makefile", ".github/workflows/x.yml", "Tools/scripts/a.sh",
             "Keywords/sample.ucl", "net/baz/pkg-plist"]
    assert update.freebsd_origins(paths) == ["devel/foo", "net/baz"]


def make_builder(set_setting, tmp_path, url: str, ref: str | None):
    from dports_dev_env.builder import CreateOptions, EnvironmentBuilder
    from dports_dev_env.config import load_config
    from dports_dev_env.store import EnvironmentStore

    set_setting("dev_env.cache_root", str(tmp_path / "cache"))
    set_setting("dev_env.freebsd_ports_url", url)
    config = load_config()
    options = CreateOptions(
        name="env1", target="@2026Q4", origin=None, delta_root=tmp_path,
        tool_root=tmp_path, backend="chroot", freebsd_branch=None,
        dports_branch="staged", allow_dirty=False, no_initial_compose=True,
        oracle_profile="off", freebsd_ref=ref,
    )
    return EnvironmentBuilder(config, EnvironmentStore(config), options)


def test_create_starts_freebsd_ports_on_the_commit_asked_for(set_setting, tmp_path):
    upstream = tmp_path / "upstream"
    c, _ = make_upstream(upstream)
    builder = make_builder(set_setting, tmp_path, str(upstream), c[2])

    builder.resolve_freebsd_ref()
    assert builder.freebsd_commit == c[2]
    mirror = builder.config.repos_dir / "freebsd-ports.git"
    builder.clone_freebsd(RepoCache(builder.config), mirror, builder.freebsd_branch)

    checkout = builder.root_dir / "work" / "freebsd-ports"
    assert git(checkout, "rev-parse", "HEAD") == c[2]
    assert git(checkout, "symbolic-ref", "--short", "HEAD") == "2026Q4"


def test_create_without_a_ref_takes_the_tip(set_setting, tmp_path):
    upstream = tmp_path / "upstream"
    c, _ = make_upstream(upstream)
    builder = make_builder(set_setting, tmp_path, str(upstream), None)

    builder.resolve_freebsd_ref()
    assert builder.freebsd_commit == ""
    mirror = RepoCache(builder.config).refresh_remote_mirror("freebsd-ports", str(upstream))
    builder.clone_freebsd(RepoCache(builder.config), mirror, builder.freebsd_branch)
    assert git(builder.root_dir / "work" / "freebsd-ports", "rev-parse", "HEAD") == c[4]


def test_create_refuses_a_bad_ref_before_the_env_exists(set_setting, tmp_path, monkeypatch):
    upstream = tmp_path / "upstream"
    _, other = make_upstream(upstream)
    builder = make_builder(set_setting, tmp_path, str(upstream), other)
    monkeypatch.setattr(builder, "validate", lambda: None)
    # The world download is on the network; get there and this has failed.
    monkeypatch.setattr(builder, "build", lambda state: pytest.fail("create went on to build"))

    with pytest.raises(UsageError, match="is not on branch 2026Q4"):
        builder.create()
    assert not builder.env_dir.exists()


def test_the_cli_takes_a_ref_for_create():
    from dports_dev_env import cli

    args = cli.build_parser().parse_args(["create", "--target", "@2026Q4", "--freebsd-ref", "abc123"])
    assert args.freebsd_ref == "abc123"
