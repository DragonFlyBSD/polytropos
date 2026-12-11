"""`dev-env update` moves only the repos it is asked to (poly-jwkf, poly-xsab).

A deploy has to fast-forward an env's own tool checkout -- the agent's
compose runs from it -- and its ports checkout, which job worktrees are cut
from. freebsd-ports is upstream: a bump of it can rebuild much of the tree,
so a plain `update` fetches it to say how far behind the env is and leaves
the checkout where it is. Moving it is tested against real git in
test_dev_env_freebsd_ref.py.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from dports_dev_env import update
from dports_dev_env.errors import CommandError, UsageError


@pytest.fixture
def env(tmp_path, monkeypatch):
    """An env with all three checkouts, and every git and mirror call recorded."""
    writable = tmp_path / "writable"
    for _, rel in update.ENV_REPOS:
        (writable / rel / ".git").mkdir(parents=True)
    delta_root, tool_root = tmp_path / "DeltaPorts", tmp_path / "polytropos"
    delta_root.mkdir()
    tool_root.mkdir()
    state = SimpleNamespace(source=SimpleNamespace(
        delta_root=str(delta_root), tool_root=str(tool_root)))
    store = SimpleNamespace(load=lambda name: state,
                            writable_dir=lambda name: writable)
    calls = {"mirrors": [], "pulled": [], "fetched": [], "reset": [], "unreachable": False}

    class Cache:
        def __init__(self, config):
            pass

        def refresh_local_mirror(self, name, root):
            calls["mirrors"].append(name)

        def refresh_remote_mirror(self, name, url):
            calls["mirrors"].append(name)
            if calls["unreachable"]:
                raise CommandError(f"command failed: git fetch {url}")
            return tmp_path / "repos" / f"{name}.git"

    monkeypatch.setattr(update, "RepoCache", Cache)

    def run(cmd):
        repo = cmd[2].removeprefix(str(writable) + "/")
        for verb, record in (("pull", "pulled"), ("fetch", "fetched"), ("reset", "reset")):
            if verb in cmd:
                calls[record].append(repo)
        return "deadbeef" if "rev-parse" in cmd else ""

    monkeypatch.setattr(update, "_run", run)
    config = SimpleNamespace(freebsd_ports_url="https://example/fbsd.git")

    def run_update(**kw):
        update.update_env(config, store, "e", **kw)
        return calls

    run_update.calls = calls
    return run_update


def test_only_the_named_repos_are_refreshed_and_pulled(env):
    calls = env(only=["polytropos", "DeltaPorts"])
    assert sorted(calls["mirrors"]) == ["deltaports", "polytropos"]
    assert calls["pulled"] == ["work/ports-main", "work/polytropos"]
    # Off the network, and freebsd-ports not even fetched: what a deploy runs.
    assert calls["fetched"] == ["work/ports-main", "work/polytropos"]


def test_a_plain_update_fetches_freebsd_ports_and_moves_only_the_other_two(env, capsys):
    calls = env()
    assert calls["mirrors"] == ["deltaports", "polytropos", "freebsd-ports"]
    assert calls["pulled"] == ["work/ports-main", "work/polytropos"]
    assert "work/freebsd-ports" in calls["fetched"]
    assert calls["reset"] == []
    assert "freebsd-ports: left at" in capsys.readouterr().err


def test_an_unreachable_freebsd_remote_only_warns(env, capsys):
    """The fetch is for the report; DeltaPorts and polytropos are what a
    plain update is run for."""
    env.calls["unreachable"] = True
    calls = env()
    assert calls["pulled"] == ["work/ports-main", "work/polytropos"]
    assert "freebsd-ports: mirror fetch failed" in capsys.readouterr().err


def test_the_dports_mirror_is_not_fetched_for_nothing(env):
    """refresh_all fetched DPorts too and nothing used it (poly-n4pn)."""
    assert "dports" not in env()["mirrors"]


def test_an_unknown_repo_is_refused(env):
    with pytest.raises(UsageError, match="unknown repo DPorts"):
        env(only=["DPorts"])


def test_dry_run_needs_a_freebsd_move(env):
    with pytest.raises(UsageError, match="previews a freebsd-ports move"):
        env(dry_run=True)


def test_the_cli_offers_exactly_the_repos_update_knows():
    from dports_dev_env import cli

    parser = cli.build_parser()
    update_cmd = next(a for a in parser._subparsers._group_actions
                      if a.dest).choices["update"]
    only = next(a for a in update_cmd._actions if a.dest == "only")
    assert sorted(only.choices) == sorted(l for l, _ in update.ENV_REPOS)
    args = parser.parse_args(["update", "--only", "polytropos",
                              "--only", "DeltaPorts", "e"])
    assert args.only == ["polytropos", "DeltaPorts"]
    assert args.freebsd_ref is None and not args.dry_run
    args = parser.parse_args(["update", "--freebsd-ref", "abc123", "--dry-run", "e"])
    assert (args.freebsd_ref, args.dry_run) == ("abc123", True)
    with pytest.raises(SystemExit):
        parser.parse_args(["update", "--only", "nope", "e"])
