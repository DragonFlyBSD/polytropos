"""Refresh the env's git repos from the host's mirror cache.

Two-phase operation:
  1. Refresh the bare mirrors under ``config.repos_dir`` (``RepoCache``):
     DeltaPorts and polytropos from the host's working trees, freebsd-ports
     from the network.
  2. From the host, run ``git fetch`` + ``git pull --ff-only`` against the
     env's DeltaPorts and polytropos checkouts under
     ``env_dir/writable/work/<repo>``.

The bind-mount of ``repos_dir`` into the chroot (added in runtime.py)
lets ``git pull`` work from inside the env shell too — but the
operator-facing ``dportsv3 dev-env update`` command does the work from
the host, so it doesn't depend on the chroot being mounted.

freebsd-ports moves only when asked (poly-xsab). A bump of the upstream
tree can rebuild much of what the env builds, so a plain ``update`` fetches
it, says how far behind the env is, and leaves the checkout on its commit.
``--freebsd-ref`` moves it to a commit of the env's branch, forwards or
back; naming freebsd-ports in ``--only`` moves it to the branch tip. The
checkout's HEAD is the pin, and nothing else records it.

``only`` narrows both phases to some of the repos (poly-jwkf). A deploy
names polytropos and DeltaPorts, which also keeps it off the network.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .builder import default_delta_root, default_tool_root
from .config import DevEnvConfig
from .errors import CommandError, UsageError
from .layout import FREEBSD_RELATIVE, PORTS_MAIN_RELATIVE, TOOL_RELATIVE
from .log import error, info, step_timer, to_user, warn
from .rebase import busy_findings, refuse_if_busy
from .repos import RepoCache
from .state import EnvironmentState
from .store import EnvironmentStore


# The env's checkouts update knows. Each tuple is (label,
# writable-relative checkout path). The lock root (/work/DPorts) is not
# one: it is an export of a DPorts branch, not a checkout, and nothing
# refreshes it yet (poly-n4pn).
ENV_REPOS: list[tuple[str, str]] = [
    # The real checkout: fetching through the symlink would land in whatever
    # tree a job currently holds.
    ("DeltaPorts", PORTS_MAIN_RELATIVE),
    ("polytropos", TOOL_RELATIVE),
    ("freebsd-ports", FREEBSD_RELATIVE),
]

#: What a plain ``update`` fast-forwards. freebsd-ports is fetched, not moved.
DEFAULT_REPOS = ("DeltaPorts", "polytropos")


def _run(cmd: list[str]) -> str:
    result = subprocess.run(cmd, text=True, capture_output=True)
    if result.returncode != 0:
        raise CommandError(
            f"command failed: {' '.join(cmd)}\nstderr: {result.stderr.strip()}"
        )
    return result.stdout.strip()


def _git(repo: Path, *args: str) -> str:
    return _run(["git", "-C", str(repo)] + list(args))


def _is_dirty(repo: Path) -> bool:
    """True when the working tree has any uncommitted changes."""
    out = _run(["git", "-C", str(repo), "status", "--porcelain"])
    return bool(out.strip())


def _current_branch(repo: Path) -> str:
    try:
        out = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
        return out.strip() or "HEAD"
    except CommandError:
        return "HEAD"


def checkout_info(repo: Path, *, dirty: bool = True) -> dict[str, Any] | None:
    """Where one env checkout is: branch, commit, dirtiness, distance behind.

    Best-effort, for status and list: no repository is None, a value git
    cannot give is empty or None. ``behind`` counts the commits of
    origin/<branch> the checkout does not have, as of ``fetched_at``
    (FETCH_HEAD's mtime; None when nothing has fetched since the clone),
    since only a fetch moves origin/<branch>. ``dirty=False`` leaves out
    the one value that walks the whole tree, which on freebsd-ports takes
    seconds.
    """
    if not (repo / ".git").exists():
        return None

    def git(*args: str) -> str:
        result = subprocess.run(["git", "-C", str(repo), *args], text=True, capture_output=True)
        return result.stdout.strip() if result.returncode == 0 else ""

    behind = git("rev-list", "--count", "HEAD..@{upstream}")
    fetched_at = None
    fetch_head = git("rev-parse", "--git-path", "FETCH_HEAD")
    if fetch_head:
        try:
            fetched = datetime.fromtimestamp((repo / fetch_head).stat().st_mtime, UTC)
            fetched_at = fetched.strftime("%Y-%m-%dT%H:%M:%SZ")
        except OSError:
            pass
    where: dict[str, Any] = {
        "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
        "commit": git("rev-parse", "--short=12", "HEAD"),
    }
    if dirty:
        where["dirty"] = bool(git("status", "--porcelain"))
    where["behind"] = int(behind) if behind.isdigit() else None
    where["fetched_at"] = fetched_at
    return where


def update_env(
    config: DevEnvConfig,
    store: EnvironmentStore,
    name: str,
    *,
    force: bool = False,
    only: Iterable[str] | None = None,
    freebsd_ref: str | None = None,
    dry_run: bool = False,
) -> int:
    """Refresh mirrors, fast-forward the env's checkouts, fetch or move freebsd-ports.

    ``only`` names the repos (ENV_REPOS labels) to update; None is
    DEFAULT_REPOS, with freebsd-ports fetched and left where it is. Naming
    freebsd-ports moves it to the branch tip. ``freebsd_ref`` moves it to
    that commit, and without ``only`` updates nothing else. ``dry_run``
    shows what the freebsd-ports move would bring and changes nothing in
    the env; it returns 1 when the move itself would be refused.
    """
    labels = [label for label, _ in ENV_REPOS]
    if only is None:
        selected = set() if freebsd_ref is not None else set(DEFAULT_REPOS)
    else:
        selected = set(only)
        unknown = sorted(selected - set(labels))
        if unknown or not selected:
            raise UsageError(
                f"unknown repo {', '.join(unknown) or '(none)'}; choose from "
                f"{', '.join(labels)}")
    if freebsd_ref is None and "freebsd-ports" in selected:
        freebsd_ref = "tip"
    selected.discard("freebsd-ports")
    if dry_run:
        if freebsd_ref is None:
            raise UsageError("--dry-run previews a freebsd-ports move: "
                             "pass --freebsd-ref or --only freebsd-ports")
        selected = set()

    state: EnvironmentState = store.load(name)
    writable = store.writable_dir(name)
    freebsd = writable / FREEBSD_RELATIVE
    fetch_freebsd = only is None and freebsd_ref is None and (freebsd / ".git").exists()

    # Everything that refuses a freebsd-ports move is checked before
    # anything changes, so a refused move leaves the other checkouts alone.
    branch = ""
    blockers: list[str] = []
    if freebsd_ref is not None:
        branch = _freebsd_branch(state, freebsd)
        # Someone's work, either way; each pairs with what --force does to it.
        work: list[tuple[str, str]] = []
        if _is_dirty(freebsd):
            work.append((f"freebsd-ports has uncommitted changes at {freebsd} (branch {branch})",
                         "reset --keep keeps the changes the move does not touch"))
        own = int(_git(freebsd, "rev-list", "--count", f"refs/remotes/origin/{branch}..HEAD"))
        if own:
            work.append((f"freebsd-ports has {own} commit(s) of its own at {freebsd}, not on "
                         f"{branch}, that the move would drop", "the reflog keeps them"))
        for problem, kept in work:
            if force:
                info(f"  {problem}; --force given, {kept}")
            elif dry_run:
                blockers.append(f"{problem}; rerun with --force to override")
            else:
                raise UsageError(f"{problem}; rerun with --force to override")
        blockers += busy_findings(state, store.env_dir(name), unmounting=False)
        if not dry_run:
            refuse_if_busy(name, blockers)

    delta_root = tool_root = None
    if "DeltaPorts" in selected:
        delta_root = (
            Path(state.source.delta_root) if state.source.delta_root else default_delta_root()
        )
        if not delta_root.is_dir():
            raise UsageError(f"delta_root not found: {delta_root}")
    # An env records both host checkouts it was built from, and both are
    # mirrored from a local working tree, so both have to be re-read here or
    # the fast-forward below pulls from a stale mirror.
    if "polytropos" in selected:
        tool_root = (
            Path(state.source.tool_root) if state.source.tool_root else default_tool_root()
        )
        if not tool_root.is_dir():
            raise UsageError(f"tool_root not found: {tool_root}")

    # 1. Refresh mirrors: DeltaPorts and polytropos from the host's working
    # trees, freebsd-ports from the network.
    repos = RepoCache(config)
    mirrors = sorted(selected) + (["freebsd-ports"] if freebsd_ref is not None or fetch_freebsd else [])
    info(f"[1/2] Refreshing repo mirrors: {', '.join(mirrors) or '(none)'}")
    target = ""
    with step_timer("refresh mirrors"):
        if delta_root is not None:
            repos.refresh_local_mirror("deltaports", delta_root)
        if tool_root is not None:
            repos.refresh_local_mirror("polytropos", tool_root)
        if freebsd_ref is not None:
            mirror = repos.refresh_remote_mirror("freebsd-ports", config.freebsd_ports_url)
            target = repos.resolve_on_branch("freebsd-ports", mirror, branch, freebsd_ref)
        elif fetch_freebsd:
            # Only for the report: DeltaPorts and polytropos are what a plain
            # update is run for, and an unreachable remote must not stop them.
            try:
                repos.refresh_remote_mirror("freebsd-ports", config.freebsd_ports_url)
            except CommandError as exc:
                warn(f"freebsd-ports: mirror fetch failed; the count below is as of the last one: {exc}")

    if dry_run:
        _report_preview(mirror, freebsd, writable / PORTS_MAIN_RELATIVE, branch, target, blockers)
        return 1 if blockers else 0

    # 2. Fast-forward each repo checkout in the env.
    info("[2/2] Updating env repos")
    for label, rel in ENV_REPOS:
        if label not in selected:
            continue
        repo_path = writable / rel
        if not (repo_path / ".git").exists():
            info(f"  {label}: skipped (no .git at {repo_path})")
            continue
        repo_branch = _current_branch(repo_path)
        if _is_dirty(repo_path):
            if not force:
                raise UsageError(
                    f"{label} has uncommitted changes at {repo_path} "
                    f"(branch {repo_branch}); rerun with --force to override"
                )
            info(f"  {label}: dirty (branch {repo_branch}); --force given, proceeding")
        before = _git(repo_path, "rev-parse", "HEAD")
        _git(repo_path, "fetch", "--prune", "origin")
        try:
            _git(repo_path, "pull", "--ff-only", "origin", repo_branch)
        except CommandError as exc:
            raise UsageError(
                f"{label} branch {repo_branch} cannot fast-forward — "
                f"divergent history or wrong branch. Resolve manually: {exc}"
            )
        after = _git(repo_path, "rev-parse", "HEAD")
        if before == after:
            info(f"  {label}: already at {before[:12]} (branch {repo_branch})")
        else:
            info(f"  {label}: {before[:12]} -> {after[:12]} (branch {repo_branch})")

    if freebsd_ref is not None:
        def still_free() -> None:
            late = busy_findings(state, store.env_dir(name), unmounting=False)
            if late:
                for finding in late:
                    error(finding)
                raise UsageError(f"{name} became busy; freebsd-ports was not moved")

        _move_freebsd(freebsd, branch, target, still_free)
    elif fetch_freebsd:
        _fetch_freebsd(freebsd)
    info(f"environment {name} updated")
    return 0


def _freebsd_branch(state: EnvironmentState, checkout: Path) -> str:
    """The env's freebsd-ports branch, refused unless the checkout is on it.

    compose wants the target's branch checked out (it reads symbolic-ref
    HEAD), so a move keeps the branch and moves what it points at. A
    checkout that is detached or on another branch already fails compose;
    putting it back is for a person who knows why it is there.
    """
    if not (checkout / ".git").exists():
        raise UsageError(f"freebsd-ports: no checkout at {checkout}")
    current = _current_branch(checkout)
    expected = state.repos.freebsd_branch or current
    if current != expected:
        raise UsageError(
            f"freebsd-ports at {checkout} is on {current}, not the env's branch "
            f"{expected}; compose needs {expected} checked out. Put it back by hand first."
        )
    return current


def _distance(repo: Path, before: str, after: str, *, git_dir: bool = False) -> str:
    where = ["--git-dir", str(repo)] if git_dir else ["-C", str(repo)]
    counts = _run(["git", *where, "rev-list", "--left-right", "--count", f"{before}...{after}"])
    dropped, added = (int(n) for n in counts.split())
    if not dropped:
        return f"{added} commit(s) forward"
    if not added:
        return f"{dropped} commit(s) back"
    return f"{dropped} commit(s) dropped, {added} added"


def _move_freebsd(checkout: Path, branch: str, target: str, still_free: Callable[[], None]) -> None:
    before = _git(checkout, "rev-parse", "HEAD")
    if before == target:
        info(f"  freebsd-ports: already at {target[:12]} (branch {branch})")
        return
    _git(checkout, "fetch", "--prune", "origin")
    # Jobs take no lock on the env, and the fetches can take a minute: ask
    # again once the commit is here, so what is left of the window is the
    # reset.
    still_free()
    # --keep, not a checkout of the commit: the branch stays checked out
    # and moves, so compose's branch check still passes. It refuses, and
    # changes nothing, when a local change is in a file the move changes.
    try:
        _git(checkout, "reset", "--keep", target)
    except CommandError as exc:
        raise UsageError(f"freebsd-ports was not moved: reset --keep refused, most likely "
                         f"over a local change to a file the move changes. {exc}")
    info(f"  freebsd-ports: {before[:12]} -> {target[:12]} (branch {branch}), "
         f"{_distance(checkout, before, target)}")
    info("  the composed tree stays on the old commit until the next full compose")


def _fetch_freebsd(checkout: Path) -> None:
    try:
        _git(checkout, "fetch", "--prune", "origin")
    except CommandError as exc:
        warn(f"freebsd-ports: fetch failed; the count below is as of the last one: {exc}")
    where = checkout_info(checkout, dirty=False) or {}
    behind = where.get("behind")
    info(f"  freebsd-ports: left at {where.get('commit') or '?'} (branch {where.get('branch') or '?'}), "
         f"{'?' if behind is None else behind} commit(s) behind; --freebsd-ref to move it")


def freebsd_origins(paths: Iterable[str]) -> list[str]:
    """The port origins a list of changed freebsd-ports paths touches.

    A port is <category>/<port>/<file>, and categories are lower case;
    Mk/, Tools/, Keywords/ and the rest of the framework are not.
    """
    origins = set()
    for path in paths:
        parts = path.split("/")
        if len(parts) >= 3 and parts[0][:1].islower():
            origins.add(f"{parts[0]}/{parts[1]}")
    return sorted(origins)


def _report_preview(
    mirror: Path,
    checkout: Path,
    ports_main: Path,
    branch: str,
    target: str,
    blockers: list[str],
) -> None:
    """What moving freebsd-ports to ``target`` would bring; changes nothing.

    It cannot count the rebuild, which dsynth decides from versions and
    dependencies, but it shows whether a bump is a handful of ports or the
    framework, and which of the ports DeltaPorts overlays.
    """
    before = _git(checkout, "rev-parse", "HEAD")
    # Where the branch's part of the checkout ends: HEAD itself, unless it
    # carries commits of its own, which the mirror does not have.
    base = _git(checkout, "merge-base", "HEAD", f"refs/remotes/origin/{branch}")
    to_user(f"freebsd-ports (branch {branch}), dry run: nothing is changed")
    if before == target:
        to_user(f"  already at {target[:12]}")
    else:
        # In the mirror: the env's checkout has not fetched the commits yet.
        changed = _run(["git", "--git-dir", str(mirror), "diff", "--name-only", base, target]).splitlines()
        origins = freebsd_origins(changed)
        framework = [path for path in changed if path.startswith("Mk/")]
        overlaid = [origin for origin in origins if (ports_main / "ports" / origin).is_dir()]
        to_user(f"  move     {before[:12]} -> {target[:12]}, "
                f"{_distance(mirror, base, target, git_dir=True)}")
        to_user(f"  ports    {len(origins)} touched")
        to_user(f"  Mk/      {f'{len(framework)} file(s) changed; reaches every port' if framework else 'unchanged'}")
        to_user(f"  overlaid {len(overlaid)} of the touched ports have a DeltaPorts overlay")
        for origin in overlaid:
            to_user(f"    {origin}")
    if not blockers:
        to_user("  blocked  no")
        return
    to_user("  blocked  yes; the move would refuse:")
    for finding in blockers:
        to_user(f"    - {finding}")
