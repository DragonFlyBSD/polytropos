from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from .builder import CreateOptions, EnvironmentBuilder, default_delta_root, default_tool_root
from .config import load_config, require_root, validate_cache_root
from .errors import CommandError, DevEnvError, UsageError
from .fs import safe_remove_tree
from .layout import (
    FREEBSD_DIR,
    FREEBSD_RELATIVE,
    LOCK_DIR,
    PORTS_DIR,
    PORTS_MAIN_DIR,
    PORTS_MAIN_RELATIVE,
    PORTS_RELATIVE,
    TOOL_BIN,
    TOOL_RELATIVE,
)
from .log import error, info, run_log_context, to_user, warn
from .mounts import mounts_under, ordered_mounts_under, unmount_under
from .session import EnvironmentSession
from .store import EnvironmentStore
from .sync import DirtySyncer


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dportsv3 dev-env")
    subparsers = parser.add_subparsers(dest="action", metavar="ACTION")

    create = subparsers.add_parser("create", help="Create one throwaway DragonFly chroot dev environment")
    create.add_argument("--name", help="Environment name (default: derived from target/origin)")
    create.add_argument("--target", required=True, help="Compose target, e.g. @2026Q2")
    create.add_argument("--origin", help="Optional selected origin, e.g. editors/vim")
    create.add_argument(
        "--delta-root",
        help="Host DeltaPorts ports checkout to mirror into the env "
             "(default: $DPORTS_DEV_DELTA_ROOT)",
    )
    create.add_argument(
        "--tool-root",
        help="Host polytropos checkout to mirror into the env "
             "(default: $DPORTS_DEV_TOOL_ROOT, which bin/dportsv3 sets)",
    )
    create.add_argument("--backend", default="chroot", help="Backend name (default: chroot)")
    create.add_argument("--freebsd-branch", help="Override FreeBSD branch (default: derived from target)")
    create.add_argument("--freebsd-ref", metavar="COMMIT",
                        help="Start freebsd-ports at this commit of its branch "
                             "(default: the branch tip)")
    create.add_argument("--dports-branch", help="Override DPorts branch (default: from config)")
    create.add_argument("--asset", help="World archive name, e.g. "
                        "DragonFly-x86_64-20261023-DEV-v6.5.0-2121-gf25f77d1f4.world.tar.gz "
                        "(default: the one dev_env.world chooses: the newest for the "
                        "host's version)")
    create.add_argument("--shell", action="store_true", help="Enter the shell after creation succeeds")
    create.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Proceed even if a host checkout has uncommitted edits (only committed state propagates)",
    )
    create.add_argument(
        "--no-initial-compose",
        action="store_true",
        help="Skip the initial compose at create time; run 'regen' inside the shell",
    )
    create.add_argument(
        "--oracle-profile",
        choices=["off", "local", "ci"],
        default="off",
        help="Oracle profile passed to compose (default: off)",
    )

    shell = subparsers.add_parser("shell", help="Enter one existing environment via chroot")
    shell.add_argument(
        "--refresh",
        action="store_true",
        help="Rewrite rcfile and dsynth.ini; attempt to refresh resolv.conf when writable",
    )
    shell.add_argument("name", help="Environment name")

    destroy = subparsers.add_parser("destroy", help="Unmount and remove one environment")
    destroy.add_argument(
        "--yes",
        action="store_true",
        help="Confirm environment removal without an interactive prompt",
    )
    destroy.add_argument("name", help="Environment name")

    sync_dirty = subparsers.add_parser(
        "sync-dirty",
        help="Sync host unstaged and untracked DeltaPorts changes into one environment",
    )
    sync_dirty.add_argument("name", help="Environment name")

    subparsers.add_parser("list", help="List known environments")
    cleanup = subparsers.add_parser("cleanup-mounts", help="Unmount stale dports-dev mounts under the cache root")
    cleanup.add_argument(
        "--yes",
        action="store_true",
        help="Confirm tear-down of every mount under the cache root (required)",
    )

    exec_ = subparsers.add_parser("exec", help="Run a command inside an environment non-interactively")
    exec_.add_argument("--cwd", default=PORTS_DIR, help="Working directory inside the chroot")
    exec_.add_argument("--quiet", action="store_true", help="Suppress INFO mount-prep output")
    exec_.add_argument("name", help="Environment name")
    exec_.add_argument("argv", nargs=argparse.REMAINDER, help="-- CMD [ARGS...] to run inside the env")

    status = subparsers.add_parser("status", help="Print one environment's state as a single JSON line")
    status.add_argument("name", help="Environment name")

    update_ = subparsers.add_parser(
        "update",
        help="Fast-forward the env's DeltaPorts and polytropos checkouts; "
             "freebsd-ports moves only when asked")
    update_.add_argument("--force", action="store_true",
                         help="Update even when the env's checkouts have uncommitted "
                              "changes, or move freebsd-ports over commits of its own")
    update_.add_argument("--only", action="append", metavar="REPO",
                         choices=["DeltaPorts", "polytropos", "freebsd-ports"],
                         help="Update only this repo (repeatable); default: DeltaPorts "
                              "and polytropos, with freebsd-ports fetched but not moved. "
                              "Naming freebsd-ports moves it to the branch tip")
    update_.add_argument("--freebsd-ref", metavar="COMMIT",
                         help="Move freebsd-ports to this commit of the env's branch, "
                              "forwards or back, or to 'tip'. Without --only, nothing "
                              "else is updated")
    update_.add_argument("--dry-run", action="store_true",
                         help="With --freebsd-ref or --only freebsd-ports: show what "
                              "the move would bring and change nothing")
    update_.add_argument("name", help="Environment name")

    rebase_ = subparsers.add_parser(
        "rebase",
        help="Move one environment onto another DragonFly world, keeping its "
             "checkouts, packages and ccache",
        description="Swap the read-only base under an environment for one built "
                    "from another DragonFly world. Everything in writable/ stays; "
                    "the generator venv is replaced. Refuses, changing nothing, "
                    "while a job, a dsynth run, a process or a hand-made mount "
                    "holds the env: stop the runner, or point it at another env, "
                    "first.",
    )
    rebase_.add_argument("--asset", help="World archive name, e.g. "
                         "DragonFly-x86_64-20261023-DEV-v6.5.0-2121-gf25f77d1f4.world.tar.gz "
                         "(default: the one dev_env.world chooses: the newest for the "
                         "host's version)")
    rebase_.add_argument("--dry-run", action="store_true",
                         help="Print the current and target worlds and what holds the env; "
                              "download, provision and unmount nothing. Exits 1 when the "
                              "env is busy")
    rebase_.add_argument("name", help="Environment name")

    path_ = subparsers.add_parser("path", help="Print one environment's host-side path")
    which = path_.add_mutually_exclusive_group()
    which.add_argument(
        "--writable",
        action="store_true",
        help="Print env_dir/writable (the agent's edit overlay) instead of env_dir",
    )
    which.add_argument(
        "--packages",
        action="store_true",
        help="Print the directory of the packages dsynth builds, which can be outside "
             "env_dir (dev_env.packages_dir)",
    )
    path_.add_argument("name", help="Environment name")

    rp = subparsers.add_parser(
        "reset-port",
        help="Step 25g operator escape hatch: reset ports/<origin>/ "
             "to git HEAD in the env's DeltaPorts checkout. "
             "Discards tracked modifications + untracked additions. "
             "Used to clean up after a verify drift refusal or "
             "between agent runs without restarting the env.",
    )
    rp.add_argument("name", help="Environment name")
    rp.add_argument("origin", help="category/portname to reset")
    rp.add_argument(
        "--json", action="store_true",
        help="Emit a single-line JSON result on stdout instead of "
             "a human-readable summary.",
    )

    ab = subparsers.add_parser(
        "apply-and-build",
        help="Verify substrate primitive: optionally apply a diff to the "
             "env's DeltaPorts overlay, then reapply + dsynth build one "
             "origin. Suppresses the dsynth hooks, so the build is NOT "
             "tracked and a failure raises no bundle — run dtest/dbuild "
             "inside the env for an operator build that feeds the loop",
    )
    ab.add_argument("name", help="Environment name")
    ab.add_argument("origin", help="category/portname to build")
    ab.add_argument(
        "--also", action="append", default=None, metavar="ORIGIN",
        help="Additional category/portname to build in the same dsynth "
             "run; repeatable. Used to build a master port's slaves "
             "alongside it, so a fix that breaks a sibling fails the "
             "gate instead of passing it",
    )
    ab.add_argument(
        "--diff", default=None,
        help="Path on host to a unified diff to apply against "
             "the env's DeltaPorts overlay before building",
    )
    ab.add_argument(
        "--json", action="store_true",
        help="Emit a single-line JSON result on stdout "
             "(ok, apply_exit, reapply_exit, dsynth_exit, log_path, "
             "applied_diff_sha256). Without --json, prints a one-line "
             "human-readable summary.",
    )

    # ----- hooks: install/uninstall/status the dsynth hooks inside an env -----
    hi = subparsers.add_parser(
        "hooks-install",
        help="Install dsynth hooks into the env's writable etc/dsynth",
    )
    hi.add_argument("name", help="Environment name")
    hi.add_argument(
        "--source",
        help="Override source dir (default: scripts/dsynth-hooks/ in the repo)",
    )
    hi.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing dportsv3-hooks.conf",
    )

    hu = subparsers.add_parser(
        "hooks-uninstall",
        help="Remove dsynth hooks installed by dports-dev-env",
    )
    hu.add_argument("name", help="Environment name")
    hu.add_argument(
        "--purge",
        action="store_true",
        help="Also remove dportsv3-hooks.conf",
    )

    hs = subparsers.add_parser(
        "hooks-status",
        help="Report whether hooks are installed in the env, and if any are stale",
    )
    hs.add_argument("name", help="Environment name")
    hs.add_argument(
        "--source",
        help="Override source dir for staleness comparison",
    )

    # ----- packages: frozen generations of what dsynth built in an env -----
    ps = subparsers.add_parser(
        "packages-snapshot",
        help="Keep a frozen, hard-linked copy of the env's dsynth packages",
    )
    ps.add_argument("name", help="Environment name")
    ps.add_argument("generation", nargs="?", help="Name for the copy (default: the date and time)")

    pr = subparsers.add_parser(
        "packages-restore",
        help="Make the env's packages a copy of one generation, keeping the current ones",
    )
    pr.add_argument("name", help="Environment name")
    pr.add_argument("generation", help="Generation to bring back")
    pr.add_argument("keep", nargs="?",
                    help="Name to keep the current packages under (default: the date and time)")

    pp = subparsers.add_parser(
        "packages-publish",
        help="Point the env's gens/served link, for a web server, at one generation",
    )
    pp.add_argument("name", help="Environment name")
    pp.add_argument("generation", help="Generation to serve")

    for command in (ps, pr, pp):
        command.add_argument("--dry-run", action="store_true",
                             help="Make every check, say what would be done, and change nothing")

    pl = subparsers.add_parser(
        "packages-list",
        help="List the env's package generations, which one is served, and whether each has a "
             "usable catalogue",
    )
    pl.add_argument("name", help="Environment name")

    # NOTE: `health` used to live here. The probe's code is in the generator
    # (dportsv3.agent.health, which needs dportsv3.agent.worker), so hosting
    # its CLI here meant this package importing the generator back — a cycle,
    # bridged by a sys.path hack. It is now `dportsv3 env-health NAME`.

    return parser


def cmd_list(_args: argparse.Namespace) -> int:
    require_root()
    config = load_config()
    validate_cache_root(config.cache_root)
    store = EnvironmentStore(config)
    from .update import checkout_info
    for env_dir, env_info in store.list_infos():
        mount_status = "mounted" if mounts_under(env_dir / "root") else "unmounted"
        # Which FreeBSD tree each env is on, and how far behind its branch as
        # of its last fetch: envs move only when asked (poly-xsab).
        freebsd = checkout_info(store.writable_dir(env_info.name) / FREEBSD_RELATIVE, dirty=False) or {}
        behind = freebsd.get("behind")
        print(f"{env_info.name}\t{env_info.backend}\t{env_info.target}\t{env_info.origin}\t{mount_status}\t{env_info.status}"
              f"\tfreebsd={freebsd.get('commit') or '-'}\tbehind={'-' if behind is None else behind}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    import json
    require_root()
    config = load_config()
    validate_cache_root(config.cache_root)
    store = EnvironmentStore(config)
    state = store.load(args.name)
    env_dir = store.env_dir(args.name)
    root_mounted = bool(mounts_under(state.root_dir))
    writable = store.writable_dir(args.name)
    from .update import checkout_info

    # Per-repo git status for repos that live in the env's writable overlay.
    # Best-effort: missing or broken repos are reported as null.
    print(json.dumps({
        "name": state.name,
        "target": state.target,
        "origin": state.origin,
        "status": state.status,
        "backend": state.backend,
        "oracle_profile": state.oracle_profile,
        "root_mounted": root_mounted,
        "env_dir": str(env_dir),
        "deltaports": checkout_info(writable / PORTS_MAIN_RELATIVE),
        "polytropos": checkout_info(writable / TOOL_RELATIVE),
        "freebsd_ports": checkout_info(writable / FREEBSD_RELATIVE),
    }))
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    require_root()
    config = load_config()
    validate_cache_root(config.cache_root)
    store = EnvironmentStore(config)
    from .update import update_env
    return update_env(config, store, args.name, force=args.force,
                      only=getattr(args, "only", None),
                      freebsd_ref=args.freebsd_ref, dry_run=args.dry_run)


def cmd_rebase(args: argparse.Namespace) -> int:
    require_root()
    config = load_config()
    validate_cache_root(config.cache_root)
    store = EnvironmentStore(config)
    from .rebase import rebase_env
    if args.dry_run:
        return rebase_env(config, store, args.name, asset=args.asset, dry_run=True)

    # Provisioning is as noisy as in create, so the same per-run log.
    ts = time.strftime("%Y%m%d-%H%M%SZ", time.gmtime())
    log_path = config.cache_root / ".logs" / "dev-env" / f"rebase-{args.name}-{ts}.log"
    to_user(f"==> rebasing dev-env {args.name} (log: {log_path})")
    try:
        with run_log_context(log_path):
            return rebase_env(config, store, args.name, asset=args.asset)
    except DevEnvError:
        to_user(f"    log: {log_path}")
        raise


def cmd_path(args: argparse.Namespace) -> int:
    require_root()
    config = load_config()
    validate_cache_root(config.cache_root)
    store = EnvironmentStore(config)
    if not store.env_dir(args.name).is_dir():
        raise UsageError(f"environment not found: {args.name}")
    if args.packages:
        from .dsynth import host_packages_dir
        target = host_packages_dir(store.load(args.name))
    else:
        target = store.writable_dir(args.name) if args.writable else store.env_dir(args.name)
    print(str(target))
    return 0


def apply_and_build(
    env_name: str,
    origin: str,
    *,
    diff_path: str | None = None,
    also: Sequence[str] | None = None,
) -> dict:
    """Substrate primitive for fix verification (Step 11b Slice 1).

    In-process function — the public callable that the verify-fix
    orchestrator and any future in-process consumer use directly,
    without subprocess-out-and-back-in. The CLI thin-wrapper
    ``cmd_apply_and_build`` just unwraps argparse.Namespace and
    prints; the real work lives here.

    When ``diff_path`` is given, applies the unified diff with
    ``git apply --3way`` against the env's DeltaPorts overlay before
    building. Then runs ``reapply ORIGIN`` to re-materialize the
    DPorts tree and ``dbuild ORIGIN`` (dsynth). Captures combined
    dsynth output to a log file under writable.

    ``also`` names further origins to build in the same ``dtest``
    invocation. A fix authored on a master port reaches every slave
    that inherits from it, so building the master alone proves the
    master still builds and nothing more; pass the sibling set and a
    regression in any of them fails the gate. ``dtest`` already takes
    ``ORIGIN...``, so this costs one dsynth run rather than N. The
    pre-replay dirty check and the post-build cleanup cover the same
    set.

    Returns a dict with: ok, env, origin, built_origins,
    applied_diff_sha256, apply_exit, reapply_exit, dsynth_exit,
    log_path, stderr_tail, replay_mode, packages_dropped.
    """
    import hashlib
    import json

    from .chroot import ChrootRunner, chroot_env
    from .dsynth import DROP_PACKAGES_SH, DSYNTH_REPO_DIR, dropped_packages
    from .helpers import build_env_dict

    # De-duplicated, order preserved: the requested origin first so it
    # stays the one named in messages and log paths.
    build_origins: list[str] = []
    for candidate in (origin, *(also or ())):
        if candidate and candidate not in build_origins:
            build_origins.append(candidate)

    require_root()
    config = load_config()
    validate_cache_root(config.cache_root)
    store = EnvironmentStore(config)
    session = EnvironmentSession(config, store)
    state = session.prepare(env_name)

    env_dir = store.env_dir(env_name)
    writable_root = env_dir / "writable"
    runner = ChrootRunner(state.root_dir)
    env = chroot_env() | build_env_dict(state)

    result: dict = {
        "ok": False,
        "env": env_name,
        "origin": origin,
        "built_origins": list(build_origins),
        "applied_diff_sha256": None,
        "apply_exit": None,
        "reapply_exit": None,
        "dsynth_exit": None,
        "log_path": None,
        "stderr_tail": None,
        "replay_mode": None,
        "packages_dropped": [],
    }

    result["replay_mode"] = "diff" if diff_path is not None else "none"

    # Diff-mode pre-replay dirty check. `git apply --3way` onto a
    # dirty ports/<origin>/ would silently merge stale env state with
    # the candidate fix, making the verify verdict meaningless.
    # Normally the fresh verify branch guarantees cleanliness, but
    # this is the explicit invariant + a clear failure mode if it
    # isn't. Placed BEFORE the cleanup try/finally so a refusal never
    # resets the operator's own uncommitted state.
    if diff_path is not None:
        dirty = [
            path
            for build_origin in build_origins
            for path in _port_dirty_paths(state.root_dir, build_origin)
        ]
        if dirty:
            scope = ", ".join(f"ports/{o}/" for o in build_origins)
            tail = (f"diff replay refused: {scope} has "
                    f"uncommitted changes:\n  "
                    + "\n  ".join(dirty)
                    + "\nrun `dportsv3 dev-env reset-port ENV ORIGIN` "
                    "or `git stash` first")
            result["apply_exit"] = 1
            result["stderr_tail"] = tail[-2000:]
            result["dirty_paths"] = dirty
            sys.stderr.write(tail + "\n")
            return result

    # Post-build cleanup: the substrate edits to ports/<origin>/ MUST
    # be reset before we return, so the next verify run starts from a
    # clean baseline. Runs in a finally block so it fires on every
    # exit path — diff-apply failure, reapply failure, build success,
    # build failure.
    #
    # Three stages, matching ``worker.reset_port``'s shape:
    #   1. ``make clean`` against the per-origin compose root — wipes
    #      the WRKDIR under ``$WRKDIRPREFIX/<origin>/`` along with
    #      ``.orig`` files / extracted-source edits dtest left behind.
    #      Runs first against the still-patched substrate (its in-tree
    #      Makefile is what the existing WRKDIR was authored against).
    #   2. Drop the packages dtest built from the diff, if it ran.
    #   3. Re-compose the shared tree from the baseline checkout.
    #
    # The substrate is not reset: since B1 the job owns its worktree
    # and it is destroyed with the job.
    #
    # The stages stay in this function rather than calling
    # ``worker.reset_port`` because apply-and-build is a separate
    # package from the generator: importing across the boundary
    # would couple dev-env to the agent loop unnecessarily. The
    # cleanup logic is small enough to duplicate; the shape is
    # parallel to worker.reset_port so the two stay easy to keep
    # in sync.
    #
    # Set just before dtest runs; the package drop keys on it.
    dtest_started = False

    def _post_build_cleanup() -> None:

        # 1. Best-effort WRKDIR wipe. Failure surfaces as a warning in
        # stderr_tail but does not flip the result; runs first so the
        # in-tree Makefile reflects the patched state make clean was
        # authored against.
        wrkdir_cleanup = runner.run_shell(
            'for o in "$@"; do'
            '  cd "$DPORTS_COMPOSE_ROOT/$o" &&'
            '  make PORTSDIR="$DPORTS_COMPOSE_ROOT"'
            '       WRKDIRPREFIX=/work/obj BATCH=yes clean;'
            'done',
            *build_origins,
            env=env, capture_output=True,
        )
        if wrkdir_cleanup.returncode != 0:
            warn = (
                f"\n[Q1 post-build WRKDIR clean failed: "
                f"rc={wrkdir_cleanup.returncode}; /work/obj/{origin}/ "
                f"may carry stale extracted source into the next "
                f"verify run]\n"
                + (wrkdir_cleanup.stderr or "")[-512:]
            )
            existing = result.get("stderr_tail") or ""
            result["stderr_tail"] = (existing + warn)[-2000:]

        # The scoped git reset that used to sit here is gone. It undid the
        # applied diff so the next verify run started clean — needed while
        # every verify shared one checkout. Since B1 a verify run gets its own
        # worktree, destroyed with the job, so there is nothing to undo.
        #
        # It also worked around a leak worth remembering: `git apply --3way`
        # implies --index, so applied files are STAGED, and a plain
        # `git checkout HEAD --` + `git clean` cannot remove a staged new
        # file — it reached the base branch via the verify-branch drop. A
        # worktree that is thrown away cannot leak onto any branch, which is
        # what test_verify_state_cannot_reach_the_base_branch pins.

        # 2. Drop the packages dtest built from the diff (poly-jao2):
        # dsynth would take them for the baseline's and skip the port.
        # Before the compose, which replaces the tree their names are
        # read from. Best-effort, like the stages either side.
        #
        # Only when a diff was applied and dtest started. A refused apply
        # or reapply built nothing, and a run without --diff built the
        # baseline itself; either way the repository holds only baseline
        # packages, and dropping them — the whole sibling set, for a
        # master — would cost a rebuild for nothing.
        if diff_path is not None and dtest_started:
            drop = runner.run_shell(
                DROP_PACKAGES_SH, DSYNTH_REPO_DIR, *build_origins,
                env=env, capture_output=True,
            )
            result["packages_dropped"] = dropped_packages(drop.stdout)
            if drop.returncode != 0:
                warn = (
                    f"\n[post-build package drop failed: "
                    f"rc={drop.returncode}; {DSYNTH_REPO_DIR} may still "
                    f"hold packages built from the diff]\n"
                    + (drop.stderr or "")[-512:]
                )
                existing = result.get("stderr_tail") or ""
                result["stderr_tail"] = (existing + warn)[-2000:]

        # 3. Re-compose from the baseline checkout. Not via `reapply`:
        # that helper composes --delta-root PORTS_DIR, the symlink
        # pointing at this job's worktree, so it would re-derive the
        # run's own state into the shared tree (poly-mdf7).
        #
        # Per-origin: `reapply a && b` stops at the first failure, so
        # one origin that cannot compose used to skip the rest.
        # Best-effort — failing here means the origin does not compose
        # at baseline, which was already true when the run started.
        for build_origin in build_origins:
            compose_cleanup = runner.run_shell(
                f"{TOOL_BIN} compose"
                f' --target "$DPORTS_TARGET"'
                f' --origin "$1"'
                f" --delta-root {PORTS_MAIN_DIR}"
                f" --freebsd-root {FREEBSD_DIR}"
                f' --lock-root "${{DPORTS_LOCK_ROOT:-{LOCK_DIR}}}"'
                f' --output "$DPORTS_COMPOSE_ROOT"'
                f' --oracle-profile "${{DPORTS_ORACLE_PROFILE:-off}}"',
                build_origin,
                env=env, capture_output=True,
            )
            if compose_cleanup.returncode != 0:
                warn = (
                    f"\n[post-build baseline compose failed for "
                    f"{build_origin}: rc={compose_cleanup.returncode}; "
                    f"{build_origin} does not compose at baseline, so "
                    f"its compose tree still carries verify state]\n"
                    + (compose_cleanup.stderr or "")[-512:]
                )
                existing = result.get("stderr_tail") or ""
                result["stderr_tail"] = (existing + warn)[-2000:]

    try:
        # 1. Apply diff (optional). Run through the chroot
        #    so the substrate sees its own filesystem — host and chroot
        #    share the physical writable layer, but going through
        #    `chroot exec` keeps the operator memory rule honest
        #    (no host-side tree IO).
        if diff_path is not None:
            diff_host = Path(diff_path).expanduser().resolve()
            if not diff_host.is_file():
                raise UsageError(f"--diff: file not found: {diff_host}")
            diff_bytes = diff_host.read_bytes()
            result["applied_diff_sha256"] = hashlib.sha256(diff_bytes).hexdigest()

            staged_host = writable_root / "work" / ".apply-and-build.diff"
            staged_host.parent.mkdir(parents=True, exist_ok=True)
            staged_host.write_bytes(diff_bytes)
            diff_chroot_path = "/work/.apply-and-build.diff"
            try:
                apply_proc = runner.run_shell(
                    f'cd {PORTS_DIR} && git apply --3way "$1"',
                    diff_chroot_path,
                    env=env, capture_output=True,
                )
                result["apply_exit"] = apply_proc.returncode
                if apply_proc.returncode != 0:
                    tail = (apply_proc.stderr or "") + (apply_proc.stdout or "")
                    result["stderr_tail"] = tail[-2000:]
                    sys.stderr.write(tail)
                    return result
            finally:
                try:
                    staged_host.unlink()
                except FileNotFoundError:
                    pass

        # 2. reapply ORIGIN — re-materialize DPorts from the (possibly-
        #    edited) DeltaPorts source.
        reapply_proc = runner.run_shell(
            f'cd {PORTS_DIR} && reapply "$@"',
            *build_origins,
            env=env, capture_output=True,
        )
        result["reapply_exit"] = reapply_proc.returncode
        if reapply_proc.returncode != 0:
            tail = (reapply_proc.stderr or "") + (reapply_proc.stdout or "")
            result["stderr_tail"] = tail[-2000:]
            sys.stderr.write(tail)
            return result

        # 3. dtest ORIGIN — runs `dsynth test`, which exercises the
        #    extra Q/A phases and force-rebuilds (removes any existing
        #    package first) so the verify gate proves a clean build
        #    from scratch, not a cached package. Capture combined
        #    output to a log file under writable so the orchestrator
        #    can POST it.
        # dtest takes ORIGIN..., so the sibling set costs one dsynth run
        # and one log. The log is still named for the requested origin.
        log_rel = f"work/artifacts/apply-and-build-{origin.replace('/', '_')}.log"
        log_host = writable_root / log_rel
        log_host.parent.mkdir(parents=True, exist_ok=True)
        log_chroot = f"/{log_rel}"
        # Suppress the dsynth failure hooks for the verify build.
        # The dev-env has the operator hooks installed; without this
        # a failed verify would fire hook_pkg_failure, upload a new
        # bundle, and the runner would enqueue another triage for an
        # origin the loop is already handling. The patch agent guards
        # its own dsynth_build the same way (worker.py); the sentinel
        # is a file (not an env var) because dsynth strips env vars
        # before invoking hooks. The `trap … EXIT` removes it even
        # when dsynth exits non-zero — the verify-failure case. The
        # guard lives here in the verify primitive, NOT in the
        # dtest/dbuild helper, so an operator running dbuild by hand
        # still feeds the loop on a genuine failure.
        dtest_started = True
        build_proc = runner.run_shell(
            "flag=/work/.dports-agent-hooks-disabled; "
            "trap 'rm -f \"$flag\"' EXIT; : > \"$flag\"; "
            'log=$1; shift; '
            f'cd {PORTS_DIR} && dtest "$@" > "$log" 2>&1',
            log_chroot, *build_origins,
            env=env, capture_output=False,
        )
        result["dsynth_exit"] = build_proc.returncode
        result["log_path"] = str(log_host)
        result["ok"] = (build_proc.returncode == 0)
    finally:
        _post_build_cleanup()

    return result


def _port_dirty_paths(root_dir: Path, origin: str) -> list[str]:
    """Return the porcelain dirty-paths for ports/<origin>/ in the env.

    Empty list = clean. Used by apply_and_build's pre-replay check and by the
    dev-env reset-port CLI's "is there anything to reset" sanity message.

    Runs IN-CHROOT. It used to run host-side against the writable layer, which
    worked while the ports tree there was an ordinary checkout. Since B1 it can
    be a linked worktree, whose absolute ``gitdir:`` pointer only resolves
    under the chroot's ``/work/...`` prefix.

    Raises ``CommandError`` when git cannot answer. It previously returned []
    on any failure, which reads as "clean" — and the pre-replay caller refuses
    the replay precisely *because* a dirty tree would make the verify verdict
    meaningless. Answering "clean" when we do not know inverts that check.
    """
    from .chroot import ChrootRunner

    rel = f"ports/{origin}"
    p = ChrootRunner(root_dir).run_shell(
        f'cd {PORTS_DIR} && git status --porcelain -- "$1"',
        rel,
        capture_output=True,
    )
    if p.returncode != 0:
        raise CommandError(
            f"could not determine whether ports/{origin}/ is dirty: "
            f"{(p.stderr or p.stdout or '').strip()[:200]}"
        )
    out: list[str] = []
    for line in (p.stdout or "").splitlines():
        s = line.lstrip()
        if " " in s:
            _, _, rest = s.partition(" ")
            path = rest.strip()
            if "->" in path:
                path = path.split("->", 1)[1].strip()
            out.append(path)
        elif s:
            out.append(s)
    return out


def cmd_reset_port(args: argparse.Namespace) -> int:
    """CLI for ``dportsv3 dev-env reset-port`` (Step 25g).

    Mirrors the post-build cleanup from apply_and_build: runs
    ``git checkout HEAD -- ports/<origin>`` + ``git clean -fd``
    inside the chroot. Operator escape hatch when verify refused
    due to drift, or between runs without restarting the env.
    """
    import json

    from .chroot import ChrootRunner, chroot_env
    from .helpers import build_env_dict

    require_root()
    config = load_config()
    validate_cache_root(config.cache_root)
    store = EnvironmentStore(config)
    session = EnvironmentSession(config, store)
    state = session.prepare(args.name)

    env_dir = store.env_dir(args.name)
    writable_root = env_dir / "writable"
    runner = ChrootRunner(state.root_dir)
    env = chroot_env() | build_env_dict(state)

    # Report what would be reset BEFORE doing it so the operator
    # can see the scope.
    try:
        dirty_before = _port_dirty_paths(state.root_dir, args.origin)
    except CommandError as exc:
        # Informational only here — reset-port resets regardless.
        info(f"could not list dirty paths first: {exc}")
        dirty_before = []

    rel = f"ports/{args.origin}"
    p = runner.run_shell(
        f'cd {PORTS_DIR} && '
        'git checkout HEAD -- "$1" && '
        'git clean -fd -- "$1"',
        rel,
        env=env, capture_output=True,
    )
    result = {
        "ok": p.returncode == 0,
        "env": args.name,
        "origin": args.origin,
        "rc": p.returncode,
        "paths_reset": dirty_before,
    }
    if p.returncode != 0:
        result["stderr_tail"] = (p.stderr or "")[-2000:]
        sys.stderr.write(p.stderr or "")
    if args.json:
        print(json.dumps(result))
    else:
        if not dirty_before:
            print(f"ok=True env={args.name} origin={args.origin} "
                  "(nothing to reset)")
        else:
            print(f"ok={result['ok']} env={args.name} "
                  f"origin={args.origin} reset={len(dirty_before)} paths")
    return 0 if result["ok"] else 1


def cmd_apply_and_build(args: argparse.Namespace) -> int:
    """CLI wrapper for :func:`apply_and_build`. Higher-level
    orchestrators (e.g. ``dportsv3.verify_fix.run_verify_fix``)
    call the function directly — no subprocess hop.
    """
    import json

    result = apply_and_build(
        args.name, args.origin,
        diff_path=args.diff,
        # getattr: callers build this Namespace by hand in places.
        also=getattr(args, "also", None),
    )
    if args.json:
        # Include stderr_tail when a stage failed — the verify-fix
        # orchestrator reads it to populate the activity log so the
        # operator sees *why* apply or reapply died without opening
        # the build log.
        print(json.dumps(result))
    else:
        parts = [f"ok={result['ok']}",
                 f"apply={result['apply_exit']}",
                 f"reapply={result['reapply_exit']}",
                 f"dsynth={result['dsynth_exit']}"]
        if len(result.get("built_origins") or []) > 1:
            parts.append(f"built={','.join(result['built_origins'])}")
        if result["log_path"]:
            parts.append(f"log={result['log_path']}")
        print(" ".join(parts))
    return 0 if result["ok"] else 1


def cmd_cleanup_mounts(args: argparse.Namespace) -> int:
    require_root()
    config = load_config()
    validate_cache_root(config.cache_root)
    store = EnvironmentStore(config)

    targets = ordered_mounts_under(config.cache_root)
    if not targets:
        info(f"no dports-dev mounts under {config.cache_root}")
        return 0

    in_flight = [
        f"{env_info.name} ({env_info.status})"
        for _, env_info in store.list_infos()
        if env_info.status in {"creating", "rebasing"}
    ]
    if in_flight:
        error(f"refusing to clean mounts; create or rebase is in progress for: {', '.join(in_flight)}")
        error("wait for it to finish, re-run an interrupted rebase, or destroy the partial environment first")
        return 1

    info(f"the following mounts under {config.cache_root} will be unmounted:")
    for mount in targets:
        print(str(mount.target), file=sys.stderr)

    if not args.yes:
        error("re-run with --yes to confirm tearing down the listed mounts")
        return 1

    unmount_under(config.cache_root)
    survivors = mounts_under(config.cache_root)
    if survivors:
        error("some dports-dev mounts remain:")
        for mount in survivors:
            print(str(mount.target), file=sys.stderr)
        error("if these paths no longer exist, a reboot may be required to clear orphaned mounts")
        return 1
    info(f"all dports-dev mounts under {config.cache_root} have been released")
    return 0


def cmd_destroy(args: argparse.Namespace) -> int:
    require_root()
    config = load_config()
    validate_cache_root(config.cache_root)
    store = EnvironmentStore(config)
    env_dir = store.env_dir(args.name)
    if not env_dir.is_dir():
        raise UsageError(f"environment not found: {args.name}")

    env_name = args.name
    state = None

    try:
        state = store.load(args.name)
        env_name = state.name
    except DevEnvError:
        warn(f"environment {args.name} has no valid env.json; cleaning partial environment")

    from .dsynth import PACKAGES_RELATIVE
    from .packages import PackageDirs
    if state is not None and state.packages_dir is not None:
        to_user(
            f"{env_name} keeps its packages and generations outside the env, and they stay: "
            f"{state.packages_dir}")
    # Only what is inside the env goes with it.
    dirs = PackageDirs(store.writable_dir(args.name) / PACKAGES_RELATIVE)
    generations = dirs.generations()
    served = dirs.served()
    if generations:
        names = ", ".join(f"{name} (served)" if name == served else name for name in generations)
        to_user(f"{env_name} holds package generations, which go with it: {names}")
    if args.yes and served in generations:
        raise UsageError(
            f"generation {served} is being served; remove {dirs.served_link} first, "
            "or run destroy without --yes")

    if not args.yes:
        answer = input(f"Destroy environment {env_name}? [y/N] ")
        if answer.strip().lower() not in {"y", "yes"}:
            info("destroy cancelled")
            return 1

    info(f"destroying environment {env_name}")
    unmount_under(env_dir)
    survivors = mounts_under(env_dir)
    if survivors:
        error(f"refusing to remove {env_dir}; the following mounts are still present:")
        for mount in survivors:
            print(str(mount.target), file=sys.stderr)
        raise UsageError("unmount the listed paths and re-run destroy")
    safe_remove_tree(config, env_dir)
    info(f"destroyed environment {env_name}")
    return 0


def cmd_sync_dirty(args: argparse.Namespace) -> int:
    require_root()
    config = load_config()
    validate_cache_root(config.cache_root)
    store = EnvironmentStore(config)
    DirtySyncer(config, store).sync(args.name)
    return 0


def cmd_shell(args: argparse.Namespace) -> int:
    require_root()
    config = load_config()
    validate_cache_root(config.cache_root)
    store = EnvironmentStore(config)
    EnvironmentSession(config, store).enter(args.name, refresh=args.refresh)
    return 0


def cmd_exec(args: argparse.Namespace) -> int:
    import os
    require_root()
    if args.quiet:
        os.environ["DPORTS_DEV_ENV_QUIET"] = "1"
    config = load_config()
    validate_cache_root(config.cache_root)
    store = EnvironmentStore(config)
    argv = list(args.argv)
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        raise UsageError("dev-env exec requires a command after '--'")
    session = EnvironmentSession(config, store)
    state = session.prepare(args.name)
    return session.exec_command(state, argv, cwd=args.cwd)


def cmd_create(args: argparse.Namespace) -> int:
    require_root()
    config = load_config()
    store = EnvironmentStore(config)
    options = CreateOptions(
        name=args.name,
        target=args.target,
        origin=args.origin,
        delta_root=Path(args.delta_root) if args.delta_root else default_delta_root(),
        tool_root=Path(args.tool_root) if args.tool_root else default_tool_root(),
        backend=args.backend,
        freebsd_branch=args.freebsd_branch,
        freebsd_ref=args.freebsd_ref,
        asset=args.asset,
        dports_branch=args.dports_branch or config.dports_branch,
        allow_dirty=args.allow_dirty,
        no_initial_compose=args.no_initial_compose,
        oracle_profile=args.oracle_profile,
    )
    builder = EnvironmentBuilder(config, store, options)

    # Per-invocation log file. Lives outside env_dir so it survives env
    # destruction; one file per attempt so retries don't clobber.
    ts = time.strftime("%Y%m%d-%H%M%SZ", time.gmtime())
    log_path = config.cache_root / ".logs" / "dev-env" / f"create-{builder.env_name}-{ts}.log"
    to_user(f"==> creating dev-env {builder.env_name} (log: {log_path})")
    started = time.monotonic()

    with run_log_context(log_path):
        result = builder.create()

    elapsed = int(time.monotonic() - started)
    if result.exit_code == 0:
        to_user(f"==> created {result.env_name} in {elapsed}s")
        to_user(f"    log: {log_path}")
    else:
        to_user(f"==> create FAILED for {result.env_name} after {elapsed}s "
                f"(exit {result.exit_code})")
        to_user(f"    log: {log_path}")
        to_user(f"    tail it: tail -n 80 {log_path}")

    if args.shell:
        try:
            state = store.load(result.env_name)
        except DevEnvError:
            state = None
        if state is not None and state.status == "ready":
            EnvironmentSession(config, store).enter(result.env_name)
        else:
            warn("not entering shell because create did not leave a ready environment")
    return result.exit_code


def _hooks_resolve_state(args: argparse.Namespace):
    require_root()
    config = load_config()
    validate_cache_root(config.cache_root)
    store = EnvironmentStore(config)
    if not store.env_dir(args.name).is_dir():
        raise UsageError(f"environment not found: {args.name}")
    return store.load(args.name)


def cmd_hooks_install(args: argparse.Namespace) -> int:
    from .hooks import cmd_hooks_install as _impl

    return _impl(args, _hooks_resolve_state(args))


def cmd_hooks_uninstall(args: argparse.Namespace) -> int:
    from .hooks import cmd_hooks_uninstall as _impl

    return _impl(args, _hooks_resolve_state(args))


def cmd_hooks_status(args: argparse.Namespace) -> int:
    from .hooks import cmd_hooks_status as _impl

    return _impl(args, _hooks_resolve_state(args))


def cmd_packages(args: argparse.Namespace) -> int:
    require_root()
    config = load_config()
    validate_cache_root(config.cache_root)
    store = EnvironmentStore(config)
    from . import packages
    if args.action == "packages-list":
        packages.list_generations(store, args.name)
    elif args.action == "packages-snapshot":
        packages.snapshot(config, store, args.name, args.generation, dry_run=args.dry_run)
    elif args.action == "packages-restore":
        packages.restore(config, store, args.name, args.generation, args.keep, dry_run=args.dry_run)
    else:
        packages.publish(config, store, args.name, args.generation, dry_run=args.dry_run)
    return 0


def dispatch(args: argparse.Namespace) -> int:
    if args.action is None:
        build_parser().print_help()
        return 0
    commands = {
        "create": cmd_create,
        "shell": cmd_shell,
        "exec": cmd_exec,
        "destroy": cmd_destroy,
        "sync-dirty": cmd_sync_dirty,
        "list": cmd_list,
        "cleanup-mounts": cmd_cleanup_mounts,
        "status": cmd_status,
        "update": cmd_update,
        "rebase": cmd_rebase,
        "path": cmd_path,
        "apply-and-build": cmd_apply_and_build,
        "reset-port": cmd_reset_port,
        "hooks-install": cmd_hooks_install,
        "hooks-uninstall": cmd_hooks_uninstall,
        "hooks-status": cmd_hooks_status,
        "packages-snapshot": cmd_packages,
        "packages-restore": cmd_packages,
        "packages-publish": cmd_packages,
        "packages-list": cmd_packages,
    }
    return commands[args.action](args)


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    try:
        args = parser.parse_args(sys.argv[1:] if argv is None else argv)
        raise SystemExit(dispatch(args))
    except DevEnvError as exc:
        error(str(exc))
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        error("interrupted")
        raise SystemExit(130) from None
