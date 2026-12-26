"""Worker tool functions for the agent harness, on top of dev-env primitives.

Every function takes the dev-env name as its first argument. Filesystem
operations work host-side on the env's writable overlay
(``env_dir/writable/...``); commands that must run inside the chroot
shell out to ``dportsv3 dev-env exec``.

The agent sees chroot-absolute paths like ``/work/DeltaPorts/ports/...``;
those translate to ``<env_dir/writable>/work/DeltaPorts/ports/...`` on
the host. Paths outside ``/work/`` are rejected — the agent has no
business writing to ``/etc`` or anywhere else in the chroot.

No git operations. The dev-env's writable overlay is the workspace;
dirty edits stay dirty. ``emit_diff`` runs ``git diff`` for audit but
never commits.

Design note: we drive dev-env via its public CLI (``python -m dportsv3
dev-env ...``) rather than importing ``dports_dev_env`` directly. The
CLI is the contract that's stable across dev-env refactors; the
``EnvironmentStore`` internals are not. Subprocess overhead is bounded
(``env_paths`` is cached per-process; ``env_verify`` runs once per
attempt; chroot-bound ops are unavoidably subprocess anyway).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

# How to invoke `dportsv3`. This specifically needs the *shell wrapper*
# (`bin/dportsv3`), which is the only entry point that routes the `dev-env`
# subcommand — it dispatches to a separate venv. Neither `python -m dportsv3`
# nor the `dportsv3` console script knows about `dev-env` at all.
#
# Resolution order:
#   1. $DPORTS_DEV_ENV_CMD (whitespace-split). Names the dev-env entry point
#      outright — what a packaged install sets if it needs to override PATH.
#   2. $DPORTSV3_CMD + "dev-env". The checkout wrapper exports this pointing
#      at itself, and it routes `dev-env` by exec'ing dports-dev-env. Honoured
#      ahead of PATH so a checkout uses ITS OWN dev-env venv rather than some
#      other copy that happens to be installed.
#   3. `dports-dev-env` on PATH — the console script of the dev-env
#      distribution, which is what a port installs into ${PREFIX}/bin.
# Otherwise, raise at first use.
#
# There used to be a step between them: a sibling lookup four parents up from
# this file. It only resolved while the tool lived inside the DeltaPorts
# checkout, and it silently outranked PATH.
#
# What is deliberately NOT in that list is `dportsv3` on PATH. In an active
# venv shutil.which("dportsv3") finds the *console script*, which has no
# `dev-env` subcommand, so a `dev-env exec` through it fails with an argparse
# error rather than anything self-explanatory. Resolving dports-dev-env
# directly means the runtime never needs the checkout's shell wrapper at all,
# which is what lets the three services run from a packaged install.
def _resolve_dev_env_cmd() -> list[str]:
    explicit = os.environ.get("DPORTS_DEV_ENV_CMD")
    if explicit:
        return explicit.split()
    wrapper = os.environ.get("DPORTSV3_CMD")
    if wrapper:
        return [*wrapper.split(), "dev-env"]
    found = shutil.which("dports-dev-env")
    if found:
        return [found]
    raise RuntimeError(
        "could not locate the dev-env entry point. Put `dports-dev-env` on "
        "PATH, or set $DPORTS_DEV_ENV_CMD to it, or set $DPORTSV3_CMD to a "
        "checkout's bin/dportsv3. Note that the `dportsv3` console script is "
        "not a substitute: it does not implement the `dev-env` subcommand "
        "this needs, and would fail later with an argparse error."
    )


_DEV_ENV_CMD: list[str] | None = None


def _dev_env_cmd() -> list[str]:
    """argv prefix that routes a ``dev-env`` subcommand."""
    global _DEV_ENV_CMD
    if _DEV_ENV_CMD is None:
        _DEV_ENV_CMD = _resolve_dev_env_cmd()
    return _DEV_ENV_CMD


# -----------------------------------------------------------------------------
# Path resolution + dev-env state
# -----------------------------------------------------------------------------


@dataclass(frozen=True)
class EnvPaths:
    """Host-side paths for a dev-env."""
    env_dir: Path
    writable: Path
    #: The packages dsynth builds. Not always in ``writable``: an env created
    #: with dev_env.packages_dir mounts them from elsewhere.
    packages: Path

    @property
    def deltaports(self) -> Path:
        return self.writable / "work" / "DeltaPorts"


def _run_dev_env(*args: str) -> subprocess.CompletedProcess:
    """Run a ``dev-env`` subcommand. ``args`` excludes the word itself."""
    return subprocess.run(
        [*_dev_env_cmd(), *args],
        capture_output=True, text=True, check=False,
    )


# Cap per-stream output the LLM sees. Build errors live at the tail of
# the log; we preserve the LAST bytes when truncating, not the first.
_MAX_STREAM_BYTES = 32_768


def _tail(s: str, max_bytes: int = _MAX_STREAM_BYTES) -> tuple[str, bool]:
    if len(s) <= max_bytes:
        return s, False
    return "…[truncated]…\n" + s[-max_bytes:], True


def _exec_result(rc: int, stdout: str, stderr: str, **extra) -> dict:
    """Build a uniform tool-result dict from a subprocess outcome.

    LLM-facing tools return this shape so the harness/LLM can inspect
    the failure rather than recovering from an opaque exception.
    """
    out, out_trunc = _tail(stdout)
    err, err_trunc = _tail(stderr)
    return {
        "ok": rc == 0,
        "rc": rc,
        "stdout_tail": out,
        "stderr_tail": err,
        "stdout_truncated": out_trunc,
        "stderr_truncated": err_trunc,
        **extra,
    }


@lru_cache(maxsize=32)
def env_paths(env: str) -> EnvPaths:
    """Resolve host-side paths for ``env``. Cached per-process.

    Each ``dportsv3 dev-env path`` invocation costs a few hundred ms;
    caching means repeated tool calls during one patch attempt pay it
    only once. The env_dir for a given name is immutable for the
    lifetime of that env, so caching is safe.
    """
    p1 = _run_dev_env("path", env)
    if p1.returncode != 0:
        raise RuntimeError(f"dev-env path failed: {(p1.stderr or p1.stdout).strip()}")
    p2 = _run_dev_env("path", env, "--writable")
    if p2.returncode != 0:
        raise RuntimeError(f"dev-env path --writable failed: {(p2.stderr or p2.stdout).strip()}")
    p3 = _run_dev_env("path", env, "--packages")
    if p3.returncode != 0:
        raise RuntimeError(f"dev-env path --packages failed: {(p3.stderr or p3.stdout).strip()}")
    return EnvPaths(env_dir=Path(p1.stdout.strip()), writable=Path(p2.stdout.strip()),
                    packages=Path(p3.stdout.strip()))


def note(env: str, text: str) -> dict:
    """Record a conclusion for later (poly-hnk3).

    Nothing is stored here: the text lives in the tool call, and calls
    are never masked, so it stays in view for the whole attempt, and the
    retry hand-over collects it from the tool log. Masking removes the
    output a conclusion was drawn from, and the patch model keeps almost
    none of its reasoning in the conversation (py-onnx: 0 of 138 turns),
    so without a note the reason goes with the output.
    """
    if not (text or "").strip():
        return {"ok": False, "error": "note: text is empty"}
    return {"ok": True}


def env_verify(env: str) -> dict:
    """Return the env's state dict; raise if not usable.

    Wraps ``dportsv3 dev-env status NAME``. Fails only when the env is
    missing or in a non-``ready`` state (``creating``, ``destroying``,
    ``failed``). A ``root_mounted: false`` env is still usable: host-side
    tool ops operate on the writable overlay directly, and
    ``dportsv3 dev-env exec`` auto-mounts on demand for chroot ops.
    """
    p = _run_dev_env("status", env)
    if p.returncode != 0:
        raise RuntimeError(f"dev-env status failed: {(p.stderr or p.stdout).strip()}")
    info = json.loads(p.stdout.strip())
    if info.get("status") != "ready":
        raise RuntimeError(f"env {env} not ready: status={info.get('status')}")
    return info


def _resolve_chroot_path(paths: EnvPaths, chroot_path: str) -> Path:
    """Translate an in-chroot absolute path to its host-side location.

    Only paths under ``/work/`` are allowed; ``..`` traversal escaping
    the writable overlay is rejected via ``Path.relative_to`` after
    realpath resolution.
    """
    if not (chroot_path == "/work" or chroot_path.startswith("/work/")):
        raise ValueError(f"path must be under /work (got {chroot_path!r})")
    root, rel = paths.writable, chroot_path.lstrip("/")  # "work/..."
    norm = Path(os.path.normpath(chroot_path))
    if norm.is_relative_to(DSYNTH_PACKAGES_DIR):
        # Mounted over an empty directory of the overlay when the env keeps
        # its packages elsewhere (poly-pc97).
        root, rel = paths.packages, str(norm.relative_to(DSYNTH_PACKAGES_DIR))
    resolved = (root / rel).resolve()
    try:
        resolved.relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError(f"path escapes writable overlay: {chroot_path!r}") from exc
    return resolved


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# -----------------------------------------------------------------------------
# Path guardrails — observed failure modes the PATCH_SYSTEM prompt warns
# against but weaker models violate anyway. Enforce at the tool boundary
# so the model sees a clear error result and can adjust on the next turn.
# -----------------------------------------------------------------------------


def _as_bool(value, *, name: str) -> bool | dict:
    """Coerce a tool-supplied flag to a real bool.

    ``dispatch`` hands LLM arguments through untouched, and models do
    emit ``"false"`` for a boolean now and then. Python would take that
    string as true — silently turning a single replace into a
    whole-file one — so anything that is not clearly a boolean is
    refused rather than guessed at.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "yes", "1"):
            return True
        if lowered in ("false", "no", "0", ""):
            return False
    return {
        "ok": False,
        "error": f"{name} must be true or false, got {value!r}",
    }


def _reject_makefile_dragonfly_authoring(chroot_path: str) -> dict | None:
    """Refuse any ``put_file`` that creates/edits ``Makefile.DragonFly*``
    under ``ports/`` — the Step 48 dops-only authoring lock.

    ``Makefile.DragonFly`` is the one compat artifact with no role in dops
    authoring: its variable/target/conditional edits are expressed as ``mk``
    directives in ``overlay.dops``. Refusing new ones **unconditionally**
    (not just when an ``overlay.dops`` already exists, as the pre-cutover
    guard did) freezes the un-migrated compat residue so it cannot grow —
    nothing new enters compat. It also still prevents the half-migrated
    state (``Makefile.DragonFly`` + ``overlay.dops`` together) that
    ``assess_dops`` rejects.

    ``diffs/``, ``dragonfly/`` and ``newport/`` are intentionally NOT
    blocked — they are dops sources too (``patch apply diffs/X``, the
    ``dragonfly/`` folder, type=dport ``newport/``).

    Returns None (allowed) when the path is not a ``Makefile.DragonFly``
    in a port subtree.
    """
    if not chroot_path.startswith("/work/DeltaPorts/ports/"):
        return None
    basename = chroot_path.rpartition("/")[2]
    if not basename.startswith("Makefile.DragonFly"):
        return None
    return {
        "ok": False,
        "error": (
            f"put_file rejected: {chroot_path!r} — DeltaPorts authoring is "
            f"dops-only (Step 48 cutover). New Makefile.DragonFly files are "
            f"not allowed; express the variable/target/conditional edit as "
            f"`mk` directives in overlay.dops instead."
        ),
        "path": chroot_path,
        "blocked_by": "compat_makefile_authoring_lock",
    }


def _reject_orphan_dops_write(chroot_path: str) -> dict | None:
    """Refuse ``put_file`` writes of ``*.dops`` files outside the
    port subtree.

    Background: the convert agent in gperf-20260525-173301Z hit a
    related guard, then "creatively" worked around it by writing
    ``overlay.dops`` to ``/work/overlay.dops`` (writable root).
    The write succeeded — there was no canonical-path check — and
    the file was orphaned: ``validate_dops`` reads from
    ``/work/DeltaPorts/ports/<origin>/overlay.dops``, so it saw
    "not found" and the agent burned its budget thrashing.

    Bright-line rule: ``*.dops`` files only live at
    ``/work/DeltaPorts/ports/<origin>/<name>.dops``. Anywhere else
    is an orphan write and should fail loudly with the right
    destination in the error message so the agent self-corrects.
    """
    if not chroot_path.endswith(".dops"):
        return None
    # Canonical: ports/<origin>/<name>.dops under DeltaPorts.
    if chroot_path.startswith("/work/DeltaPorts/ports/"):
        return None
    return {
        "ok": False,
        "error": (
            f"put_file rejected: {chroot_path!r} is a *.dops file "
            f"outside the port subtree. The canonical location is "
            f"/work/DeltaPorts/ports/<origin>/<name>.dops — writing "
            f"anywhere else produces an orphan file that "
            f"validate_dops and the composer cannot see."
        ),
        "path": chroot_path,
        "blocked_by": "orphan_dops_write",
    }


def _reject_dports_write(chroot_path: str) -> dict | None:
    """Refuse ``put_file`` writes to regenerated trees.

    Two trees are read-only outputs the agent must not write to:

    - ``/work/DPorts/`` — the **lock root**: last-known-good DPorts
      checkout. Not regenerated by materialize_dports (that's a common
      misconception). It's pinned to whatever DeltaPorts STATUS says
      was the last successful build. Edits here are out-of-band and
      ignored by every other tool.
    - ``/work/artifacts/compose/<target>/`` — the **compose root**:
      what materialize_dports outputs. Regenerated wholesale; any
      edits are wiped on the next materialize.

    Either way, the answer is the same: edit
    ``/work/DeltaPorts/ports/<origin>/`` (patches, Makefile.DragonFly,
    overlay.dops, dragonfly/*), then call materialize_dports.
    """
    is_lock_root = (
        chroot_path == "/work/DPorts"
        or chroot_path.startswith("/work/DPorts/")
    )
    is_compose_root = (
        chroot_path == "/work/artifacts/compose"
        or chroot_path.startswith("/work/artifacts/compose/")
    )
    if not (is_lock_root or is_compose_root):
        return None
    which = "lock root (/work/DPorts/)" if is_lock_root else (
        "compose root (/work/artifacts/compose/<target>/)"
    )
    return {
        "ok": False,
        "error": (
            f"put_file rejected: {chroot_path!r} is under the {which}. "
            "Lock root = last-known-good DPorts checkout (not regenerated "
            "by materialize). Compose root = materialize_dports output "
            "(wiped on every materialize). Either way, your edit will "
            "not survive. Edit /work/DeltaPorts/ports/<origin>/ instead "
            "(patches, Makefile.DragonFly, overlay.dops, dragonfly/* "
            "files), then call materialize_dports(<origin>) to apply."
        ),
        "path": chroot_path,
        "kind": "regenerated_tree_write_refused",
    }


def _reject_newport_write(chroot_path: str, tool: str) -> dict | None:
    """Refuse a write under a port's ``newport/``.

    poly-7pwa.35. For a dport, ``newport/`` is the port's origin: compose
    copies it in on every build line, as it copies the FreeBSD tree for
    any other port, and overlay.dops applies to it. A fix belongs in the
    overlay, where the scoping table (poly-7pwa.27) decides which lines it
    reaches. A change to ``newport/`` reaches every line whatever that
    table says, and leaves nothing a line can override. Only a person
    changes it. install_patches never writes there and delete_file only
    takes dragonfly/ and diffs/, so these two tools are the way in.
    """
    import posixpath

    prefix = "/work/DeltaPorts/ports/"
    norm = posixpath.normpath(chroot_path)
    parts = norm[len(prefix):].split("/") if norm.startswith(prefix) else []
    if len(parts) < 3 or parts[2] != "newport":
        return None
    origin = "/".join(parts[:2])
    return {
        "ok": False,
        "error": (
            f"{tool} refused: {chroot_path} is under newport/, this dport's "
            f"origin. Compose copies newport/ in on every build line, as "
            f"it copies the FreeBSD tree for any other port, so a change "
            f"here reaches every line and no line can override it "
            f"(poly-7pwa.35). Fix it in the overlay as for any port, in the "
            f"block your build-line brief names: a Makefile or pkg-plist "
            f"change is an `mk` or `text` op in {prefix}{origin}/overlay.dops; "
            f"a source patch goes through genpatch and `install_patches`; "
            f"many changes to one file are a diff under diffs/ applied with "
            f"`patch apply`; `file remove <path>` drops a file."
        ),
        "path": chroot_path,
        "blocked_by": "newport_upstream",
    }


# Paths inside the dsynth build root that are pure scaffolding /
# per-slot machinery, never the right place to look for a port's
# source. Refusing list_dir/grep here saves the agent from spending
# turns enumerating dsynth internals.
_DSYNTH_SCAFFOLDING_PREFIXES = (
    "/work/dsynth/build/Template",
)


def _reject_dsynth_scaffolding(chroot_path: str, op: str) -> dict | None:
    """Refuse list_dir/grep into dsynth's per-slot Template scaffolding.

    These paths exist (they're dsynth's read-only build "image" each
    slot mounts on top of) but they have nothing to do with any
    particular port. Models trying to find ``Makefile.in.rej`` often
    grep them blindly and burn turns on 500+ noise matches.
    """
    norm = chroot_path.rstrip("/")
    for prefix in _DSYNTH_SCAFFOLDING_PREFIXES:
        if norm == prefix or norm.startswith(prefix + "/"):
            return {
                "ok": False,
                "error": (
                    f"{op} refused: {chroot_path!r} is dsynth's per-slot "
                    "Template scaffolding (read-only build image), not a "
                    "port build dir. For a port's current build state try "
                    "/work/obj/<origin>/ (stale build artifacts) or "
                    "/work/dsynth/build/<slot>/construction/ during a "
                    "live build. For source overlays use "
                    "/work/DeltaPorts/ports/<origin>/."
                ),
                "path": chroot_path,
                "kind": "scaffolding_refused",
            }
    return None


# -----------------------------------------------------------------------------
# Tool functions (host-side, simple set — chroot-bound ones land in step 2c)
# -----------------------------------------------------------------------------


def list_dir(env: str, path: str, *, max_entries: int = 200) -> dict:
    """List the contents of a directory in the env's writable overlay.

    Returns up to ``max_entries`` entries, each with ``name``, ``kind``
    (file/dir/symlink/other), and ``size`` (for files). Useful when
    you don't know what's inside a directory or you need to find a
    config.log / patch / dragonfly-overlay file without a recursive
    grep.
    """
    refused = _reject_dsynth_scaffolding(path, op="list_dir")
    if refused is not None:
        return refused
    paths = env_paths(env)
    host = _resolve_chroot_path(paths, path)
    if not host.exists():
        return {"ok": False, "error": f"no such path: {path}", "kind": "missing", "path": path}
    if not host.is_dir():
        return {"ok": False, "error": f"not a directory: {path}", "kind": "not_a_directory", "path": path}
    entries: list[dict] = []
    truncated = False
    for i, child in enumerate(sorted(host.iterdir())):
        if i >= max_entries:
            truncated = True
            break
        if child.is_symlink():
            kind = "symlink"
            size = 0
        elif child.is_dir():
            kind = "dir"
            size = 0
        elif child.is_file():
            kind = "file"
            try:
                size = child.stat().st_size
            except OSError:
                size = 0
        else:
            kind = "other"
            size = 0
        entries.append({"name": child.name, "kind": kind, "size": size})
    return {
        "ok": True,
        "path": path,
        "entries": entries,
        "truncated": truncated,
        "total_returned": len(entries),
    }


_GET_FILE_DEFAULT_LIMIT_LINES = 200


def get_file(
    env: str,
    path: str,
    *,
    offset_lines: int = 0,
    limit_lines: int = _GET_FILE_DEFAULT_LIMIT_LINES,
    start_line: int = 0,
    end_line: int = 0,
) -> dict:
    """Read ``path`` from the env's writable overlay, **line-windowed**.

    Returns up to ``limit_lines`` lines starting at zero-indexed
    ``offset_lines``. Default is the first 200 lines.

    Why line-windowed: whole-file reads pile up in the conversation
    history. A 200KB ``Makefile.in`` returned to the LLM becomes
    200KB of prompt on every subsequent turn — quadratic cost. A
    smoke run on devel/libuv burned 1.5M tokens almost entirely on
    re-sent ``Makefile.in`` content. With windowed reads + grep-first
    discipline, the same investigation costs an order of magnitude less.

    The fields you get back:

    - ``content``: the slice of the file as text (UTF-8) or base64 for
      binary; line-windowing applies only to text content
    - ``total_lines``: total lines in the source file
    - ``first_line`` / ``last_line``: 1-indexed inclusive range covered
    - ``truncated``: True iff there are more lines past ``last_line``
    - ``sha256``: hash over the **full** file's bytes (stable across
      windows so ``put_file(expected_sha256=...)`` works regardless)
    - ``hint`` *(when truncated)*: a line telling you how to resume

    For binary content (NULs / non-UTF-8), the read is still
    whole-file (no line concept), but capped at 32KB to avoid the
    same problem. Use ``grep`` instead for searching binary-ish files.
    """
    paths = env_paths(env)
    host = _resolve_chroot_path(paths, path)
    if not host.exists():
        return {
            "ok": False,
            "error": f"no such file: {path}",
            "kind": "missing",
            "path": path,
        }
    if host.is_dir():
        return {
            "ok": False,
            "error": f"path is a directory; use list_dir or grep instead: {path}",
            "kind": "is_directory",
            "path": path,
        }
    if not host.is_file():
        return {
            "ok": False,
            "error": f"not a regular file: {path}",
            "kind": "not_a_regular_file",
            "path": path,
        }
    data = host.read_bytes()
    full_sha = _sha256(data)
    full_size = len(data)

    text: str | None = None
    if b"\x00" not in data:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = None

    if text is not None:
        lines = text.splitlines(keepends=True)
        total_lines = len(lines)
        # Clamp inputs defensively. limit_lines<=0 means "use default";
        # offset_lines<0 means "from start".
        if limit_lines <= 0:
            limit_lines = _GET_FILE_DEFAULT_LIMIT_LINES
        # A 1-indexed inclusive range wins when given. "lines 201-212"
        # is how the model states it and how every other harness's tool
        # takes it; offset+count is kept for existing callers.
        if start_line > 0:
            start = min(max(start_line - 1, 0), total_lines)
            end = (min(end_line, total_lines) if end_line > 0
                   else min(start + limit_lines, total_lines))
            end = max(end, start)
        else:
            if offset_lines < 0:
                offset_lines = 0
            start = min(offset_lines, total_lines)
            end = min(start + limit_lines, total_lines)
        # cat -n: number, tab, content — the convention Claude Code, Zed
        # and Roo Code all use. Numbers are the FILE's, so a window
        # starting at line 166 begins at 166 rather than 1. Without this
        # the model rebuilds the mapping in its own reasoning: one
        # measured turn spent 53,124 chars transcribing a file to attach
        # numbers before it could write a patch (poly-pg4).
        window = "".join(
            f"{n:6d}\t{line}"
            for n, line in enumerate(lines[start:end], start=start + 1)
        )
        truncated = end < total_lines
        # When the window is empty (offset past EOF, or empty file),
        # report first_line=0 to signal "no content returned" rather
        # than a confusing 1-past-last value. Otherwise it's the
        # 1-indexed first line covered.
        if end > start:
            first_line = start + 1
        else:
            first_line = 0
        # Already shown this exact window, and the file has not changed
        # since? Then the bytes are still verbatim in the conversation,
        # and returning them again buys nothing while re-billing them as
        # fresh input. Point at them instead.
        #
        # The sha is what makes this safe: after a put_file the hash
        # differs and the new content is returned normally. Keyed on the
        # window too, so asking for a different slice always reads.
        key = (env, path, start, limit_lines)
        if _READ_CACHE.get(key) == full_sha:
            return {
                "path": path,
                "encoding": "text",
                "unchanged": True,
                "sha256": full_sha,
                "size": full_size,
                "total_lines": total_lines,
                "first_line": first_line,
                "last_line": end,
                "truncated": truncated,
                "note": (
                    f"Lines {first_line}-{end} of {path} are unchanged "
                    f"since you read them earlier in this attempt "
                    f"(sha256 {full_sha[:12]}…), so the content is not "
                    f"repeated — scroll back to it. Pass different "
                    f"offset_lines/limit_lines to read another part, or "
                    f"grep to search."
                ),
            }
        _READ_CACHE[key] = full_sha
        result = {
            "path": path,
            "encoding": "text",
            "content": window,
            # Explicit, so nothing downstream has to infer it from the
            # shape of the text — and so put_file's guard has a name to
            # point at when it refuses numbered content.
            "content_is_line_numbered": True,
            "sha256": full_sha,
            "size": full_size,
            "total_lines": total_lines,
            "first_line": first_line,
            "last_line": end,
            "truncated": truncated,
        }
        if truncated:
            remaining = total_lines - end
            result["hint"] = (
                f"{remaining} more line(s) past line {end}. To continue, "
                f"call get_file({path!r}, start_line={end + 1}). To narrow "
                f"down without reading the whole file, prefer grep "
                f"(returns only matching lines + context)."
            )
        return result

    # Binary path: cap at 32KB and report what was elided. The agent
    # almost never needs raw binary content anyway; this is a backstop.
    _MAX_BINARY_BYTES = 32_768
    if len(data) > _MAX_BINARY_BYTES:
        capped = data[:_MAX_BINARY_BYTES]
        return {
            "path": path,
            "encoding": "base64",
            "content": base64.b64encode(capped).decode("ascii"),
            "sha256": full_sha,
            "size": full_size,
            "truncated": True,
            "hint": (
                f"binary file capped at {_MAX_BINARY_BYTES} bytes of "
                f"{full_size}. Use grep or extract specific tools rather "
                f"than reading the raw bytes."
            ),
        }
    return {
        "path": path,
        "encoding": "base64",
        "content": base64.b64encode(data).decode("ascii"),
        "sha256": full_sha,
        "size": full_size,
        "truncated": False,
    }


_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _validate_unified_diff(name: str, text: str) -> str | None:
    """Return why ``text`` is not a usable unified diff, or None if it is.

    Structural only — it does not need the target tree. Deliberately
    narrow: it refuses what patch(1) refuses, not everything a strict
    reading of the format would.

    Two rules earn their place, because between them they catch the
    artifact the agent produces when it hand-authors a diff (poly-7jw):
    a hunk whose body is *longer* than its header declares, and a patch
    with no ``+``/``-`` line at all, which applies cleanly and changes
    nothing.

    A third rule — "must end with a newline" — was tried and removed
    (poly-dq5). It flagged nothing patch(1) rejects and cost a whole
    job: on devel/libunwind it refused 15 writes and both
    install_patches calls, and the agent burned two attempts re-sending
    the same bytes. Over all 4199 dragonfly patches in DeltaPorts it
    flagged 6, all benign, including graphics/dcp2icc's own fix that
    built green.

    A final hunk that is *short* at EOF is tolerated for the same
    reason. devel/readline, shells/bash, net/openslp and net/hostapd210
    all ship a last hunk one trailing-context line short, and patch(1)
    applies them.
    """
    if not text.strip():
        return f"{name}: file is empty"

    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()

    hunks = changed = 0
    i = 0
    while i < len(lines):
        header = _HUNK_HEADER_RE.match(lines[i])
        if header is None:
            i += 1
            continue
        hunks += 1
        header_text = lines[i]
        old_want = int(header.group(2)) if header.group(2) is not None else 1
        new_want = int(header.group(4)) if header.group(4) is not None else 1
        old_got = new_got = 0
        i += 1
        # Stop once the header's own counts are satisfied. Reading on to
        # the next header would fold whatever sits between hunks — a
        # blank separator, a trailing newline at EOF — into this hunk's
        # tally and reject a good patch.
        while i < len(lines) and (old_got < old_want or new_got < new_want):
            line = lines[i]
            if _HUNK_HEADER_RE.match(line):
                break
            # A real file header (--- then +++) starts the next file; a
            # lone '---' inside a body is a deleted line.
            if line.startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ "):
                break
            if line.startswith("\\"):  # "\ No newline at end of file"
                i += 1
                continue
            marker = line[:1]
            if marker == "-":
                old_got += 1
                changed += 1
            elif marker == "+":
                new_got += 1
                changed += 1
            elif marker == " " or line == "":
                old_got += 1
                new_got += 1
            else:
                return (
                    f"{name}: line {i + 1} in a hunk body starts with "
                    f"{marker!r}; every body line needs a ' ', '-' or '+' prefix"
                )
            i += 1

        if old_got > old_want or new_got > new_want:
            return (
                f"{name}: hunk header {header_text!r} declares {old_want} old / "
                f"{new_want} new line(s) but the body carries more "
                f"({old_got} / {new_got}) — the body and the header have "
                f"drifted apart"
            )
        if (old_got, new_got) != (old_want, new_want):
            # Short. Tolerated only when the file simply ran out and the
            # shortfall is trailing context (context counts for both
            # sides, so an equal shortfall means no change line is
            # missing). Anything else is a real mismatch.
            short_old = old_want - old_got
            short_new = new_want - new_got
            if not (i >= len(lines) and short_old == short_new):
                return (
                    f"{name}: hunk header {header_text!r} declares {old_want} old / "
                    f"{new_want} new line(s); the body supplies {old_got} / {new_got}"
                )
        # Counts satisfied — a '+'/'-' line sitting right after them is
        # body the header never declared.
        if i < len(lines):
            trailing = lines[i]
            is_file_header = (
                trailing.startswith("--- ")
                and i + 1 < len(lines)
                and lines[i + 1].startswith("+++ ")
            )
            if trailing[:1] in ("+", "-") and not is_file_header:
                return (
                    f"{name}: line {i + 1} ({trailing[:40]!r}) is a change line "
                    f"past the end of hunk {header_text!r}, which declared only "
                    f"{old_want}/{new_want} line(s) — the body and the header "
                    f"have drifted apart"
                )

    if hunks == 0:
        return f"{name}: no '@@ -a,b +c,d @@' hunk header found"
    if changed == 0:
        return f"{name}: {hunks} hunk(s) but no '+' or '-' line — it would change nothing"
    return None


def _nearest_region(text: str, needle: str, *, max_lines: int = 24) -> tuple[int, str] | None:
    """The block in ``text`` that ``needle`` most nearly matches.

    Scored on whitespace-normalised lines, so a block that differs only
    in indentation scores as a full match. Returns ``(first_line,
    verbatim_text)`` with the file's real bytes — the point is to let
    the model copy the indentation rather than keep guessing at it.

    Why this exists: get_file renders ``f"{n:6d}\\t{line}"``, so a
    tab-indented line arrives as number, TAB, then the file's own TAB,
    and nothing says which is furniture. edit_file then wants that
    distinction reproduced exactly. On devel/libunwind the model tried
    two tabs, one tab, two spaces, six spaces, tab-plus-six-spaces and
    a literal backslash-t before hitting the real tab-plus-two-spaces
    (poly-dq5). aider has shipped the same idea for years as
    "Did you mean to match some of these actual lines?".
    """
    def norm(line: str) -> str:
        return re.sub(r"[ \t]+", " ", line).strip()

    lines = text.split("\n")
    needle_lines = needle.split("\n")
    if needle_lines and needle_lines[-1] == "":
        needle_lines.pop()
    if not needle_lines or not lines:
        return None

    want = [norm(l) for l in needle_lines]
    have = [norm(l) for l in lines]
    span = min(len(want), max_lines)

    best_score, best_at = 0, -1
    for i in range(max(1, len(have) - span + 1)):
        score = sum(1 for a, b in zip(have[i:i + span], want[:span]) if a and a == b)
        if score > best_score:
            best_score, best_at = score, i
    # Demand a real resemblance. A single incidental line matching in a
    # 24-line window is not a near miss, and pointing the model at an
    # unrelated region is worse than saying nothing.
    if best_at < 0 or best_score * 3 < span:
        return None
    end = min(len(lines), best_at + span)
    return best_at + 1, "\n".join(lines[best_at:end])


def _reject_malformed_patch_write(chroot_path: str, content: str) -> dict | None:
    """Refuse a structurally broken ``dragonfly/patch-*`` write.

    This is the path the malformed patch in poly-7jw actually took.
    ``install_patches`` validates what genpatch produced, but genpatch
    is not how the bad patch got there: when genpatch gave the agent
    nothing (because the file it diffed had been truncated first), the
    agent fell back to hand-authoring the diff and writing it straight
    into the overlay. Nothing looked at it until ``do-patch`` failed a
    build later, by which point the tool call that caused it was far
    out of view.

    Scoped to ``dragonfly/patch-*`` basenames — other files under
    ``dragonfly/`` are whole files the folder installs, not diffs, and
    must not be parsed as one.
    """
    if "/dragonfly/" not in chroot_path:
        return None
    if not chroot_path.rpartition("/")[2].startswith("patch-"):
        return None
    problem = _validate_unified_diff(chroot_path.rpartition("/")[2], content)
    if problem is None:
        return None
    return {
        "ok": False,
        "error": (
            f"refusing to write {chroot_path}: {problem}. Hand-authored "
            f"patches are where hunk headers and bodies drift apart — "
            f"generate the diff instead (dupe the file, edit it with "
            f"edit_file, then genpatch + install_patches), so the counts "
            f"come from diff(1) rather than from you."
        ),
        "kind": "malformed_patch_write",
        "path": chroot_path,
    }


def _reject_line_numbered_content(path: str, content: str) -> dict | None:
    """Refuse a write that still carries get_file's line numbers.

    get_file returns ``cat -n`` output — six-wide right-aligned number,
    tab, content — because the model otherwise rebuilds that mapping by
    hand at enormous cost. The hazard it introduces is that the model
    can echo the numbered text straight back into put_file and write a
    file where every line is prefixed with a number, silently corrupting
    it. Cheaper to refuse here than to debug a mangled patch later.

    Deliberately strict about what counts: three or more consecutive
    lines matching the exact emitted shape. Real files do contain
    number-then-tab lines — TSV data, some tables — but not the
    right-aligned six-column form repeated down the file.
    """
    lines = content.splitlines()
    if len(lines) < 3:
        return None
    numbered = re.compile(r"^\s{0,5}\d+\t")
    run = best = 0
    for line in lines:
        run = run + 1 if numbered.match(line) else 0
        best = max(best, run)
    if best < 3:
        return None
    return {
        "ok": False,
        "error": (
            f"refusing to write {path}: the content still has get_file's "
            f"line numbers on it ({best} consecutive numbered lines). "
            f"Those are display only — strip the number and tab from "
            f"each line before writing, or the file gets them baked in."
        ),
        "kind": "line_numbered_content",
        "path": path,
    }


def _payload_rel(chroot_path: str) -> tuple[str, str] | None:
    """(origin, port-relative path) for a file under a port's dragonfly/
    or diffs/ in the job's DeltaPorts tree, else None."""
    import posixpath

    prefix = "/work/DeltaPorts/ports/"
    norm = posixpath.normpath(chroot_path)
    parts = norm[len(prefix):].split("/") if norm.startswith(prefix) else []
    if len(parts) < 4 or parts[2] not in ("dragonfly", "diffs"):
        return None
    return "/".join(parts[:2]), "/".join(parts[2:])


def _plan_of(text: str | None):
    """The plan of an overlay text, or None when there is none or it does
    not plan."""
    from dportsv3.engine.api import build_plan  # noqa: PLC0415

    try:
        planned = build_plan(text, None) if text is not None else None
    except Exception:  # noqa: BLE001
        return None
    if planned is None or not planned.ok or planned.plan is None:
        return None
    return planned.plan


def _shared_payload(env: str, chroot_path: str, *, head_only: bool = False):
    """(readers, plan, target, origin, rel) when the job started with this
    payload file and another build line reads it, else None.

    poly-7pwa.29. The readers come from the working overlay and from the
    job's HEAD overlay: editing the overlay first does not open the file,
    and an overlay left half-edited does not lock it. ``head_only`` asks
    the HEAD overlay alone, for a delete: removing a file changes only the
    lines that read it when the job started. A file the job wrote is its
    own; when git cannot say, the file counts as committed.
    """
    found_rel = _payload_rel(chroot_path)
    if found_rel is None:
        return None
    target = peek_env_target(env) or ""
    if not target:
        return None
    origin, rel = found_rel
    port_rel = f"ports/{origin}/{rel}"

    overlay = env_paths(env).deltaports / "ports" / origin / "overlay.dops"
    found: list = []
    plan = None
    if not head_only:
        try:
            working = overlay.read_text()
        except (OSError, UnicodeDecodeError):
            working = None
        plan = _plan_of(working)
        found = _readers_elsewhere(plan, target, rel) if plan is not None else []
    if not found:
        head = _plan_of(_head_text(env, f"ports/{origin}/overlay.dops"))
        if head is not None:
            plan = head
            found = _readers_elsewhere(plan, target, rel)
    if not found:
        return None
    committed = _committed_paths(env, [port_rel])
    if committed is not None and port_rel not in committed:
        return None
    return found, plan, target, origin, rel


def _reject_shared_payload_write(env: str, chroot_path: str,
                                 tool: str) -> dict | None:
    """Refuse a write over a payload file another build line reads.

    poly-7pwa.29. The env builds one line, so a ``dragonfly/`` or
    ``diffs/`` file that an @any op, another line's op or the flat
    dragonfly/ folder (poly-u9n4) reads is never overwritten: nothing here
    can show the change is right for the others (poly-7pwa.27, row 5a).
    install_patches writes the line's own copy instead; this holds
    put_file and edit_file to the same rule, so a hand-written patch
    cannot land on the shared file either.
    """
    import posixpath

    from dportsv3.engine.models import FolderInstall  # noqa: PLC0415

    shared = _shared_payload(env, chroot_path)
    if shared is None:
        return None
    found, plan, target, origin, rel = shared
    prefix = "/work/DeltaPorts/ports/"
    lane = rel.split("/", 1)[0]

    who = ", ".join(f"`{t}`" for t in sorted({r.target for r in found}))
    head = (f"{tool} refused: {chroot_path} is read by {who}, and only "
            f"`{target}` is built here, so changing it changes lines nothing "
            f"here tested (poly-7pwa.27). ")
    copies = [r for r in found
              if isinstance(r, FolderInstall) or r.kind == "file.materialize"]
    if not copies:
        advice = ("It is applied with `patch apply`, and a second copy "
                  "cannot replace it on one line. Leave it: change what it "
                  f"does on `{target}` with a later op in the `target "
                  f"{target}` block, or say in your report that it is wrong "
                  "for every line.")
        return {"ok": False, "error": head + advice, "path": chroot_path,
                "blocked_by": "shared_payload"}
    first = copies[0]
    dst = (first.dst if isinstance(first, FolderInstall)
           else posixpath.normpath(str(first.payload.get("dst")
                                       or f"dragonfly/{rel.rsplit('/', 1)[-1]}")))
    # Named after the destination, as install_patches names it.
    own = f"{lane}/{target}/{dst.rsplit('/', 1)[-1]}"
    # What this line installs at that destination: the last op or folder
    # file to fill it, in apply order. If that is its own copy, the edit
    # belongs there.
    port_dir = env_paths(env).deltaports / "ports" / origin
    winner = _line_payload(plan, target, port_dir).get(dst)
    mine = (winner if winner is not None and winner.target == target
            and _src_of(winner) not in (None, rel) else None)
    if mine is not None:
        src = _src_of(mine)
        how = ("its folder installs it" if isinstance(mine, FolderInstall)
               else f"`file materialize {src} -> {dst}` in its block")
        advice = (f"`{target}` has its own copy: {how}. Edit "
                  f"{prefix}{origin}/{src} instead; overlay.dops needs no "
                  f"edit.")
    elif own == rel:
        advice = (f"It is in `{target}`'s own folder, but a `target` list "
                  f"makes another line read it too, so no copy of it is "
                  f"`{target}`'s alone. Leave it and say so in your report.")
    elif _folder_delivers(plan, target, port_dir, own, dst):
        advice = (f"Write this line's own copy at {prefix}{origin}/{own}: "
                  f"the dragonfly/ folder installs it on `{target}` only, "
                  f"after the shared file, so it replaces that file on "
                  f"`{target}` and overlay.dops needs no edit (poly-u9n4). "
                  f"For a patch cut with genpatch, `install_patches` does "
                  f"this.")
    else:
        advice = (f"Write this line's own copy at {prefix}{origin}/{own} and "
                  f"add `file materialize {own} -> {dst}` to the `target "
                  f"{target}` block: a later op with the same destination "
                  f"replaces the shared file on `{target}` only. For a patch "
                  f"cut with genpatch, `install_patches` does both.")
    return {"ok": False, "error": head + advice, "path": chroot_path,
            "blocked_by": "shared_payload"}


def _reject_new_flat_payload(env: str, chroot_path: str) -> dict | None:
    """Refuse creating a flat dragonfly/ file on a port that had overlay
    content when the job started.

    poly-u9n4: the folder is the install, so where a file sits IS its
    scope, and a flat ``dragonfly/<x>`` reaches every build line with no
    op. On a port other lines already build, new work is this line's
    alone (poly-7pwa.27, row 2): install_patches puts it in
    ``dragonfly/@<line>/``, and a hand-written file goes there too. A file
    an op reads is the op's to scope, and a compat port copies dragonfly/
    as it is, so neither is refused.
    """
    from dportsv3.engine.payload import (  # noqa: PLC0415
        explicit_reads, folder_scope,
    )

    found_rel = _payload_rel(chroot_path)
    target = peek_env_target(env) or ""
    if found_rel is None or not target:
        return None
    origin, rel = found_rel
    if folder_scope(rel) != "@any":
        return None
    port_dir = env_paths(env).deltaports / "ports" / origin
    overlay = port_dir / "overlay.dops"
    if not overlay.is_file() or (port_dir / rel).exists():
        return None
    try:
        plan = _plan_of(overlay.read_text())
    except (OSError, UnicodeDecodeError):
        plan = None
    if plan is not None and rel in explicit_reads(plan.ops):
        return None
    prefix = f"ports/{origin}/"
    committed = _committed_paths(env, [*_fresh_probe(port_dir, prefix),
                                       prefix + rel])
    if committed is not None and (
            prefix + rel in committed
            or _started_fresh(env, prefix, committed)):
        return None
    own = f"dragonfly/{target}/{rel.split('/', 1)[1]}"
    return {
        "ok": False,
        "error": (
            f"put_file refused: {chroot_path} would be a new file in the "
            f"flat dragonfly/, which every build line installs, and this "
            f"port already had overlay content when the job started; only "
            f"`{target}` is built here (poly-7pwa.27). Write it to "
            f"/work/DeltaPorts/ports/{origin}/{own} instead: that folder is "
            f"installed on `{target}` only, as dragonfly/"
            f"{rel.split('/', 1)[1]}, with no op."
        ),
        "path": chroot_path,
        "blocked_by": "flat_payload",
    }


def put_file(
    env: str,
    path: str,
    content: str,
    *,
    encoding: str = "text",
    expected_sha256: str | None = None,
) -> dict:
    """Write ``content`` to ``path`` in the env's writable overlay.

    ``encoding`` is ``"text"`` (UTF-8) or ``"base64"``. If
    ``expected_sha256`` is given, the existing file's sha256 must match
    or the write fails (optimistic lock against the LLM editing stale
    content). File mode is preserved for existing files.

    Writes under ``/work/DPorts/`` are refused — that tree is wiped on
    the next ``materialize_dports``. The error message points the
    agent at the correct ``/work/DeltaPorts/ports/<origin>/`` path.
    """
    refused = _reject_dports_write(path)
    if refused is not None:
        return refused
    refused = _reject_makefile_dragonfly_authoring(path)
    if refused is not None:
        return refused
    refused = _reject_orphan_dops_write(path)
    if refused is not None:
        return refused
    refused = _reject_newport_write(path, "put_file")
    if refused is not None:
        return refused
    if encoding == "text":
        refused = _reject_line_numbered_content(path, content)
        if refused is not None:
            return refused
        refused = _reject_malformed_patch_write(path, content)
        if refused is not None:
            return refused
    refused = _reject_shared_payload_write(env, path, "put_file")
    if refused is not None:
        return refused
    refused = _reject_new_flat_payload(env, path)
    if refused is not None:
        return refused
    paths = env_paths(env)
    host = _resolve_chroot_path(paths, path)

    if encoding == "base64":
        data = base64.b64decode(content.encode("ascii"))
    elif encoding == "text":
        data = content.encode("utf-8")
    else:
        raise ValueError(f"unknown encoding: {encoding}")

    if expected_sha256 is not None:
        if not host.is_file():
            raise RuntimeError(
                f"put_file: expected_sha256 given but file does not exist: {path}"
            )
        current = _sha256(host.read_bytes())
        if current != expected_sha256:
            raise RuntimeError(
                f"put_file: sha256 mismatch on {path} "
                f"(expected {expected_sha256[:12]}…, got {current[:12]}…)"
            )

    mode = host.stat().st_mode & 0o777 if host.is_file() else None
    host.parent.mkdir(parents=True, exist_ok=True)
    host.write_bytes(data)
    if mode is not None:
        host.chmod(mode)
    return {"path": path, "sha256": _sha256(data), "size": len(data)}


def edit_file(
    env: str,
    path: str,
    old_string: str,
    new_string: str,
    *,
    expected_sha256: str | None = None,
    replace_all: bool = False,
) -> dict:
    """Replace ``old_string`` with ``new_string`` in ``path``.

    The targeted counterpart to :func:`put_file`. ``get_file`` windows
    its reads so a large file never lands whole in the prompt; with
    ``put_file`` as the only write, changing one line of a 19KB source
    meant re-emitting all 19KB from a 200-line view of it, and the
    model truncated instead (poly-7jw: 19229 bytes written back as 47).
    An anchored replace removes that class — the untouched bytes are
    never in the model's hands.

    ``old_string`` must match exactly once unless ``replace_all`` is
    set; zero and ambiguous matches both fail rather than guess. The
    same write guards as ``put_file`` apply, plus the line-number
    check on both strings — numbers left on ``old_string`` would
    otherwise surface as a bare "no match" with no hint why.

    Text only: a file that is not valid UTF-8 has no string to anchor
    on, and is directed back to ``put_file`` with base64.
    """
    for guard in (
        _reject_dports_write(path),
        _reject_makefile_dragonfly_authoring(path),
        _reject_orphan_dops_write(path),
        _reject_newport_write(path, "edit_file"),
        _reject_line_numbered_content(path, old_string),
        _reject_line_numbered_content(path, new_string),
    ):
        if guard is not None:
            return guard

    replace_all = _as_bool(replace_all, name="edit_file: replace_all")
    if isinstance(replace_all, dict):
        return replace_all

    if not old_string:
        return {
            "ok": False,
            "error": "edit_file: old_string is empty — give the text to replace",
            "path": path,
        }
    if old_string == new_string:
        return {
            "ok": False,
            "error": "edit_file: old_string and new_string are identical — nothing to do",
            "path": path,
        }

    paths = env_paths(env)
    host = _resolve_chroot_path(paths, path)
    if not host.is_file():
        return {"ok": False, "error": f"edit_file: no such file: {path}", "path": path}

    raw = host.read_bytes()
    if expected_sha256 is not None:
        current = _sha256(raw)
        if current != expected_sha256:
            return {
                "ok": False,
                "error": (
                    f"edit_file: sha256 mismatch on {path} "
                    f"(expected {expected_sha256[:12]}…, got {current[:12]}…) — "
                    f"the file changed since you read it; re-read before editing"
                ),
                "path": path,
            }
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {
            "ok": False,
            "error": (
                f"edit_file: {path} is not UTF-8 text and has no string to "
                f"anchor on — use put_file with encoding='base64'"
            ),
            "path": path,
        }

    count = text.count(old_string)
    if count == 0:
        result = {
            "ok": False,
            "error": (
                f"edit_file: old_string not found in {path}. It must match the "
                f"file byte for byte, including indentation."
            ),
            "path": path,
            "matches": 0,
        }
        near = _nearest_region(text, old_string)
        if near is not None:
            first_line, region = near
            result["nearest_line"] = first_line
            result["nearest_text"] = region
            hint = (
                f" The closest region is at line {first_line}; its exact "
                f"bytes are in nearest_text. Copy that verbatim as "
                f"old_string rather than retyping it."
            )
            if "\t" in region:
                hint += (
                    " It contains TAB characters — get_file's line-number "
                    "separator is also a tab, so the indentation you see "
                    "there is not what the file holds."
                )
            result["error"] += hint
        else:
            result["error"] += (
                " Nothing in the file resembles it — re-read the region with "
                "get_file or narrow it with grep."
            )
        return result
    if count > 1 and not replace_all:
        return {
            "ok": False,
            "error": (
                f"edit_file: old_string matches {count} times in {path}. "
                f"Extend it with surrounding lines until it is unique, or "
                f"pass replace_all=true to change every occurrence."
            ),
            "path": path,
            "matches": count,
        }

    updated = text.replace(old_string, new_string)
    refused = _reject_malformed_patch_write(path, updated)
    if refused is not None:
        return refused
    refused = _reject_shared_payload_write(env, path, "edit_file")
    if refused is not None:
        return refused

    data = updated.encode("utf-8")
    # Temp-and-replace, not a plain write: a write that dies partway
    # through leaves a truncated file, which is the exact failure this
    # tool exists to prevent. Same directory so the rename is atomic.
    mode = host.stat().st_mode & 0o777
    with tempfile.NamedTemporaryFile(
        mode="wb", dir=str(host.parent), delete=False
    ) as tmp:
        tmp.write(data)
        tmp_path = Path(tmp.name)
    tmp_path.chmod(mode)
    tmp_path.replace(host)

    # A window around the first edit, so the model can confirm the
    # result without a second read costing a full get_file turn.
    edited_line = text[: text.index(old_string)].count("\n")
    new_lines = updated.splitlines()
    lo = max(0, edited_line - 3)
    hi = min(len(new_lines), edited_line + new_string.count("\n") + 4)
    return {
        "ok": True,
        "path": path,
        "sha256": _sha256(data),
        "size": len(data),
        "replacements": count if replace_all else 1,
        "first_edit_line": edited_line + 1,
        "context": "\n".join(new_lines[lo:hi]),
    }


def delete_file(env: str, path: str) -> dict:
    """Delete a payload file under a port's ``dragonfly/`` or ``diffs/``.

    poly-u9n4.4. Once the dragonfly/ folder is the install, removing a
    patch's op no longer drops the patch: a file no op reads is installed
    on every line its folder names. So dropping a patch means deleting the
    file, and the runner no longer deletes "unreferenced" ones for the
    agent (reconcile.py).

    Guarded like put_file and edit_file (poly-7pwa.29). A file the job
    started with that another build line read then is refused: the line
    drops it with ``file remove`` in its own block instead, which runs
    after the folder installs it. And a file an op still reads is refused
    until that op is gone, or the next compose fails on the op.
    """
    import posixpath

    from dportsv3.engine.models import FolderInstall  # noqa: PLC0415
    from dportsv3.engine.payload import explicit_reads  # noqa: PLC0415

    found_rel = _payload_rel(path)
    if found_rel is None:
        return {
            "ok": False,
            "error": (
                "delete_file: only a file under /work/DeltaPorts/ports/"
                "<origin>/dragonfly/ or .../diffs/ can be deleted. To stop "
                "applying anything else, edit overlay.dops."
            ),
            "path": path,
        }
    origin, rel = found_rel

    shared = _shared_payload(env, path, head_only=True)
    if shared is not None:
        found, plan, target, _, _ = shared
        who = ", ".join(f"`{t}`" for t in sorted({r.target for r in found}))
        head = (f"delete_file refused: {path} is read by {who}, and only "
                f"`{target}` is built here, so deleting it changes lines "
                f"nothing here tested (poly-7pwa.27). ")
        copies = [r for r in found
                  if isinstance(r, FolderInstall) or r.kind == "file.materialize"]
        port_dir = env_paths(env).deltaports / "ports" / origin
        here = {_src_of(w) for w in _line_payload(plan, target, port_dir).values()}
        if copies and rel not in here and rel not in explicit_reads(
                op for op in plan.ops if op.target == target):
            advice = (f"It does not reach `{target}` at all: it is the other "
                      f"line's. Leave it.")
        elif copies:
            first = copies[0]
            dst = (first.dst if isinstance(first, FolderInstall)
                   else posixpath.normpath(str(first.payload.get("dst") or rel)))
            advice = (f"To drop it on `{target}` only, add `file remove "
                      f"{dst}` to the `target {target}` block: it runs after "
                      f"the file is installed, and every other line keeps it.")
        else:
            advice = ("It is applied with `patch apply`. Leave it: undo what "
                      f"it does on `{target}` with a later op in the `target "
                      f"{target}` block, or say in your report that it is "
                      "wrong for every line.")
        return {"ok": False, "error": head + advice, "path": path,
                "blocked_by": "shared_payload"}

    port_dir = env_paths(env).deltaports / "ports" / origin
    try:
        plan = _plan_of((port_dir / "overlay.dops").read_text())
    except (OSError, UnicodeDecodeError):
        plan = None
    if plan is not None and rel in explicit_reads(plan.ops):
        return {
            "ok": False,
            "error": (
                f"delete_file refused: an op in overlay.dops still reads "
                f"{rel}, and the next compose would fail on it. Remove that "
                f"op first -- in the same edit as whatever replaces it -- "
                f"then delete the file."
            ),
            "path": path,
            "blocked_by": "op_reads_it",
        }

    host = _resolve_chroot_path(env_paths(env), path)
    if not host.is_file():
        return {"ok": False, "error": f"delete_file: no such file: {path}",
                "path": path}
    host.unlink()
    # Directories left empty go too, up to the lane itself. Resolved, as
    # host is: /work/DeltaPorts is a link to the job's worktree.
    stop = port_dir.resolve()
    parent = host.parent
    while parent != stop and parent.is_dir() and not any(parent.iterdir()):
        parent.rmdir()
        parent = parent.parent
    return {"ok": True, "path": path, "deleted": True}


def _git_diff_with_untracked(env: str, rel: str) -> subprocess.CompletedProcess:
    """Run ``git diff`` for ``rel`` against HEAD, including untracked files.

    Plain ``git diff`` is silent on untracked files; agents that create
    new files (e.g. a fresh ``overlay.dops`` on a compat-mode port)
    would otherwise produce an empty diff despite a real edit.
    ``add --intent-to-add`` registers a placeholder entry so the new
    file shows up as an addition in the diff; ``reset`` after returns
    the index to its prior state so we leave no staged residue.

    Runs IN-CHROOT. It used to run on the host against
    ``<writable>/work/DeltaPorts``, which worked while that was an ordinary
    checkout. Since B1 it can be a linked worktree, and a worktree's ``.git``
    file holds an *absolute* ``gitdir:`` pointer written with the chroot's
    ``/work/...`` prefix — so host-side git in one fails outright with "not a
    git repository". Host-side access to the tree is now file I/O only.
    """
    return _git_in_ports_tree(env, f"diff -- {shlex.quote(rel)}", rel)


def _git_diff_against_base(
    env: str, base_branch: str, rel: str,
) -> subprocess.CompletedProcess:
    """Step 30 slice 2: capture the diff between the env's base
    branch and the current working tree for ``rel``.

    Combines committed deltas on the current bundle branch
    (convert's overlay.dops creation, files-removed deletions,
    etc.) with the agent's uncommitted working-tree edits (patch
    agent's overlay.dops edits). ``--intent-to-add``
    handles freshly-created files; the trailing reset returns the
    index to its prior state.

    Use case: ``analysis/delivery.diff`` — the artifact the
    Accept-delivery path sends to the configured provider. Unlike
    ``changes.diff`` (HEAD-relative, audit focus), this is
    "everything since upstream" and is therefore the correct
    shape for an upstream PR.
    """
    return _git_in_ports_tree(
        env, f"diff {shlex.quote(base_branch)} -- {shlex.quote(rel)}", rel,
    )


def _git_in_ports_tree(env: str, git_args: str, rel: str) -> subprocess.CompletedProcess:
    """Run one ``git <git_args>`` in the env's ports tree, bracketed by the
    intent-to-add/reset dance, and return the middle command's result.

    One place builds these so both diff helpers share the bracket and the
    chroot prefix. ``rel`` is added before and reset after, so a
    freshly-created file shows up as an addition without leaving staged
    residue.
    """
    q_rel = shlex.quote(rel)
    script = (
        f"cd {shlex.quote(PORTS_DIR)} && "
        f"git add --intent-to-add -- {q_rel} >/dev/null 2>&1; "
        f"git {git_args}; rc=$?; "
        f"git reset -- {q_rel} >/dev/null 2>&1; "
        f"exit $rc"
    )
    return _exec(env, "/bin/sh", "-c", script, cwd=PORTS_DIR)


def emit_diff(env: str, origin: str, relpath: str) -> dict:
    """Return the working-tree diff for ``ports/<origin>/<relpath>``.

    Pure read — never commits. Captures both modified-tracked and
    freshly-created files (the ``--intent-to-add`` dance in
    ``_git_diff_with_untracked``). ``diff`` is empty only when the path
    truly hasn't changed vs HEAD. ``ok`` is False only on git invocation
    errors (rc >= 128), not on "no changes" (rc=0).
    """
    paths = env_paths(env)
    rel = f"ports/{origin}/{relpath}"
    p = _git_diff_with_untracked(env, rel)
    diff_text, diff_trunc = _tail(p.stdout, max_bytes=_MAX_STREAM_BYTES * 2)
    return _exec_result(
        p.returncode, "", p.stderr,
        origin=origin,
        relpath=relpath,
        diff=diff_text,
        diff_truncated=diff_trunc,
    )


def grep(
    env: str,
    pattern: str,
    path: str,
    *,
    include: str | None = None,
    max_bytes: int = 8192,
    context: int = 3,
) -> dict:
    """Recursive grep over the env's writable overlay, with context lines.

    Uses POSIX ``grep -rn`` (always present on dfly) — not ripgrep,
    which isn't packaged for DragonFly. ``ok=True`` whenever grep
    ran without error, even when there were zero matches (rc=1 from
    grep is "no matches", not a failure). ``ok=False`` only when
    grep itself crashed (rc>=2) or the path is invalid.

    ``context`` (default 3) is the number of surrounding lines
    (``grep -C``) returned per match, so the agent rarely needs to
    fall back to ``get_file`` after grep. Set to 0 to suppress
    context entirely. The token cost difference between "matches +
    a few context lines" and "the whole 200KB Makefile.in" is the
    difference between affordable and not.
    """
    refused = _reject_dsynth_scaffolding(path, op="grep")
    if refused is not None:
        refused["pattern"] = pattern
        refused["matches"] = ""
        refused["match_count"] = 0
        return refused
    paths = env_paths(env)
    host = _resolve_chroot_path(paths, path)
    if not host.exists():
        return {
            "ok": False,
            "error": f"no such path: {path}",
            "pattern": pattern,
            "matches": "",
            "match_count": 0,
        }
    # -E extended regex (closest to rg's default), -r recursive, -n line numbers,
    # -I skip binary files, --include= glob (gnu/bsd grep both support it),
    # -C <n> context lines around each match (both GNU and BSD grep support it).
    cmd = ["grep", "-rnIE"]
    if context and context > 0:
        cmd.append(f"-C{int(context)}")
    if include:
        cmd.append(f"--include={include}")
    cmd.extend(["--", pattern, str(host)])
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except OSError as exc:
        return {
            "ok": False,
            "error": f"grep invocation failed: {exc}",
            "pattern": pattern,
            "matches": "",
            "match_count": 0,
        }
    # grep exit codes: 0 = matches, 1 = no matches, ≥2 = error
    if p.returncode >= 2:
        return {
            "ok": False,
            "error": (p.stderr.strip() or f"grep exited with rc={p.returncode}"),
            "pattern": pattern,
            "matches": p.stdout,
            "match_count": 0,
        }
    output = p.stdout
    match_count = output.count("\n") if output else 0
    truncated = False
    if len(output) > max_bytes:
        output = output[:max_bytes]
        truncated = True
    return {
        "ok": True,
        "root": str(host),
        "pattern": pattern,
        "matches": output,
        "match_count": match_count,
        "truncated": truncated,
        "max_bytes": max_bytes,
    }


# -----------------------------------------------------------------------------
# Chroot-bound tool functions — all shell out via `dportsv3 dev-env exec`
# -----------------------------------------------------------------------------


def _exec(
    env: str,
    *argv: str,
    cwd: str = "/work/DeltaPorts",
    input_text: str | None = None,
    timeout: int | None = None,
) -> subprocess.CompletedProcess:
    """Run ``argv`` inside the dev-env chroot, return CompletedProcess.

    ``dev-env exec`` auto-mounts the env root on demand. Stdout/stderr
    are captured; callers decide how to surface them to the LLM.

    ``input_text`` is fed to the subprocess's stdin (useful for tools
    that prompt — e.g. dsynth's "rebuild local repository? [Y/n]"). If
    None, stdin is /dev/null (so an unexpected prompt fails fast rather
    than hanging).
    """
    return subprocess.run(
        [*_dev_env_cmd(), "exec", "--quiet", "--cwd", cwd, env, "--", *argv],
        capture_output=True,
        text=True,
        check=False,
        input=input_text if input_text is not None else "",
        timeout=timeout,
    )


# --------------------------------------------------------------------
# Compose-freshness tracking (refuses dsynth_build against a stale
# compose tree — observed false positive on devel/gperf 2026-05-26
# where dsynth claimed rebuild_ok=true against a pre-corruption
# compose because materialize_dports had failed 3× mid-attempt).
#
# State is per-(env, origin) and lives in-process: dsynth_build is
# always called inside an agent attempt that's also calling
# materialize_dports, so the in-memory dict is sufficient. The hash
# is recomputed from disk at each check, so external operator
# changes are still caught (the next dsynth_build will see a
# mismatch and refuse).
# --------------------------------------------------------------------

# (env, origin) → port-subtree content hash at last successful materialize
_MATERIALIZE_STATE: dict[tuple[str, str], str] = {}

# (env, path, offset, limit) → sha256 of the file when that exact window
# was last returned to the model, THIS ATTEMPT.
#
# Scoped to an attempt on purpose. The saving here is "you already have
# these bytes in your context"; a retry starts from a fresh message list,
# so carrying this across attempts would withhold content the model does
# not actually have. `reset_attempt_caches` is what enforces that, and
# attempt_loop calls it before every attempt.
_READ_CACHE: dict[tuple[str, str, int, int], str] = {}


def reset_attempt_caches() -> None:
    """Forget what the model has been shown; call at each attempt start."""
    _READ_CACHE.clear()


def reset_attempt_workspace(
    env: str, origin: str | None, *, attempt_idx: int = 1
) -> dict:
    """Clear the scratch an attempt inherits from the one before it.

    Two shared locations outlive a single attempt and quietly poison the
    next one (poly-dq5):

    ``/work/genpatch-out`` is shared by every job and nothing empties
    it. ``install_patches`` with no explicit list installs every
    ``patch-*`` it finds there into whichever origin is current, so one
    attempt's output — or one *port's* output — can land in another.
    Measured: libunwind's malformed patch sat there for nine hours.

    The port's WRKDIR survives too. ``make extract`` is a no-op once the
    cookie exists, so a later attempt inherits the earlier one's edits
    and ``dupe`` snapshots them as the baseline; the diff genpatch then
    produces is missing every hunk from the earlier attempts. Measured
    on devel/libunwind attempt 4, which read its own attempt-1 edit and
    concluded "the upstream source already has the DragonFly support".

    The WRKDIR is only cleaned from the second attempt onward. Between
    *jobs* it is already handled — ``reset_port`` runs
    ``_clean_port_workdir`` as its first stage when a patch job ends —
    so cleaning on attempt 1 would buy nothing and cost a full
    re-extract of a tree that is already pristine.

    Both stages are best-effort — a failure here is reported but does
    not stop the attempt, which can still do useful work.
    """
    result: dict = {"ok": True, "origin": origin}
    try:
        genpatch_out = env_paths(env).writable / "work" / "genpatch-out"
        removed = []
        if genpatch_out.is_dir():
            for f in sorted(genpatch_out.iterdir()):
                if f.is_file() and f.name.startswith("patch-"):
                    f.unlink()
                    removed.append(f.name)
        result["genpatch_out_cleared"] = removed
    except Exception as exc:  # noqa: BLE001 — best-effort
        result["genpatch_out_error"] = str(exc)[:200]

    if origin and attempt_idx > 1:
        try:
            # _clean_port_workdir drops the materialize baseline along
            # with the WRKSRC path, which is right for reset_port but
            # wrong here: it tracks ports/<origin>/ against the compose
            # tree at /work/artifacts/compose, and cleaning a WRKDIR
            # under /work/obj does not invalidate that. Losing it would
            # make dsynth_build refuse with blocked_by=stale_compose
            # until the agent re-materialized, costing a turn per retry
            # for nothing. dsynth_build re-checks the subtree hash
            # anyway, so a baseline that has genuinely gone stale is
            # still caught there.
            baseline = _MATERIALIZE_STATE.get((env, origin))
            cleaned = _clean_port_workdir(env, origin)
            if baseline is not None:
                _MATERIALIZE_STATE[(env, origin)] = baseline
            result["workdir_clean_ok"] = bool(cleaned.get("ok"))
            if not cleaned.get("ok"):
                result["workdir_clean_error"] = (
                    cleaned.get("stderr_tail") or cleaned.get("error", "")
                )[:200]
        except Exception as exc:  # noqa: BLE001 — best-effort
            result["workdir_clean_ok"] = False
            result["workdir_clean_error"] = str(exc)[:200]
    return result


def _subtree_hash_for(
    env: str, origin: str, also: Sequence[str],
) -> str:
    """:func:`_port_subtree_hash` with ``also`` omitted when it is empty.

    The hash function is a monkeypatch seam in several tests. Passing
    ``also=()`` would break every stub that predates poly-lt5q for no
    behavioural gain, since the single-origin call is exactly what the
    empty set means.
    """
    if not also:
        return _port_subtree_hash(env, origin)
    return _port_subtree_hash(env, origin, also=also)


def _port_subtree_hash(
    env: str, origin: str, *, also: Sequence[str] = (),
) -> str:
    """Hash of ``ports/<origin>/`` contents in the env's writable layer.

    Used to detect "the substrate has changed since the last
    successful materialize_dports". Computed host-side using Python's
    hashlib over the writable overlay — same physical filesystem the
    chroot writes to, no need to enter the chroot. Reads files in
    sorted relpath order so the hash is stable across calls.

    ``also`` folds further origins into the same digest — pass the
    port's ``patch_origin`` so an edit in the master's subtree
    invalidates the slave's baseline (poly-lt5q). Without it a slave
    whose master was just edited keeps a matching hash, the
    stale-compose guard in :func:`_dsynth_run` never fires, and dsynth
    builds the pre-edit compose tree while reporting ``rebuild_ok``.
    Each origin's relpaths are namespaced by origin so two subtrees
    cannot alias each other.

    Returns empty string on any error (no env paths, port subtree
    doesn't exist, OS-level read failure) — caller treats that as
    "no valid baseline" and refuses dsynth_build, which is the
    conservative answer. A *missing* extra origin is an error too: a
    patch origin that vanished is exactly when the baseline should not
    be trusted.

    Prior shell-pipeline implementation used ``sort -z`` and
    ``xargs -0`` — both GNU-only flags. On DragonFly the BSD ``sort``
    rejects ``-z`` and the pipeline silently produced no hash,
    so every dsynth_build refused with "no successful
    materialize_dports" (observed on archivers/liblz4 2026-05-26).
    """
    try:
        paths = env_paths(env)
    except Exception:
        return ""
    h = hashlib.sha256()
    for current in origin_set(origin, also):
        port_dir = paths.deltaports / "ports" / current
        if not port_dir.is_dir():
            return ""
        h.update(current.encode("utf-8"))
        h.update(b"\0")
        try:
            for path in sorted(port_dir.rglob("*")):
                if not path.is_file():
                    continue
                rel = path.relative_to(port_dir).as_posix()
                h.update(rel.encode("utf-8"))
                h.update(b"\0")
                try:
                    h.update(path.read_bytes())
                except OSError:
                    return ""
                h.update(b"\0")
        except OSError:
            return ""
    return h.hexdigest()


BOOTSTRAP_REASON = (
    "Step 48 bootstrap: deterministic header; patch authors the body"
)


def read_status_type(env: str, origin: str) -> str | None:
    """Lowercased STATUS token (port/dport/mask/lock) for a port in the
    dev-env, or None when STATUS is absent/empty."""
    try:
        p = _exec(
            env, "/bin/sh", "-c",
            'head -1 "$DELTAPORTS_ROOT/ports/$1/STATUS" 2>/dev/null',
            "_", origin,
        )
    except Exception:
        return None
    token = (p.stdout or "").strip().split()[:1]
    if not token:
        return None
    lowered = token[0].lower()
    return lowered if lowered in {"port", "dport", "mask", "lock"} else None


def ensure_bootstrap_overlay(env: str, origin: str) -> dict:
    """Make sure ``origin`` has its bootstrap header in the tree
    ``PORTS_DIR`` points at *right now*.

    Triage writes this header, but triage has no worktree: it writes into
    the shared checkout, untracked. The patch job then cuts a fresh
    ``git worktree`` and repoints PORTS_DIR at it, and ``worktree add``
    does not carry untracked files — so the overlay the harness had just
    created was not in the tree the patch job composed, and the compose
    refused (poly-451).

    Writing it again here is what makes the patch job responsible for its
    own starting state rather than for an ordering that spans two
    modules, which is the same reason the compose itself moved into this
    preflight. Idempotent: a port that already has an overlay is left
    alone, so this is a no-op for every port that never needed a
    bootstrap.

    Best-effort on purpose. The compose immediately after this is the
    gate, and it already refuses the job with a message operators know;
    a second refusal path here would only change which message an
    unreachable env produces. So this never fails the job on its own —
    it reports what it did in ``written``/``reason`` and lets the
    compose be the arbiter of whether the tree is usable.
    """
    from dportsv3.agent.overlay_state import (  # noqa: PLC0415
        bootstrap_decision,
    )
    from dportsv3.engine import emit  # noqa: PLC0415

    try:
        facts = probe_overlay_facts(env, origin)
    except Exception as exc:
        return {"written": False, "reason": "probe_failed",
                "error": f"probe_overlay_facts failed: {exc}"[:200]}
    if facts.overlay_dops:
        return {"written": False, "reason": "overlay_present"}

    decision = bootstrap_decision(facts, read_status_type(env, origin))
    # Only "bootstrap" writes. "abort" means the port carries compat
    # artifacts a stub would silently drop — triage already routes those
    # to a manual handoff, so reaching here at all is unexpected; leave
    # the tree alone and let the compose speak for itself.
    if decision.action != "bootstrap":
        return {"written": False, "reason": decision.action}

    header = emit.overlay(
        emit.header(
            port=origin, type=decision.overlay_type,
            reason=BOOTSTRAP_REASON,
        ),
        [],
    )
    res = put_file(env, f"{PORTS_DIR}/ports/{origin}/overlay.dops", header)
    if res.get("ok") is False:
        return {"written": False, "reason": "write_failed",
                "error": (res.get("error") or "put_file failed")[:200]}
    return {"written": True, "reason": "bootstrapped",
            "overlay_type": decision.overlay_type}


def materialize_dports(env: str, origin: str) -> dict:
    """Regenerate the DPorts tree for ``origin`` using ``reapply`` inside the env.

    Returns a result dict (``ok``, ``rc``, ``stdout_tail``,
    ``stderr_tail``, etc.). The LLM inspects ``ok`` and the tails
    to decide what to do — no exceptions bubble up for build failures.

    Env-level failures (missing py311 deps, broken venv) used to be
    inferred from stderr here and tagged onto the result; that path
    moved to ``dportsv3.agent.health`` as a direct probe. The runner
    gates on health before claiming jobs; tool errors that look
    health-related trigger a cache-invalidating re-probe.

    On success, records the port subtree's content hash so
    :func:`dsynth_build` can detect a stale compose tree later in
    the same attempt.
    """
    # poly-lt5q: reapply every origin this job may have touched, not
    # just its own. A slave whose fix landed in the master's subtree
    # needs the *master* re-composed; composing only the slave leaves
    # the change on disk and out of the compose tree dsynth reads.
    origins = invariant_origins(env, origin)
    # Resolved before the loop, then dropped: compose rewrites the
    # Makefile the relation is derived from, so the next probe has to
    # look again.
    for current in origins:
        forget_port_relation(env, current)
    result = None
    for current in origins:
        p = _exec(env, "reapply", current)
        current_result = _exec_result(
            p.returncode, p.stdout, p.stderr, origin=current,
        )
        if result is None or not current_result.get("ok"):
            # Report the job's own origin on success; on failure report
            # the origin that actually failed, so the agent is not sent
            # to look at a port that composed fine.
            result = current_result
        if not current_result.get("ok"):
            break
    assert result is not None  # origins is never empty
    if result.get("ok"):
        h = _subtree_hash_for(env, origin, origins[1:])
        if h:
            _MATERIALIZE_STATE[(env, origin)] = h
    else:
        # Failed materialize invalidates the baseline — substrate
        # may be in an intermediate state. Drop the entry; next
        # dsynth_build sees "no baseline" and refuses.
        _MATERIALIZE_STATE.pop((env, origin), None)
    return result


def materialize_dports_with_report(env: str, origin: str) -> dict:
    """Step 37: like :func:`materialize_dports`, but invokes reapply
    with ``--json`` so the caller gets the structured compose report
    instead of the text formatter's stdout.

    Returns a dict shaped like ``materialize_dports`` (``ok``, ``rc``,
    ``stdout_tail``, ``stderr_tail``) PLUS:

    - ``report``: parsed compose result dict, or ``None`` when the
      JSON didn't parse (compose's stdout may carry preamble lines
      before/around the JSON document; we try to recover but degrade
      gracefully).

    Used by the convert defer loop to identify which framework patch
    failed via ``report['ports'][i]['dops_failed_op_results'][j]
    ['diagnostics'][0]['source_path']`` directly — no text scraping,
    no dependency on the human formatter's bracket suffix being
    deployed.
    """
    p = _exec(env, "reapply", "--json", origin)
    result = _exec_result(p.returncode, p.stdout, p.stderr, origin=origin)
    try:
        report = json.loads((p.stdout or "").strip())
    except (json.JSONDecodeError, ValueError):
        report = None
    result["report"] = report if isinstance(report, dict) else None
    return result


WRKDIRPREFIX = "/work/obj"

# Why the agent's `make` calls set NO_DEPENDS.
#
# A dsynth builder installs the port's dependencies from the repo it
# built itself (`pkg install /packages/All/<pkgfile>`), so inside a
# builder every version matches the tree. The dev-env chroot has no such
# repo: its /usr/local comes from the base, provisioned once from the
# official mirror, which tracks DragonFly releases rather than a ports
# branch. The base is null-mounted read-only and shared across envs, so
# nothing can install a tree-matched package into it either.
#
# `*-depends` resolve with DEPENDS_TARGET=install, which walks into each
# unsatisfied dependency and builds it. Against a mismatched /usr/local
# that recursion dies on a version skew several ports deep, long before
# do-extract runs — a wall the agent cannot see and cannot fix by
# editing the port's patches.
#
# We don't need those dependencies. `make extract` unpacks the distfile
# and `make patch` applies files/patch-* then dragonfly/*; both use tools
# from the base. bsd.port.mk guards every depends type on this one
# variable:
#
#     .for deptype in PKG EXTRACT PATCH FETCH BUILD LIB RUN TEST
#     ${deptype:tl}-depends:
#     .  if defined(${deptype}_DEPENDS) && !defined(NO_DEPENDS)
#
# Its only other uses are in `fetch-required`/`fetch-required-list`,
# which we never invoke, and it leaves WRKSRC, PATCHDIR, PATCH_LIST,
# EXTRACT_ONLY and DISTFILES untouched.
#
# The cost: a port whose extract genuinely needs an unarchiver package
# now fails in do-extract rather than while installing it. Base bsdtar
# covers gz/bz2/xz/zst, so this is rare — and `make_extract` names
# EXTRACT_DEPENDS in the failure so it reads as a missing tool rather
# than a corrupt distfile.
NO_DEPENDS = "NO_DEPENDS=yes"

# Why the agent's `make` calls set PACKAGE_BUILDING.
#
# bsd.default-versions.mk derives a handful of *_DEFAULT knobs from what
# is installed rather than from what the tree declares. PERL5_DEFAULT is
# the one that bites:
#
#     .  if !exists(${LOCALBASE}/bin/perl) || (!defined(_PORTS_ENV_CHECK) \
#         && defined(PACKAGE_BUILDING))
#     PERL5_DEFAULT?=     5.42                    # what the tree declares
#     .  elif !defined(PERL5_DEFAULT)
#     _PERL5_FROM_BIN!=   ${LOCALBASE}/bin/perl -e 'printf "%vd\n", $$^V;'
#     PERL5_DEFAULT:=     ${_PERL5_FROM_BIN:R}    # what happens to be installed
#
# The base's perl is whatever the official mirror had; the tree wants a
# newer one. So PERL5_DEFAULT resolves to the installed version, perl5.mk
# rejects it as unsupported, and IGNORE is set. An IGNOREd port has no
# real targets at all — bsd.port.mk replaces extract, patch and eleven
# others with `echo the reason; exit 1` — so the agent cannot even unpack
# a distfile to re-cut a patch, and NO_DEPENDS above never gets reached.
#
# dsynth sets this in every builder's make.conf (dsynth's build.c:
# addbuildenv("PACKAGE_BUILDING", "yes", BENV_MAKECONF)), which is why
# the same tree builds there and IGNOREs here. Setting it makes the
# agent read the tree the way the builder it is repairing reads it,
# rather than diverging from it a second way.
#
# Not a bypass: with it set the framework itself stops objecting. The
# port-facing effects run the same direction — NO_PACKAGE and
# MANUAL_PACKAGE_BUILD ports become IGNOREd, exactly as they are on the
# farm, so the agent declines them instead of pretending. WRKSRC,
# PATCHDIR, PATCH_LIST, EXTRACT_ONLY, DISTFILES and DISTNAME are
# unchanged (verified against the tree on hardware).
PACKAGE_BUILDING = "PACKAGE_BUILDING=yes"


# Per-(env, origin) WRKSRC cache, populated by `make_extract()` and
# read by `genpatch()` (to invoke the script from the right cwd with a
# WRKSRC-relative arg).
#
# Stays at module scope because the worker is otherwise stateless;
# entries live for the runner process's lifetime. A worker restart
# between extract and a downstream call empties the cache — those
# downstream calls then fall back to legacy behavior. The patch
# agent's per-attempt opening procedure already calls make_extract
# first, so the cache is repopulated naturally on the next attempt.
_WRKSRC_CACHE: dict[tuple[str, str], str] = {}


# Step 38a: per-env compose-target cache. process_patch_job populates it
# at attempt start with the build line the env composes, after checking it
# against the job's (poly-7pwa.14), so every target-scoped read here scopes
# by what the env actually builds. Empty value (None or "") is the @any
# default.
_TARGET_CACHE: dict[str, str | None] = {}


def set_env_target(env: str, target: str | None) -> None:
    """Record the env's compose target for downstream target-scoped
    reads (``get_effective_overlay``).

    Called by the runner at attempt start.
    """
    _TARGET_CACHE[env] = target


def peek_env_target(env: str) -> str | None:
    """Non-destructive read of the cached compose target for `env`.

    Returns None on cache miss (no target set → fall back to @any).
    """
    return _TARGET_CACHE.get(env)


def get_effective_overlay(env: str, origin: str) -> dict:
    """Return the scope-filtered, ordered ops effective for the env's
    build target — Step 38f's agent-visible read surface.

    Today the agent reads ``overlay.dops`` via ``get_file`` and has to
    mentally apply scope filtering: walk top-to-bottom tracking the
    active ``target @X`` directive, keep ops whose scope is ``@any``
    or matches the env's target, drop the rest. With multi-target
    overlays enabled by 38d this gets error-prone fast. This function
    externalizes the work into a tool — feed it origin, get back
    structured ops the engine would actually apply.

    ``effective_ops`` IS IN APPLY ORDER, WHICH IS NOT FILE ORDER. Every
    ``@any`` op executes before any of the target's own, whatever the
    file says (``order_ops_for_target``), and ``mk``/``text`` ops are
    last-wins. Reporting file order here named the wrong winner for any
    port with a per-target block — an ``@any`` op written *below* a
    ``@main`` one loses on ``@main``, and wins only on build lines that
    have no block of their own writing the same subject — and this is the
    tool whose whole job is to answer "what will compose do"
    (poly-7pwa.11). ``apply_index`` is the ordinal in that sequence; it
    is the op's real position because ``order_ops_for_target`` sorts
    mismatched scopes strictly last, so every effective op is seen before
    any filtered one.

    Returns a dict with::

        {
            "ok": True,
            "target": "<env target>",
            "effective_ops": [<PlanOp dict + scope + apply_index>, ...],
            "filtered_out": [<PlanOp dict + scope + reason>, ...],
            "folder_installs": [{"src", "dst", "scope"}, ...],
            "overlay_path": "ports/<origin>/overlay.dops",
        }

    ``folder_installs`` is what the dragonfly/ folder installs on this
    line with no op (poly-u9n4), in install order: the flat files go in
    before every ``@any`` op, ``dragonfly/@<target>/`` after them and
    before the target's own. Without it the answer to "what will compose
    do" left out every patch no op names.

    Or on failure::

        {"ok": False, "error": "<actionable message>"}

    Failure modes:

    - Env target not in the cache (runner didn't call
      ``set_env_target``) → refuse with a calling-context-bug
      message.
    - Overlay parses but fails semantic checks (operator hand-edit,
      invalid scope, etc.) → refuse with the engine's first diagnostic.
    - Overlay parses but emits no scoped ops → return empty lists.

    On a port with no ``overlay.dops`` (a fresh port that's never had
    agent edits), ``ok=True`` with empty lists — not an error.
    """
    from dportsv3.engine.api import build_plan  # noqa: PLC0415
    from dportsv3.engine.models import order_ops_for_target  # noqa: PLC0415

    target = peek_env_target(env)
    if not target:
        return {
            "ok": False,
            "error": (
                f"env {env!r} has no compose target cached "
                f"(t.target is unset). This indicates a calling-context "
                f"bug: the cache should be populated at job start by "
                f"worker.set_env_target. Retrying will not help — "
                f"escalate."
            ),
        }

    paths = env_paths(env)
    workspace = paths.deltaports
    if not workspace.is_dir():
        return {
            "ok": False,
            "error": (
                f"env workspace does not exist: {workspace}. "
                f"Verify the env is set up before reading overlay state."
            ),
        }

    overlay_path = workspace / "ports" / origin / "overlay.dops"
    overlay_relpath = str(overlay_path.relative_to(workspace))

    if not overlay_path.is_file():
        return {
            "ok": True,
            "target": target,
            "effective_ops": [],
            "filtered_out": [],
            "folder_installs": [],
            "overlay_path": overlay_relpath,
        }

    try:
        text = overlay_path.read_text()
    except OSError as exc:
        return {
            "ok": False,
            "error": f"read failed for {overlay_relpath}: {exc}",
        }

    plan_result = build_plan(text, source_path=overlay_path)
    if not plan_result.ok or plan_result.plan is None:
        # Surface the first engine diagnostic verbatim.
        first = (
            plan_result.diagnostics[0] if plan_result.diagnostics else None
        )
        msg = (
            f"engine refused {overlay_relpath}: {first.code}: {first.message}"
            if first
            else f"engine refused {overlay_relpath} (no diagnostic returned)"
        )
        return {"ok": False, "error": msg}

    effective: list[dict] = []
    filtered: list[dict] = []
    # APPLY ORDER, NOT DECLARATION ORDER. The engine runs every @any op
    # before any of the target's own, whatever the file says, and mk/text
    # ops are last-wins -- so listing these in file order names the wrong
    # winner in exactly the multi-target case this tool exists for
    # (poly-7pwa.11). Same helper the apply loop uses, so the two cannot
    # drift apart.
    for op in order_ops_for_target(plan_result.plan.ops, target):
        op_dict = op.to_dict()
        # Rename per-op `target` → `scope` for the agent-facing
        # response. PlanOp.target IS the scope the op is bound to,
        # but the top-level `target` field in this dict already means
        # "the env's build target" — two different meanings need
        # two different names. Throughout Step 38 we've used `scope`
        # for the per-op layer; align the response shape.
        op_dict["scope"] = op_dict.pop("target")
        if op.target in ("@any", target):
            # Position in the sequence the engine will actually execute.
            # The agent needs an ordinal it can reason about without
            # having to know the three-phase rule itself.
            op_dict["apply_index"] = len(effective)
            effective.append(op_dict)
        else:
            filtered.append({
                **op_dict,
                "reason": (
                    f"scope {op.target} does not match env target {target}"
                ),
            })

    from dportsv3.engine.payload import folder_installs  # noqa: PLC0415

    installs = [
        {"src": i.src, "dst": i.dst, "scope": i.target}
        for i in folder_installs(
            overlay_path.parent, plan_result.plan.ops, target)
    ]
    return {
        "ok": True,
        "target": target,
        "effective_ops": effective,
        "filtered_out": filtered,
        "folder_installs": installs,
        "overlay_path": overlay_relpath,
    }


def probe_overlay_facts(env: str, origin: str):
    """Collect raw overlay facts from inside the dev-env chroot."""
    from dportsv3.agent.overlay_state import (  # noqa: PLC0415
        OverlayFacts,
        declared_overlay_type,
        makefile_dragonfly_text_auto_safe,
    )
    from dportsv3.newport import compat_entries  # noqa: PLC0415

    cmd = r'''
set -u
PORT="$DELTAPORTS_ROOT/ports/$1"
[ -d "$PORT" ] || { echo MISSING=1; exit 0; }
echo MISSING=0
[ -e "$PORT/overlay.dops" ] && echo DOPS=1 || echo DOPS=0
for f in "$PORT"/Makefile.DragonFly "$PORT"/Makefile.DragonFly.@any; do
    [ -e "$f" ] || continue
    echo MKDFLY=${f##*/}
done
for f in "$PORT"/Makefile.DragonFly.*; do
    [ -e "$f" ] || continue
    case "${f##*/}" in Makefile.DragonFly.@any) continue ;; esac
    echo TARGET_MKDFLY=${f##*/}
done
if [ -d "$PORT/dragonfly" ]; then
    find "$PORT/dragonfly" -type f | sed "s|^$PORT/||; s|^|DRAGONFLY_FILE=|"
fi
if [ -d "$PORT/diffs" ]; then
    find "$PORT/diffs" -type f \( -name '*.diff' -o -name '*.patch' \) \
        | sed "s|^$PORT/||; s|^|DIFF_FILE=|"
fi
[ -d "$PORT/newport" ] && echo NEWPORT=1 || echo NEWPORT=0
# `|| continue`, not `&& echo`: an unmatched glob makes the test false,
# and as the last command that was the script's exit status. Every port
# without newport/ failed the probe (poly-6mpg).
for f in "$PORT"/newport/*; do
    [ -e "$f" ] || continue
    echo NEWPORT_ENTRY=${f##*/}
done
'''
    p = _exec(env, "/bin/sh", "-c", cmd, "_", origin)
    if p.returncode != 0:
        raise RuntimeError(
            f"overlay fact probe failed for {origin!r} in env "
            f"{env!r} (rc={p.returncode}): "
            f"{(p.stderr or '').strip()[:300]}"
        )

    flags: dict[str, list[str] | bool] = {
        "MKDFLY": [],
        "TARGET_MKDFLY": [],
        "DRAGONFLY_FILE": [],
        "DIFF_FILE": [],
        "NEWPORT_ENTRY": [],
    }
    for line in (p.stdout or "").splitlines():
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if key in {"MKDFLY", "TARGET_MKDFLY", "DRAGONFLY_FILE", "DIFF_FILE",
                   "NEWPORT_ENTRY"}:
            flags.setdefault(key, [])
            assert isinstance(flags[key], list)
            flags[key].append(value)
        else:
            flags[key] = value == "1"

    if flags.get("MISSING"):
        return OverlayFacts(origin=origin, port_exists=False)

    makefiles = tuple(sorted(flags.get("MKDFLY") or ()))
    targeted = tuple(sorted(flags.get("TARGET_MKDFLY") or ()))
    auto_safe = False
    reasons: list[str] = []
    if len(makefiles) == 1 and makefiles[0] == "Makefile.DragonFly":
        cat_cmd = 'cat "$DELTAPORTS_ROOT/ports/$1/Makefile.DragonFly"'
        cat = _exec(env, "/bin/sh", "-c", cat_cmd, "_", origin)
        if cat.returncode == 0:
            auto_safe, reason = makefile_dragonfly_text_auto_safe(cat.stdout)
        else:
            auto_safe, reason = False, "makefile_read_error"
        reasons.append(reason)
    elif makefiles or targeted:
        reasons.append("targeted_or_multiple_makefile_dragonfly")

    # The declared type: a dport's newport/ is its origin (poly-7pwa.35).
    overlay_type = None
    if flags.get("DOPS"):
        cat = _exec(env, "/bin/sh", "-c",
                    'cat "$DELTAPORTS_ROOT/ports/$1/overlay.dops"', "_", origin)
        if cat.returncode == 0:
            overlay_type = declared_overlay_type(cat.stdout)

    return OverlayFacts(
        origin=origin,
        port_exists=True,
        overlay_dops=bool(flags.get("DOPS")),
        makefile_dragonfly=makefiles,
        targeted_makefile_dragonfly=targeted,
        dragonfly_files=tuple(sorted(flags.get("DRAGONFLY_FILE") or ())),
        diff_files=tuple(sorted(flags.get("DIFF_FILE") or ())),
        newport=bool(flags.get("NEWPORT")),
        auto_safe_makefile=auto_safe,
        makefile_reasons=tuple(reasons),
        overlay_type=overlay_type,
        newport_compat=tuple(compat_entries(flags.get("NEWPORT_ENTRY") or ())),
    )


def assess_dops(env: str, origin: str):
    """Return the shared overlay assessment for a port in the dev-env."""
    from dportsv3.agent.overlay_state import assess_overlay  # noqa: PLC0415
    return assess_overlay(probe_overlay_facts(env, origin))


def classify_dops(env: str, origin: str) -> str:
    """Classify a port's dops state by inspecting the dev-env's
    writable overlay (the substrate the convert agent writes into).

    Returns one of: ``converted`` / ``auto_safe_pending`` /
    ``needs_judgment`` / ``not_in_scope``.

    Probes facts inside the chroot, then feeds the shared
    overlay-state assessment used by host-side tooling. The probe
    touches:

    - ``$DELTAPORTS_ROOT/ports/<origin>/overlay.dops``
    - ``$DELTAPORTS_ROOT/ports/<origin>/Makefile.DragonFly[.*]``
    - ``$DELTAPORTS_ROOT/ports/<origin>/dragonfly/`` (with content)
    - ``$DELTAPORTS_ROOT/ports/<origin>/diffs/`` (with .diff/.patch)
    - ``$DELTAPORTS_ROOT/ports/<origin>/newport/``

    The classification rules match :func:`dportsv3.agent.dops.classify`,
    but file checks happen against the env's view, not the host clone.
    """
    return assess_dops(env, origin).state


import shlex  # noqa: E402 — needed by assert_port_clean / reset_port


def origin_set(origin: str, also: Sequence[str] = ()) -> list[str]:
    """``origin`` plus ``also``, de-duplicated, order preserved.

    poly-lt5q: the per-origin invariants below (clean, subtree hash,
    commit, reset) each answer a question about "the work this job
    touched". For a slave port that work lands at ``patch_origin`` —
    usually the master — so scoping them to the job's own origin makes
    them go *quiet* rather than red: preflight reports clean while the
    master carries uncommitted work, and the stale-compose guard never
    fires. Every one of them takes a set now.
    """
    out: list[str] = []
    for candidate in (origin, *also):
        if candidate and candidate not in out:
            out.append(candidate)
    return out


def assert_port_clean(
    env: str, origin: str, *, also: Sequence[str] = (),
) -> dict:
    """Step 25g: assert the env's ``ports/<origin>/`` subtree is
    at git HEAD with no uncommitted or untracked changes.

    Returns ``{ok: bool, dirty_paths: list[str]}``. dirty_paths is
    the parsed output of ``git status --porcelain`` for the
    subtree — empty when ok=True.

    Used by:
    - verify-fix's pre-replay check (apply-and-build refuses to
      replay against a dirty port subtree; operator must
      ``git stash`` or ``dportsv3 dev-env reset-port`` first)
    - the patch flow's pre-job invariant (future 25d slice)
    - operator inspection via the CLI

    ``also`` adds further origins to the same check — pass the port's
    ``patch_origin`` so a fix written into the master's subtree is
    visible here (poly-lt5q). Without it this returns clean for a slave
    whose master is dirty, which is the failure mode that motivated the
    parameter.

    Runs ``git status`` inside the chroot for substrate parity
    with every other tool.
    """
    origins = origin_set(origin, also)
    rels = [f"ports/{o}" for o in origins]
    pathspec = " ".join(shlex.quote(r) for r in rels)
    rel = " ".join(rels)
    p = _exec(
        env, "/bin/sh", "-c",
        f"cd /work/DeltaPorts && git status --porcelain "
        f"--untracked-files=all -- {pathspec}",
        cwd="/work/DeltaPorts",
    )
    if p.returncode != 0:
        return _exec_result(
            p.returncode, p.stdout or "", p.stderr or "",
            error=f"git status failed for {rel}",
        )
    raw = (p.stdout or "").rstrip("\n")
    if not raw:
        return {"ok": True, "dirty_paths": [], "untracked_only": True}
    # Each porcelain line: "XY path" (X=index, Y=worktree, a space,
    # then the path). "??" is untracked. Keep the status code so
    # callers can tell a freshly bootstrapped (untracked) overlay
    # baseline apart from leftover tracked edits from a prior run.
    # For renames git emits "old -> new" — we keep the new side.
    dirty: list[str] = []
    untracked_only = True
    for line in raw.splitlines():
        if not line:
            continue
        status = line[:2]
        if status != "??":
            untracked_only = False
        path = line[3:].strip() if len(line) > 3 else line[2:].strip()
        if "->" in path:
            path = path.split("->", 1)[1].strip()
        dirty.append(path)
    return {
        "ok": False,
        "dirty_paths": dirty,
        "untracked_only": untracked_only,
    }


def reset_port(env: str, origin: str, *, also: Sequence[str] = ()) -> dict:
    """Wipe the per-origin WRKDIR, drop the origin's packages and recompose
    it from the main checkout, so the env is left with a pristine WRKDIR, no
    package built from the job's tree, and a composed tree that matches the
    repository.

    All three live outside the job's worktree — ``/work/obj``, the dsynth
    repository and ``/work/artifacts/compose`` — and are shared across jobs,
    so destroying the worktree does not clean them and this still has work
    to do.

    What it no longer does is reset the source checkout. That stage existed to
    stop one job's escaped writes reaching the next one through the shared
    checkout; since B1 each job works in its own worktree, which is destroyed
    with the job.

    Stages, in order:

    1. Best-effort ``make clean`` against the compose root to
       remove the WRKDIR under ``$WRKDIRPREFIX/<origin>/<version>/``
       along with any ``.orig`` files / agent edits the prior job
       left in WRKSRC. Runs first because the agent's edits to the
       substrate haven't been undone yet — so the in-tree Makefile
       (or any .DragonFly fragments) still reflects the patched
       state ``make clean`` was authored against.

    2. Drop from the dsynth repository the packages of every origin a
       ``dsynth_build`` built since the env's last reset
       (``_BUILT_ORIGINS``, :func:`_drop_built_packages`). A build that
       passed left one made from the agent's tree; kept, it has the version
       dsynth compares, so an operator ``dsynth build`` of the reset port
       builds nothing and reports no failure (poly-jao2). Before the
       compose, because the package name is read from the tree that was
       built. Surfaces as ``packages_dropped`` (and
       ``packages_drop_error``) but does not flip ``ok``.

    3. Compose each origin from ``PORTS_MAIN_DIR``, regenerating
       ``/work/artifacts/compose/<target>/<origin>/`` from the repository
       the job branched from.

       Not via ``reapply``, which is what this did until poly-at76. That
       helper composes ``--delta-root PORTS_DIR``, and for the life of the
       job that is the symlink to its worktree, destroyed in ``runner.py``
       only after this returns. So it composed the agent's last state,
       reported success, and left the shared tree contradicting the repo.
       Measured on devel/glib20, a build reporting "packages built: 3,
       failed: 0" against a tree missing two of five patches (poly-15l);
       and on multimedia/libx264, an operator ``dbuild`` going green on a
       dead job's re-cut patch that DeltaPorts never had. Composing the
       main checkout does not depend on when the worktree goes — the same
       fix verify's cleanup took (poly-mdf7).

       The next job does not rely on this: each attempt composes its
       origin before it works (the compose-at-start in ``steps.py``), and
       a job that is killed never gets here. What this stage buys is an
       env that matches the repository between jobs, which is what an
       operator build there reads.

       Best-effort, and every origin is attempted: a failure means that
       origin does not compose at baseline, which was already true when
       the job started, so it is not a regression caused by reset.
       Surfaces as ``baseline_compose_ok``/``baseline_compose_error``
       for diagnosis but does not flip ``ok``.

    Cache hygiene: ``_clean_port_workdir`` drops ``_WRKSRC_CACHE``
    and ``_MATERIALIZE_STATE`` entries for ``(env, origin)`` so any
    code path that holds a cached path/hash sees the cache miss and
    re-derives.

    Every stage is best-effort: failures surface as ``workdir_clean_*`` /
    ``packages_drop_error`` / ``baseline_compose_*`` keys in the result but
    do not flip ``ok``.
    """
    # 1. Best-effort WRKDIR cleanup — runs against the still-patched
    # substrate (the in-tree Makefile/.DragonFly is what ``make clean``
    # was authored against). ok stays True even on failure.
    #
    # poly-lt5q: ``also`` extends every stage to the port's patch
    # origin, so a master edited on the slave's behalf gets its WRKDIR
    # cleaned, its packages dropped and its compose tree re-composed too.
    origins = origin_set(origin, also)
    workdir = _clean_port_workdir(env, origin)
    for extra in origins[1:]:
        _clean_port_workdir(env, extra)

    # The substrate reset that used to sit here is gone. It ran
    # `git checkout HEAD -- . && git clean -fd` over the whole tree because
    # writes that escaped ports/<origin> — a slave port patched via its
    # master's PATCHDIR, a failed attempt's leftovers — would otherwise
    # persist in the shared checkout and poison the next job. There is no
    # shared checkout now: the job's tree is a worktree that is destroyed with
    # the job, so those writes cannot outlive it.
    #
    # The other stages stay. They clean the WRKDIR under /work/obj, the dsynth
    # repository and the composed tree under /work/artifacts/compose, all of
    # which live outside the worktree and are shared across jobs.

    # 2. Drop the packages built from the job's tree (poly-jao2), while the
    # composed tree still names them. Only what a dsynth_build built: the
    # reset set first, then anything built outside it.
    built = _BUILT_ORIGINS.pop(env, set())
    drop = [o for o in origins if o in built] + sorted(built.difference(origins))
    packages = (_drop_built_packages(env, drop) if drop
                else {"ok": True, "dropped": []})

    # 3. Compose each origin from the main checkout, not through
    # `reapply`: that reads PORTS_DIR, still this job's worktree
    # (poly-at76). Every origin is attempted, and the first failure is
    # the one reported.
    failed = None
    for current in origins:
        rp = _exec(env, "/bin/sh", "-c", _baseline_compose_cmd(current),
                   cwd="/work")
        # Compose rewrites the Makefile the relation is read from, and the
        # agent may have moved it.
        forget_port_relation(env, current)
        if rp.returncode != 0 and failed is None:
            failed = rp

    result = {
        "ok": True,
        "origin": origin,
        "workdir_clean_ok": bool(workdir.get("ok")),
        "packages_dropped": packages["dropped"],
        "baseline_compose_ok": failed is None,
    }
    if not packages["ok"]:
        result["packages_drop_error"] = packages["error"]
    if not workdir.get("ok"):
        # Surface diagnosis without flipping the overall result.
        # Prefer the actual stderr tail since the static ``error``
        # label is just "make clean failed for <origin>" and the
        # stderr usually carries the make/target-specific reason.
        result["workdir_clean_error"] = (
            workdir.get("stderr_tail") or workdir.get("error", "")
        )[:300]
    if failed is not None:
        result["baseline_compose_error"] = (
            (failed.stderr or "") or (failed.stdout or "")
        )[-300:]
    return result


def _baseline_compose_cmd(origin: str) -> str:
    """The shell command composing ``origin`` from ``PORTS_MAIN_DIR``.

    The ``reapply`` helper's compose with the delta root swapped, spelled
    the way verify's cleanup spells it (dev-env ``apply_and_build``,
    poly-mdf7). The other roots and the target come from the env the exec
    runs in, as they do for ``reapply``.
    """
    return (
        f"{TOOL_BIN} compose"
        f' --target "$DPORTS_TARGET"'
        f" --origin {shlex.quote(origin)}"
        f" --delta-root {PORTS_MAIN_DIR}"
        f" --freebsd-root {FREEBSD_DIR}"
        f' --lock-root "${{DPORTS_LOCK_ROOT:-{LOCK_DIR}}}"'
        f' --output "$DPORTS_COMPOSE_ROOT"'
        f' --oracle-profile "${{DPORTS_ORACLE_PROFILE:-off}}"'
    )


def is_slave_port(env: str, origin: str) -> bool:
    """True if ``origin`` is a slave port (its Makefile sets ``MASTERDIR``).

    Detected from the composed port Makefile rather than ``make -V
    MASTERDIR`` to avoid invoking the ports framework: a slave's own
    Makefile carries an explicit ``MASTERDIR=`` assignment (the standard
    slave convention), and non-slaves never do. A bare ``MASTERDIR``
    *mention* (e.g. ``.include "${MASTERDIR}/Makefile"``) is not enough —
    we key on the assignment at line start.

    Fail-open: any probe error (no cached target, missing Makefile,
    grep error) returns False, so a hiccup never wrongly escalates a
    normal port to MANUAL.

    poly-lt5q: this is the *fallback*. :func:`probe_port_relation` asks
    the framework directly and answers the question that actually
    matters — where the patch has to be written. Prefer it; this stays
    for when the framework probe cannot run.
    """
    target = peek_env_target(env) or ""
    if not target:
        return False
    mk = f"/work/artifacts/compose/{target}/{origin}/Makefile"
    p = _exec(
        env, "/bin/sh", "-c",
        f"grep -qE '^MASTERDIR[[:space:]]*[?:]?=' {shlex.quote(mk)}",
        cwd="/work/DeltaPorts",
    )
    return p.returncode == 0


#: ``(env, origin)`` -> resolved :func:`probe_port_relation` dict. The
#: relation is a property of the composed Makefile, which only changes
#: when the substrate does; a per-attempt cache is plenty.
_RELATION_CACHE: dict[tuple[str, str], dict] = {}


def _relation_from_vars(
    origin: str, slave_port: str, master_port: str,
    patchdir: str, dfly_patchdir: str,
) -> dict:
    """Shape a relation dict from four raw ``make -V`` values.

    ``patch_origin`` is the whole point: the origin whose ``dragonfly/``
    the build will actually read. ``DFLY_PATCHDIR`` is
    ``${PATCHDIR:H}/dragonfly`` and ``PATCHDIR`` defaults to
    ``${MASTERDIR}/files``, so for most slaves it resolves into the
    *master's* directory and a patch materialized next to the slave's
    own overlay is never read. Some masters opt out with the
    ``PATCHDIR= ${.CURDIR}/files`` idiom, which gives each slave its own
    dir; both regimes are legitimate, so resolve rather than assume.

    Decided lexically with ``posixpath.normpath`` — the value carries
    ``..`` segments and the directory need not exist yet, so
    ``realpath`` is both unnecessary and less robust here.
    """
    import posixpath  # noqa: PLC0415

    is_slave = slave_port.strip().lower() == "yes"
    master = master_port.strip()
    dfly = dfly_patchdir.strip()

    own = False
    if dfly and not posixpath.isabs(dfly):
        # A relative DFLY_PATCHDIR (``./dragonfly``, seen on
        # editors/pico-alpine, whose Makefile sets PATCHDIR empty so
        # ``${PATCHDIR:H}`` degenerates to ``.``) is resolved by
        # do-patch against the port's own directory, because that is
        # make's cwd for the build. So it is the port's own dir.
        own = True
    elif dfly:
        parent = posixpath.dirname(posixpath.normpath(dfly))
        own = parent == origin or parent.endswith("/" + origin)

    if own or not is_slave:
        patch_origin = origin
    else:
        patch_origin = master or origin

    return {
        "ok": True,
        "origin": origin,
        "slave_port": is_slave,
        "master_port": master,
        "patchdir": patchdir.strip(),
        "dfly_patchdir": dfly,
        "patch_origin": patch_origin,
        "own_patchdir": own,
    }


def _unresolved_relation(origin: str, error: str) -> dict:
    """Fail-open relation: treat the port as its own patch origin.

    That is today's behaviour for every non-slave, so a probe failure
    degrades to the status quo rather than routing a patch somewhere
    nothing verified.
    """
    return {
        "ok": False,
        "origin": origin,
        "slave_port": False,
        "master_port": "",
        "patchdir": "",
        "dfly_patchdir": "",
        "patch_origin": origin,
        "own_patchdir": True,
        "error": error,
    }


def forget_port_relation(env: str, origin: str) -> None:
    """Drop the cached relation for ``(env, origin)``.

    The relation is derived from the composed Makefile, and the agent
    edits the thing that composes it — an overlay can add ``MASTERDIR``
    or redirect ``PATCHDIR``, which moves the patch origin. Compose is
    the moment that can change, so :func:`materialize_dports` calls
    this. Without it a long-lived runner would keep routing patches by
    a relation that stopped being true several edits ago.
    """
    _RELATION_CACHE.pop((env, origin), None)


#: Bound on the relation probe (poly-quu3). `make -V` is a seconds-long
#: read of the port's own Makefile, and this now runs on the MAIN thread at
#: tool_start to resolve the tail's origin set -- inside a try/except that
#: catches raises and not hangs. A build gets no timeout and should not; a
#: probe gets one and must.
RELATION_PROBE_TIMEOUT = 60


def probe_port_relation(
    env: str, origin: str, *, use_cache: bool = True,
) -> dict:
    """Resolve ``origin``'s master/slave relation from the framework.

    ``bsd.port.mk`` derives ``SLAVE_PORT`` and ``MASTER_PORT`` from
    ``MASTERDIR`` itself, so one ``make -V`` answers authoritatively what
    :func:`is_slave_port`'s grep can only guess at — and, more
    importantly, tells us ``DFLY_PATCHDIR``, which is where a patch has
    to go to be read at all.

    Returns the dict shaped by :func:`_relation_from_vars`; on any
    failure, :func:`_unresolved_relation` with ``ok=False``. Callers
    should use ``patch_origin`` and not re-derive it.

    Same invocation shape as :func:`_extracted_wrksrc`:
    ``PACKAGE_BUILDING`` because it changes how the ``*_DEFAULT`` knobs
    resolve, and ``WRKDIRPREFIX`` because bsd.port.mk's default is
    read-only in the dev-env.
    """
    key = (env, origin)
    if use_cache and key in _RELATION_CACHE:
        return _RELATION_CACHE[key]

    cmd = (
        f'cd "$DPORTS_COMPOSE_ROOT/{origin}" 2>/dev/null || exit 2; '
        f'make PORTSDIR="$DPORTS_COMPOSE_ROOT" '
        f'     WRKDIRPREFIX="{WRKDIRPREFIX}" '
        f'     {PACKAGE_BUILDING} '
        f'     BATCH=yes '
        f'     -V SLAVE_PORT -V MASTER_PORT -V PATCHDIR -V DFLY_PATCHDIR '
        f'  2>/dev/null'
    )
    try:
        p = _exec(env, "/bin/sh", "-c", cmd, cwd="/work/DeltaPorts",
                  timeout=RELATION_PROBE_TIMEOUT)
    except Exception as exc:  # pragma: no cover - transport failure
        return _unresolved_relation(origin, f"probe failed: {exc}")

    if p.returncode != 0:
        return _unresolved_relation(
            origin, f"make -V exited {p.returncode}",
        )

    # `make -V` prints one line per variable, in order, and an empty
    # line for an empty value — so the count is fixed and positional.
    # Take the LAST four rather than the first: a port whose Makefile
    # prints to stdout before bsd.port.mk is read would otherwise shift
    # every value by one and silently yield a wrong patch origin.
    lines = (p.stdout or "").splitlines()
    if len(lines) < 4:
        return _unresolved_relation(
            origin, f"make -V returned {len(lines)} lines, expected 4",
        )

    relation = _relation_from_vars(origin, *lines[-4:])
    if use_cache:
        _RELATION_CACHE[key] = relation
    return relation


def patch_origin_for(env: str, origin: str) -> str:
    """``origin``'s patch origin, or ``origin`` itself when unresolvable.

    Convenience for the many callers that want only this one field.
    """
    return probe_port_relation(env, origin).get("patch_origin") or origin


#: ``(env, master_origin)`` -> resolved sibling list.
_SIBLING_CACHE: dict[tuple[str, str], list[str]] = {}


def slave_siblings(
    env: str, master_origin: str, *, use_cache: bool = True,
) -> list[str]:
    """Every port whose ``MASTER_PORT`` resolves to ``master_origin``.

    A fix authored on a master reaches every slave that inherits from
    it, so ``rebuild_ok`` on the master alone is not evidence the fix is
    safe — it is evidence the master still builds. This is the set that
    has to build with it.

    Two stages, because neither alone is both cheap and correct. A grep
    for the master's *directory name* in ``MASTERDIR`` assignments
    narrows ~32k ports to a handful in one pass; ``make -V MASTER_PORT``
    then confirms each candidate authoritatively, since the grep cannot
    tell ``../mysql84-server`` from ``../mysql84-server-foo`` and a
    basename can repeat across categories.

    Returns ``[]`` when the grep finds nothing or fails — a sibling set
    we could not enumerate must not silently narrow the build, so
    callers treat empty as "no siblings known" and the caller-side log
    says so.
    """
    key = (env, master_origin)
    if use_cache and key in _SIBLING_CACHE:
        return _SIBLING_CACHE[key]

    basename = master_origin.rsplit("/", 1)[-1]
    if not basename:
        return []
    # -l: names only. The pattern keeps the assignment anchor so a bare
    # ${MASTERDIR} mention in an .include does not match.
    cmd = (
        f'cd "$DPORTS_COMPOSE_ROOT" 2>/dev/null || exit 2; '
        f'grep -rlE '
        f'{shlex.quote("^MASTERDIR[[:space:]]*[?:]?=.*" + basename)} '
        f'--include=Makefile . 2>/dev/null '
        r'| sed "s|^\./||; s|/Makefile$||"'
    )
    try:
        p = _exec(env, "/bin/sh", "-c", cmd, cwd="/work/DeltaPorts")
    except Exception:  # pragma: no cover - transport failure
        return []
    if p.returncode not in (0, 1):
        return []

    siblings: list[str] = []
    for candidate in (p.stdout or "").split():
        candidate = candidate.strip()
        if not candidate or candidate == master_origin:
            continue
        relation = probe_port_relation(env, candidate)
        if relation.get("master_port") == master_origin:
            siblings.append(candidate)

    siblings.sort()
    if use_cache:
        _SIBLING_CACHE[key] = siblings
    return siblings


def invariant_origins(env: str, origin: str) -> list[str]:
    """Every origin a job for ``origin`` may legitimately have touched.

    The subtree hash recorded by ``materialize_dports`` and the one
    checked by ``dsynth_build`` have to cover the same ground or the
    stale-compose guard compares two different questions. Both resolve
    the set through here rather than making each caller thread it, so
    they cannot drift apart. Cheap — the relation probe is cached.
    """
    return origin_set(origin, [patch_origin_for(env, origin)])


def _clean_port_workdir(env: str, origin: str) -> dict:
    """Best-effort ``make clean`` for ``<origin>``'s WRKDIR + cache
    invalidation. Used by :func:`reset_port` as the first stage —
    runs against the still-patched substrate so the in-tree Makefile
    (which the existing WRKDIR was authored against) is still
    present.

    Runs ``make clean`` against ``$DPORTS_COMPOSE_ROOT/<origin>``
    with ``WRKDIRPREFIX=/work/obj`` so the per-origin WRKDIR
    under ``/work/obj/<origin>/<version>/`` is removed along
    with everything the agent's ``dupe``/``genpatch``/``put_file``
    edits dropped into WRKSRC.

    ``NOCLEANDEPENDS`` — not ``NO_DEPENDS``, which does not reach this
    target — keeps that to *this* port. bsd.port.mk's ``clean`` pulls in
    ``limited-clean-depends``, which walks the dependency graph running
    ``make clean`` in each port it finds. We only ever asked for one
    WRKDIR, and the walk goes looking for dependencies the dev-env's
    package universe cannot satisfy anyway.

    Drops the in-process ``_WRKSRC_CACHE`` and ``_MATERIALIZE_STATE``
    entries for ``(env, origin)`` regardless of the make rc —
    once we've asked for the WRKDIR to go away, any cached path
    or content hash for it is stale by definition.
    """
    _WRKSRC_CACHE.pop((env, origin), None)
    _MATERIALIZE_STATE.pop((env, origin), None)
    cmd = (
        'set -e; '
        f'cd "$DPORTS_COMPOSE_ROOT/{origin}"; '
        f'make PORTSDIR="$DPORTS_COMPOSE_ROOT" '
        f'     WRKDIRPREFIX="{WRKDIRPREFIX}" '
        f'     NOCLEANDEPENDS=yes '
        f'     BATCH=yes clean'
    )
    p = _exec(env, "/bin/sh", "-c", cmd)
    if p.returncode != 0:
        return _exec_result(
            p.returncode, p.stdout, p.stderr,
            error=f"make clean failed for {origin}",
        )
    return {
        "ok": True,
        "origin": origin,
        "stdout_tail": (p.stdout or "")[-512:],
    }


#: Origins a ``dsynth_build`` has built since the env's last ``reset_port``,
#: per env (poly-jao2). The reset drops their packages and no one else's: an
#: origin the agent never built holds at most a package built from the
#: baseline, and dropping it would cost a rebuild for nothing. In-process,
#: like ``_MATERIALIZE_STATE``: the tools run in the runner's process.
_BUILT_ORIGINS: dict[str, set[str]] = {}


def _drop_built_packages(env: str, origins: Sequence[str]) -> dict:
    """Remove ``origins``' packages from the env's dsynth repository.

    ``dsynth_build`` leaves a package there built from the agent's tree, and
    after the reset dsynth would take it for the baseline's and skip the
    port (poly-jao2). Used by :func:`reset_port` between its ``make clean``
    and its compose, while the composed tree still names what was built.

    ``dropped`` lists the files removed. ``ok`` is False only when the
    script could not run — it exits 0 otherwise — and this never raises, so
    the compose after it still runs.
    """
    try:
        p = _exec(env, "/bin/sh", "-c", _DROP_PACKAGES_SH, "_",
                  DSYNTH_REPO_DIR, *origins)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "dropped": [], "error": str(exc)[:300]}
    dropped = [line.split(" ", 1)[-1]
               for line in (p.stdout or "").splitlines()
               if line.startswith("DROPPED=")]
    if p.returncode != 0:
        return {"ok": False, "dropped": dropped,
                "error": ((p.stderr or "") or (p.stdout or ""))[-300:]}
    return {"ok": True, "dropped": dropped}


# --------------------------------------------------------------------
# Per-bundle branches.
#
# Each bundle gets its own branch ``bundle/<bundle_id>``, so the env's base
# branch stays at upstream and no convert commits accumulate across bundles.
# A bundle's convert → retriage → patch chain reuses the branch; verify runs
# on a throwaway ``bundle/<id>-verify`` recut from base each time.
#
# The branch is checked out by ``create_job_worktree``, in a worktree of its
# own that is destroyed at job end. Nothing switches branches on a shared
# checkout any more, so there is no lifecycle to sequence and nothing to
# restore afterwards.
# --------------------------------------------------------------------

# Per-env cache of the resolved base branch (``master``/``main``).
# Reading it costs a subprocess per call and an env's base does not change
# during its lifetime, so caching is safe — but only successful reads go in.
# Caching a value derived from a failed read is what made the previous
# implementation return a wrong base for the whole process lifetime.
_BUNDLE_BASE_BRANCH_CACHE: dict[str, str] = {}


def _resolve_bundle_base_branch(env: str) -> str | None:
    """The branch new ``bundle/<id>`` branches are cut from, or None.

    Reads the branch actually checked out in ``PORTS_MAIN_DIR``. That is the
    right authority: dev-env clones that checkout with
    ``git clone --single-branch --branch <deltaports_branch>``, so its HEAD
    *is* the branch the env was built on, and nothing moves it afterwards —
    ``sync``'s ``reset --hard`` moves the branch pointer without detaching,
    and ``update`` fast-forwards.

    This used to read ``git symbolic-ref refs/remotes/origin/HEAD``, on the
    stated assumption that a mirror clone usually sets it. ``--single-branch``
    never sets it, so that read failed on every env and the ``|| echo master``
    fallback supplied the answer every time — correct only where the branch
    happened to be ``master``.

    Addresses ``PORTS_MAIN_DIR``, not ``PORTS_DIR``: the latter is the
    agent-facing symlink, which points into a job's worktree while one runs.

    Returns None when the branch cannot be determined — a failed command, no
    output, or a detached HEAD. Callers must refuse to build rather than
    guess; cutting a bundle branch from the wrong base is silent and
    poisons everything branched from it afterwards.
    """
    cached = _BUNDLE_BASE_BRANCH_CACHE.get(env)
    if cached:
        return cached
    p = _exec(
        env, "/bin/sh", "-c",
        f"git -C {shlex.quote(PORTS_MAIN_DIR)} rev-parse --abbrev-ref HEAD",
        cwd="/work",
    )
    base = (p.stdout or "").strip()
    # "HEAD" is what rev-parse prints for a detached checkout — a branch name
    # is required, since the worktree is created with `-b <new> <base>`.
    if p.returncode != 0 or not base or base == "HEAD":
        return None
    _BUNDLE_BASE_BRANCH_CACHE[env] = base
    return base


def _branch_name_for(bundle_id: str) -> str:
    """Branch naming convention: ``bundle/<bundle_id>``. Stripping
    the trailing ``.job`` extension if a job filename was passed by
    accident — bundle IDs themselves don't carry it but caller
    plumbing sometimes does."""
    name = bundle_id.strip()
    if name.endswith(".job"):
        name = name[:-len(".job")]
    return f"bundle/{name}"


# In-chroot layout. Deliberately literals rather than an import of
# ``dports_dev_env.layout``: this module drives dev-env through its CLI, not
# its internals (see the module docstring), and ``/work/DeltaPorts`` is already
# spelled out throughout. ``test_worker_layout_agrees_with_dev_env`` pins these
# against dev-env's constants so the two cannot drift apart silently.
PORTS_DIR = "/work/DeltaPorts"
PORTS_MAIN_DIR = "/work/ports-main"
FREEBSD_DIR = "/work/freebsd-ports"
LOCK_DIR = "/work/DPorts"
TOOL_BIN = "/work/polytropos/bin/dportsv3"

# dsynth's package repository in the env, and the script that drops a port's
# packages from it — copies of ``dports_dev_env.dsynth``'s, pinned by the same
# test. The script's comment there says what it does and why (poly-jao2).
DSYNTH_PACKAGES_DIR = "/work/dsynth/packages"
DSYNTH_REPO_DIR = f"{DSYNTH_PACKAGES_DIR}/All"
_DROP_PACKAGES_SH = """\
repo=$1
shift
for o in "$@"; do
    cd "$DPORTS_COMPOSE_ROOT/$o" 2>/dev/null || continue
    for f in "" $(make PORTSDIR="$DPORTS_COMPOSE_ROOT" -V FLAVORS); do
        name=$(make PORTSDIR="$DPORTS_COMPOSE_ROOT" ${f:+FLAVOR=$f} -V PKGNAME) \\
            || continue
        [ -n "$name" ] || continue
        for p in "$name.pkg" "$name.txz" "$name.tzst" "$name.tbz" "$name.tgz"; do
            [ -e "$repo/$p" ] || continue
            rm -f "$repo/$p" && echo "DROPPED=$o $p"
        done
    done
done
exit 0
"""


def _job_worktree_name(bundle_id: str, kind: str) -> str:
    """Directory name for a job's worktree: ``job-<kind>-<bundle_id>``.

    Lives directly under ``/work/`` beside the main checkout, so the symlink
    that ``PORTS_DIR`` is can point at it with a *relative* target. That
    matters: the link is followed both from inside the chroot and from the
    host's writable layer, and only a relative target resolves under both.
    """
    ident = bundle_id.strip().removesuffix(".job")
    safe = "".join(c if (c.isalnum() or c in "._-") else "_" for c in ident)
    return f"job-{kind}-{safe}"


def _point_ports_link(env: str, target: str) -> subprocess.CompletedProcess:
    """Point the env's ports-tree name at ``target`` (a sibling directory
    name under ``/work``).

    ``rm`` then ``ln`` rather than ``ln -sfn``/``ln -sfh``: the two spellings
    of "don't follow the existing link" differ between GNU and BSD, and this
    runs on DragonFly.
    """
    return _exec(
        env, "/bin/sh", "-c",
        f"rm -f {shlex.quote(PORTS_DIR)} && "
        f"ln -s {shlex.quote(target)} {shlex.quote(PORTS_DIR)}",
        cwd="/work",
    )


def create_job_worktree(env: str, bundle_id: str, kind: str = "patch") -> dict:
    """Give this job its own checkout of the ports tree.

    Replaces "check a branch out on the one shared tree": each job gets a
    linked worktree off the main checkout's object store, and ``PORTS_DIR`` is
    repointed at it. Every attempt in the job shares this one worktree, exactly
    as attempts share the tree today.

    ``kind="patch"`` reuses the bundle's branch, creating it off base the first
    time, so a bundle's convert->patch chain keeps its commits. ``kind="verify"``
    force-recuts from base: the verify gate replays the complete changes.diff on
    a clean base and must not inherit the agent's commits.

    Returns the standard result dict plus ``branch``, ``base``, ``worktree``
    (chroot path) and ``created``.
    """
    if not bundle_id:
        return {"ok": False, "error": "bundle_id is required"}
    if kind not in ("patch", "verify"):
        return {"ok": False, "error": f"unknown worktree kind: {kind}"}

    branch = (
        _branch_name_for(bundle_id) if kind == "patch"
        else _verify_branch_name_for(bundle_id)
    )
    base = _resolve_bundle_base_branch(env)
    if base is None:
        return {
            "ok": False,
            "error": (
                f"could not determine the base branch from "
                f"{PORTS_MAIN_DIR} in env {env!r} (detached HEAD, or the "
                f"checkout is unreadable). Refusing to guess: a bundle "
                f"branch cut from the wrong base is silent."
            ),
            "branch": branch,
        }
    name = _job_worktree_name(bundle_id, kind)
    worktree = f"/work/{name}"
    q_wt, q_branch, q_base = shlex.quote(worktree), shlex.quote(branch), shlex.quote(base)
    git = f"git -C {shlex.quote(PORTS_MAIN_DIR)}"

    # Clear any leftover from a job that died before teardown; a stale worktree
    # would otherwise make `worktree add` fail on an occupied path.
    _exec(env, "/bin/sh", "-c",
          f"{git} worktree remove --force {q_wt} >/dev/null 2>&1; "
          f"rm -rf {q_wt}; {git} worktree prune",
          cwd="/work")

    if kind == "verify":
        add = f"{git} worktree add --force -B {q_branch} {q_wt} {q_base}"
    else:
        # -B would discard the bundle branch's existing commits.
        add = (
            f"if {git} rev-parse --verify --quiet refs/heads/{q_branch} >/dev/null; then "
            f"{git} worktree add --force {q_wt} {q_branch}; else "
            f"{git} worktree add --force -b {q_branch} {q_wt} {q_base}; fi"
        )
    add_p = _exec(env, "/bin/sh", "-c", add, cwd="/work")
    if add_p.returncode != 0:
        return _exec_result(
            add_p.returncode, add_p.stdout, add_p.stderr,
            error=f"worktree add for {branch} failed",
            branch=branch, base=base, worktree=worktree,
        )

    link_p = _point_ports_link(env, name)
    if link_p.returncode != 0:
        return _exec_result(
            link_p.returncode, link_p.stdout, link_p.stderr,
            error=f"could not point {PORTS_DIR} at {name}",
            branch=branch, base=base, worktree=worktree,
        )
    return {
        "ok": True, "branch": branch, "base": base,
        "worktree": worktree, "created": True,
    }


def sweep_job_worktrees(env: str, keep: tuple[str, ...] = ()) -> dict:
    """Remove every per-job worktree in the env except those named in ``keep``.

    Crash recovery (B3). A job that dies between ``create_job_worktree`` and
    ``destroy_job_worktree`` leaves its tree behind; nothing else reclaims it,
    because the next job for a *different* bundle gets a different directory.

    Works on directory NAMES, not bundle ids. ``_job_worktree_name`` sanitizes
    the id (any character outside ``[A-Za-z0-9._-]`` becomes ``_``), so the
    mapping is lossy and a swept name cannot be turned back into the bundle it
    came from. ``destroy_job_worktree`` is therefore the wrong tool here.

    The ports link is restored to the main checkout first: it may be pointing
    at one of the directories about to be removed.

    Safe to call when nothing is stale — it is a no-op that still prunes the
    worktree admin entries of directories that vanished.
    """
    link_p = _point_ports_link(env, PORTS_MAIN_DIR.rpartition("/")[2])
    if link_p.returncode != 0:
        return _exec_result(
            link_p.returncode, link_p.stdout, link_p.stderr,
            error=f"could not restore {PORTS_DIR} before sweeping",
            removed=[], kept=list(keep),
        )

    git = f"git -C {shlex.quote(PORTS_MAIN_DIR)}"
    keep_list = " ".join(shlex.quote(k) for k in keep)
    # The `case` re-checks the job- prefix the glob already implies: this
    # loop runs rm -rf, and a guard that cannot fire is cheaper than the
    # one time the glob is edited into something broader.
    script = f"""
set -u
cd /work || exit 1
{git} worktree prune
for d in job-*; do
    [ -d "$d" ] || continue
    case "$d" in job-*) ;; *) continue ;; esac
    for k in {keep_list or "''"}; do
        [ "$d" = "$k" ] && continue 2
    done
    {git} worktree remove --force "/work/$d" >/dev/null 2>&1
    rm -rf "/work/$d"
    printf 'removed %s\n' "$d"
done
{git} worktree prune
"""
    p = _exec(env, "/bin/sh", "-c", script, cwd="/work")
    removed = [
        line.split(" ", 1)[1]
        for line in (p.stdout or "").splitlines()
        if line.startswith("removed ")
    ]
    return _exec_result(
        p.returncode, p.stdout, p.stderr,
        removed=removed, kept=list(keep),
    )


def destroy_job_worktree(
    env: str, bundle_id: str, kind: str = "patch", *,
    drop_branch: bool = False, drop_branch_if_unused: bool = False,
) -> dict:
    """Throw the job's worktree away.

    The point of B1: there is no tree to scrub afterwards, because the tree
    the job dirtied does not outlive it. ``PORTS_DIR`` goes back to the main
    checkout first, so nothing is left addressing a directory being removed.

    ``drop_branch`` also deletes the branch — right for the throwaway verify
    branch, wrong for a bundle branch whose commits a later job still wants.

    ``drop_branch_if_unused`` deletes it only when it carries no commits of
    its own (``rev-list --count <base>..<branch> == 0``). That keeps B1's
    convert->patch chain intact — a branch with commits is never touched —
    while stopping an empty one from surviving to be reused later, still
    pinned at the base it was cut from. A reused stale branch makes
    ``git diff <base>`` report every file the base gained since as a
    reversion (poly-et4: a libunwind re-run produced a diff reverting four
    merged PRs and the gcc12 default). Measured in env 2026Q3: 70 bundle
    branches, none with a single commit, 53 of them stale.
    """
    if not bundle_id:
        return {"ok": False, "error": "bundle_id is required"}
    if kind not in ("patch", "verify"):
        return {"ok": False, "error": f"unknown worktree kind: {kind}"}

    branch = (
        _branch_name_for(bundle_id) if kind == "patch"
        else _verify_branch_name_for(bundle_id)
    )
    name = _job_worktree_name(bundle_id, kind)
    worktree = f"/work/{name}"
    q_wt, q_branch = shlex.quote(worktree), shlex.quote(branch)
    git = f"git -C {shlex.quote(PORTS_MAIN_DIR)}"

    link_p = _point_ports_link(env, PORTS_MAIN_DIR.rpartition("/")[2])
    if link_p.returncode != 0:
        return _exec_result(
            link_p.returncode, link_p.stdout, link_p.stderr,
            error=f"could not restore {PORTS_DIR}",
            branch=branch, worktree=worktree,
        )

    cmd = f"{git} worktree remove --force {q_wt}; rm -rf {q_wt}; {git} worktree prune"
    if drop_branch:
        cmd += f"; {git} branch -D {q_branch} >/dev/null 2>&1 || true"
    elif drop_branch_if_unused:
        # Only when it carries nothing of its own. rev-list is the whole
        # test: 0 means every commit on it is already in base, so deleting
        # it cannot lose work. A non-zero count leaves it alone, which is
        # what keeps the convert->patch chain working.
        base = _resolve_bundle_base_branch(env)
        if base is not None:
            q_base = shlex.quote(base)
            cmd += (
                f"; n=$({git} rev-list --count {q_base}..{q_branch} 2>/dev/null || echo -1); "
                f'if [ "$n" = "0" ]; then '
                # -d, not -D: we have already established the branch is
                # fully merged into base, and -d makes git enforce that
                # independently. If the rev-list reasoning above is ever
                # wrong, git refuses rather than destroying commits.
                f"{git} branch -d {q_branch} >/dev/null 2>&1 && "
                f"echo __POLY_BRANCH_DROPPED__; "
                f'else echo "__POLY_BRANCH_KEPT__ n=$n"; fi'
            )
    rm_p = _exec(env, "/bin/sh", "-c", cmd, cwd="/work")
    # drop_branch reports intent, as it always has. The conditional path
    # reports what actually happened, via a token git itself would never
    # print — the branch delete can legitimately not fire.
    dropped = drop_branch or ("__POLY_BRANCH_DROPPED__" in (rm_p.stdout or ""))
    return _exec_result(
        rm_p.returncode, rm_p.stdout, rm_p.stderr,
        branch=branch, worktree=worktree, dropped_branch=dropped,
    )


def _verify_branch_name_for(bundle_id: str) -> str:
    """Throwaway branch name verify-fix runs on: ``bundle/<id>-verify``.

    Distinct from the patch/convert ``bundle/<id>`` branch so verify
    can't collide with (or inherit commits from) the agent's working
    branch. Verify recreates this from base every run — changes.diff
    is the complete canonical artifact, so no prior commits are
    needed."""
    return _branch_name_for(bundle_id) + "-verify"


def commit_port_changes(
    env: str, origin: str, message: str, paths: str | None = None,
    *, also: Sequence[str] = (),
) -> dict:
    """Commit working-tree changes under ``ports/<origin>/`` (or a
    narrower ``paths`` subpath) to the env's git, so the next job's
    preflight sees a clean HEAD.

    Used for the triage-bootstrap → patch handoff: triage's ``put_file``
    landing of ``overlay.dops`` produces an untracked file in the env's
    writable layer; without this commit the patch job hits
    ``patch_preflight_dirty`` and dies. Pass ``paths`` (e.g.
    ``ports/<origin>/overlay.dops``) to commit ONLY that path — the
    caller is responsible for having verified nothing else under the
    port should be swept in. Defaults to the whole ``ports/<origin>/``
    subtree.

    ``also`` adds further origins — pass the port's ``patch_origin`` so
    a bootstrapped master overlay is committed too (poly-lt5q).
    Otherwise it stays untracked into the patch job, which then trips
    ``patch_preflight_dirty`` once :func:`assert_port_clean` can see it.
    Ignored when an explicit ``paths`` is given: that form exists to
    commit exactly one path and nothing else.

    No-op when the target is already clean (no diff, no untracked). The
    commit author is set to a dportsv3-managed identity so
    operator-authored commits stay distinguishable.

    Returns the standard worker result dict. ``committed: bool``
    distinguishes "committed N files" from "nothing to commit".
    """
    if paths:
        rels = [paths]
    else:
        rels = [f"ports/{o}" for o in origin_set(origin, also)]
    rel = " ".join(rels)
    pathspec = " ".join(shlex.quote(r) for r in rels)
    # `git add -A` picks up tracked-modified, deleted, AND untracked
    # files. `git diff --cached --quiet` returns non-zero when the
    # index has staged changes — that's our signal to commit.
    # `git -c user.name=... -c user.email=... commit` keeps the
    # config local to this invocation so we don't mutate the env's
    # git config.
    safe_msg = message.replace("'", "'\\''")
    cmd = (
        f"cd /work/DeltaPorts && "
        f"git add -A -- {pathspec} && "
        f"if git diff --cached --quiet -- {pathspec}; then "
        f"  echo 'nothing-to-commit'; "
        f"else "
        f"  git -c user.name=dportsv3-runner "
        f"      -c user.email=runner@dportsv3 "
        f"      commit -m '{safe_msg}' -- {pathspec}; "
        f"fi"
    )
    p = _exec(env, "/bin/sh", "-c", cmd, cwd="/work/DeltaPorts")
    out = (p.stdout or "")
    err = (p.stderr or "")
    if p.returncode != 0:
        return _exec_result(
            p.returncode, out, err,
            error=f"commit_port_changes failed for {rel}",
        )
    committed = "nothing-to-commit" not in out
    return {
        "ok": True,
        "origin": origin,
        "committed": committed,
        "paths_changed": list(rels) if committed else [],
        "stdout_tail": out[-1024:],
    }


def validate_dops(env: str, origin: str) -> dict:
    """Run ``dportsv3 dsl check`` against the port's overlay.dops.

    Used by the convert agent to validate its rewrite *before*
    emitting the Conversion Proof. Cheap — parse + semantic check
    via dportsv3.engine.api, no compose, no filesystem materialize.

    Returns ``ok=True`` only when the dsl check exits 0 (no
    diagnostics). On failure, the diagnostics (stderr) carry the
    line/column/code so the agent can fix and retry.

    The full compose-side check still runs in
    ``_verify_conversion`` after the agent finishes — this is the
    cheap inner-loop validation, not a replacement.

    Invokes the wrapper via the ``POLYTROPOS_ROOT`` env var that
    dev-env's ``build_env_dict`` sets inside the chroot — it isn't on
    the chroot's PATH. The overlay it checks is addressed via
    ``DELTAPORTS_ROOT``: two different trees since the repository
    split, and the wrapper is not in the ports one.
    """
    cmd = (
        '"$POLYTROPOS_ROOT/bin/dportsv3" dsl check '
        '"$DELTAPORTS_ROOT/ports/$1/overlay.dops"'
    )
    p = _exec(env, "/bin/sh", "-c", cmd, "_", origin)
    return _exec_result(
        p.returncode, p.stdout, p.stderr,
        origin=origin,
        dops_path=f"$DELTAPORTS_ROOT/ports/{origin}/overlay.dops",
    )


_DOPS_QUICKREF_PATH = Path(__file__).resolve().parent / "dops_quickref.md"


def dops_reference(env: str) -> dict:
    """Return the on-demand dops quick-reference.

    Co-located with the agent module but NOT inside the playbooks
    directory, so the playbook selector doesn't ship it in every payload. Call once
    per patch attempt at most, when the agent needs syntax the overlay and
    the playbooks do not show.

    The full normative grammar lives at ``docs/dsl-v0.md`` — this
    file is the minimal subset patch agents need most often. The
    ``env`` argument is unused (tool signature parity); the content
    is identical across envs.
    """
    try:
        text = _DOPS_QUICKREF_PATH.read_text(encoding="utf-8")
    except OSError as exc:
        return {
            "ok": False,
            "error": f"failed to read dops quick-reference: {exc}",
            "path": str(_DOPS_QUICKREF_PATH),
        }
    return {
        "ok": True,
        "content": text,
        "encoding": "text",
        "size": len(text),
        "source": "dops_quickref.md (co-located; full grammar: docs/dsl-v0.md)",
    }


def _extracted_wrksrc(env: str, origin: str) -> tuple[str, str]:
    """``(WRKDIR, WRKSRC)`` if the distfile is really unpacked, else ``("", "")``.

    Asked only after a non-zero ``make extract``, to tell "nothing was
    unpacked" apart from "unpacked, and then a later step failed". Both
    paths come from ``make -V`` rather than being derived from each other:
    WRKSRC is not always a direct child of WRKDIR.

    Emptiness is checked on disk, not inferred. A port whose do-extract
    fails outright still leaves WRKDIR behind, so the existence of the
    directory proves nothing; its contents do.
    """
    cmd = (
        f'cd "$DPORTS_COMPOSE_ROOT/{origin}"; '
        f'set -- $(make PORTSDIR="$DPORTS_COMPOSE_ROOT" '
        f'              WRKDIRPREFIX="{WRKDIRPREFIX}" '
        f'              {PACKAGE_BUILDING} '
        f'              BATCH=yes -V WRKDIR -V WRKSRC 2>/dev/null); '
        f'[ $# -eq 2 ] || exit 1; '
        f'[ -d "$2" ] || exit 1; '
        f'[ -n "$(ls -A "$2" 2>/dev/null)" ] || exit 1; '
        f'printf "%s\n%s\n" "$1" "$2"'
    )
    r = _exec(env, "/bin/sh", "-c", cmd)
    if r.returncode != 0:
        return "", ""
    lines = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    return (lines[0], lines[1]) if len(lines) == 2 else ("", "")


def make_extract(env: str, origin: str) -> dict:
    """Run ``make extract`` against the **compose root** —
    ``$DPORTS_COMPOSE_ROOT`` (= ``/work/artifacts/compose/<target>``).

    Critically not the lock root at ``/work/DPorts/``. The lock root is
    the last-known-good DPorts checkout (what DeltaPorts STATUS tracks
    as ``Last success``); ``materialize_dports`` does NOT update it.
    Building against it would silently use stale Makefile + distinfo
    and produce a WRKSRC pointing at the wrong version. The compose
    root is what dsynth builds and what extract must target.

    Returns ``wrkdir`` + ``wrksrc`` from ``make -V``. ``WRKDIRPREFIX``
    is redirected to ``/work/obj`` (the writable overlay) because
    bsd.port.mk's default (``/usr/obj/dports``) is read-only, and
    ``NO_DEPENDS`` and ``PACKAGE_BUILDING`` are both set because the
    dev-env's package universe does not match the tree. They clear
    different walls — ``PACKAGE_BUILDING`` stops the framework IGNOREing
    the port over an installed version, ``NO_DEPENDS`` stops the targets
    that survive from recursing into a read-only /usr/local. See the
    constants for the full reasoning.

    ``$DPORTS_COMPOSE_ROOT`` is set in the dev-env's chroot environment
    (see ``build_env_dict`` in tools/dev-env helpers); we expand it in
    the child shell rather than threading the target through every
    caller.
    """
    extract_cmd = (
        'set -e; '
        f'cd "$DPORTS_COMPOSE_ROOT/{origin}"; '
        f'make PORTSDIR="$DPORTS_COMPOSE_ROOT" '
        f'     WRKDIRPREFIX="{WRKDIRPREFIX}" '
        f'     {NO_DEPENDS} '
        f'     {PACKAGE_BUILDING} '
        f'     BATCH=yes extract'
    )
    p = _exec(env, "/bin/sh", "-c", extract_cmd)
    if p.returncode != 0:
        # Distinguish "this port is unbuildable in this environment"
        # from "extract went wrong". bsd.port.mk sets IGNORE when a
        # precondition fails (an unsupported ${X}_DEFAULT, a missing
        # dependency it refuses to guess at) and then stops. No amount
        # of work on the port's patches changes that, and an agent that
        # keeps going will improvise around a wall it cannot see.
        # `make -V IGNORE` is the framework's own answer, so ask it
        # rather than pattern-matching the error text.
        # PACKAGE_BUILDING has to be set here too. It changes how
        # bsd.default-versions.mk resolves the *_DEFAULT knobs, and IGNORE
        # is derived from those — so a probe without it answers a question
        # about a different environment than the one that just failed, and
        # reports a wall the real command never hit.
        ignore_cmd = (
            f'cd "$DPORTS_COMPOSE_ROOT/{origin}"; '
            f'make PORTSDIR="$DPORTS_COMPOSE_ROOT" '
            f'     WRKDIRPREFIX="{WRKDIRPREFIX}" '
            f'     {PACKAGE_BUILDING} '
            f'     BATCH=yes -V IGNORE'
        )
        ig = _exec(env, "/bin/sh", "-c", ignore_cmd)
        reason = ig.stdout.strip() if ig.returncode == 0 else ""
        if reason:
            return _exec_result(
                p.returncode, p.stdout, p.stderr,
                origin=origin, wrkdir="", wrksrc="",
                blocking=True,
                ignore_reason=reason,
                summary=(
                    f"{origin} is IGNOREd by the ports framework in this "
                    f"environment: {reason}. This is an environment "
                    f"problem, not a defect in the port's patches — the "
                    f"source cannot be extracted, so the patch cannot be "
                    f"regenerated. Stop and report it."
                ),
            )
        # Not IGNOREd, so the extract itself broke. We skip
        # extract-depends (see NO_DEPENDS above), which for the handful
        # of ports that need a real unarchiver means do-extract runs
        # without it and fails looking like a corrupt distfile. Name the
        # dependency we skipped so it reads as what it is.
        deps_cmd = (
            f'cd "$DPORTS_COMPOSE_ROOT/{origin}"; '
            f'make PORTSDIR="$DPORTS_COMPOSE_ROOT" '
            f'     WRKDIRPREFIX="{WRKDIRPREFIX}" '
            f'     {PACKAGE_BUILDING} '
            f'     BATCH=yes -V EXTRACT_DEPENDS'
        )
        ed = _exec(env, "/bin/sh", "-c", deps_cmd)
        declared = ed.stdout.strip() if ed.returncode == 0 else ""
        # The source may be on disk anyway. `post-extract` runs after
        # do-extract has unpacked the distfile, and a port whose
        # post-extract copies files out of an EXTRACT_DEPENDS package
        # fails there with a complete, usable WRKSRC already written.
        # glib20 is the measured case: fetch, checksum and extract all
        # succeed, then post-extract dies copying pkgconfig out of
        # gobject-introspection@bootstrap. The agent only needs the
        # source — it re-cuts patches, it does not build — so reporting
        # a failure here sends it away from work it could do.
        salvaged_dir, salvaged = _extracted_wrksrc(env, origin)
        if salvaged:
            _WRKSRC_CACHE[(env, origin)] = salvaged
            return _exec_result(
                0, p.stdout, p.stderr,
                origin=origin, wrkdir=salvaged_dir, wrksrc=salvaged,
                extract_depends=declared,
                post_extract_failed=True,
                summary=(
                    f"`make extract` unpacked {origin} and then failed in a "
                    f"later step; WRKSRC is present and usable at {salvaged}. "
                    + (
                        f"The port declares EXTRACT_DEPENDS={declared}, which "
                        f"the dev-env cannot install, and that is the likely "
                        f"cause. "
                        if declared else ""
                    )
                    + "Proceed with dupe/genpatch against WRKSRC; do not "
                      "treat this as a distfile problem."
                ),
            )
        if declared:
            return _exec_result(
                p.returncode, p.stdout, p.stderr,
                origin=origin, wrkdir="", wrksrc="",
                extract_depends=declared,
                summary=(
                    f"`make extract` FAILED for {origin}, which declares "
                    f"EXTRACT_DEPENDS={declared}. Those are not installed "
                    f"— the dev-env cannot install tree-matched packages "
                    f"— so if the failure is a missing extract tool it is "
                    f"an environment problem, not a defect in the port's "
                    f"patches. Check stdout_tail/stderr_tail before "
                    f"treating this as a distfile or checksum problem."
                ),
            )
        return _exec_result(p.returncode, p.stdout, p.stderr,
                            origin=origin, wrkdir="", wrksrc="")
    # Same PACKAGE_BUILDING as the extract above. The measured values are
    # identical either way, but a variable query has to describe the same
    # environment as the command it describes — otherwise the agent can
    # unpack to one path and go looking in another.
    query_cmd = (
        'set -e; '
        f'cd "$DPORTS_COMPOSE_ROOT/{origin}"; '
        f'make PORTSDIR="$DPORTS_COMPOSE_ROOT" '
        f'     WRKDIRPREFIX="{WRKDIRPREFIX}" '
        f'     {PACKAGE_BUILDING} '
        f'     BATCH=yes -V WRKDIR -V WRKSRC'
    )
    q = _exec(env, "/bin/sh", "-c", query_cmd)
    if q.returncode != 0:
        return _exec_result(q.returncode, q.stdout, q.stderr,
                            origin=origin, wrkdir="", wrksrc="",
                            extract_step="query-wrkdir")
    lines = [line.strip() for line in q.stdout.splitlines() if line.strip()]
    wrkdir = lines[0] if len(lines) > 0 else ""
    wrksrc = lines[1] if len(lines) > 1 else ""
    # Cache WRKSRC so genpatch() can invoke the script from the
    # right cwd with a WRKSRC-relative arg (producing clean
    # patch-<rel> filenames).
    if wrksrc:
        _WRKSRC_CACHE[(env, origin)] = wrksrc
    summary = (
        f"Extracted {origin} from the compose root. "
        f"wrksrc={wrksrc} — use this exact path. "
        f"Do NOT look under /work/DPorts/{origin}/ (that's the lock "
        f"root, last-known-good versions, NOT the just-extracted source)."
        if wrksrc else
        f"Extracted {origin}, but wrkdir/wrksrc query returned empty."
    )
    return _exec_result(0, p.stdout, p.stderr,
                        origin=origin, wrkdir=wrkdir, wrksrc=wrksrc,
                        summary=summary)


def make_patch(env: str, origin: str) -> dict:
    """Run ``make patch`` against the **compose root** — the
    ``do-patch`` phase that ``make_extract`` deliberately does NOT run.

    ``make_extract`` only unpacks the distfile; WRKSRC is pristine
    upstream afterward. ``do-patch`` is what applies ``files/patch-*``
    (the FreeBSD framework patches) and then the port's
    ``dragonfly/*`` patches, in that order, leaving WRKSRC in the
    actual state dsynth builds from.

    Call this AFTER ``materialize_dports(origin)`` + ``make_extract(
    origin)`` and BEFORE ``dupe``/``genpatch`` when you are authoring a
    new ``dragonfly/`` patch that must sit on top of ``files/``
    modifications: ``dupe`` snapshots the file's post-``do-patch``
    state, so ``genpatch``'s baseline matches what ``do-patch`` will
    see at build time. Without it, ``dupe`` would snapshot pristine
    upstream and the generated hunk's context would not match the
    build-time tree, rejecting at ``dsynth_build``.

    Same target/env model as ``make_extract``: compose root,
    ``WRKDIRPREFIX=/work/obj``, ``NO_DEPENDS``, ``PACKAGE_BUILDING``.
    On failure the per-patch reject
    (``Hunk #N ... FAILED``) is in stdout/stderr — surfaced in the
    tails so the caller can see WHICH patch rejected without a
    separate log read. ``do-patch`` writes a ``.patch_done`` cookie
    and is a no-op on re-run; run it once per extract.
    """
    patch_cmd = (
        'set -e; '
        f'cd "$DPORTS_COMPOSE_ROOT/{origin}"; '
        f'make PORTSDIR="$DPORTS_COMPOSE_ROOT" '
        f'     WRKDIRPREFIX="{WRKDIRPREFIX}" '
        f'     {NO_DEPENDS} '
        f'     {PACKAGE_BUILDING} '
        f'     BATCH=yes patch'
    )
    p = _exec(env, "/bin/sh", "-c", patch_cmd)
    if p.returncode != 0:
        return _exec_result(
            p.returncode, p.stdout, p.stderr, origin=origin,
            summary=(
                f"`make patch` FAILED for {origin}. A framework "
                f"(files/patch-*) or dragonfly/* patch rejected — see "
                f"stdout_tail/stderr_tail for the `Hunk #N ... FAILED` "
                f"line identifying which patch. WRKSRC is now "
                f"half-patched; do NOT dupe/genpatch against it."
            ),
        )
    return _exec_result(
        0, p.stdout, p.stderr, origin=origin,
        summary=(
            f"Patched {origin}: applied files/patch-* then dragonfly/* "
            f"into WRKSRC. WRKSRC now matches the build-time tree — "
            f"safe to dupe/edit/genpatch a new dragonfly patch on top."
        ),
    )


def dupe(env: str, path: str) -> dict:
    """Run ``dupe PATH`` inside the chroot (clones source file with .orig backup).

    Returns a result dict; LLM inspects ``ok``.
    """
    p = _exec(env, "dupe", path)
    return _exec_result(p.returncode, p.stdout, p.stderr, path=path)


def genpatch(env: str, path: str) -> dict:
    """Run ``genpatch PATH`` inside the chroot.

    The wrapped script (`ports-mgmt/genpatch`) has two requirements
    we now satisfy explicitly:

    1. It checks `realpath /usr/obj/dports` to compute its strip-prefix
       unless `$WORKTREE` is set. Our extract uses `WRKDIRPREFIX=
       /work/obj` because the DragonFly default is read-only, so the
       fallback fails — we always set `WORKTREE=/work/obj`.
    2. It encodes its `$1` arg verbatim into the patch filename
       (`s|/|_|g` etc.). To get the canonical `dragonfly/patch-<rel>`
       naming, the caller must `cd <WRKSRC>` and pass a WRKSRC-relative
       arg. The wrapper does this when `_WRKSRC_CACHE` has a wrksrc
       entry whose prefix `path` starts with.

    Two staging conventions, depending on cache state:

    - Cache hit: patch lands in WRKSRC with a clean WRKSRC-relative
      encoded name.
    - install_patches flow (cache miss): patch lands in
      `/work/genpatch-out/` with a full-path-encoded filename.
      `install_patches` copies from there into the port's
      `dragonfly/` subtree by basename, so the encoded filename is
      irrelevant — only the location matters.

    Returns ``patch_path`` / ``patch_basename`` on cache-hit so
    callers can locate the file without re-deriving the encoding.
    """
    import shlex  # noqa: PLC0415

    # Find the (env, origin) whose cached WRKSRC contains `path`.
    # Multiple ports can be cached for one env; we match on prefix.
    matched_wrksrc: str | None = None
    matched_origin: str | None = None
    for (cached_env, cached_origin), cached_wrksrc in _WRKSRC_CACHE.items():
        if cached_env != env:
            continue
        ws = cached_wrksrc.rstrip("/")
        if path == ws or path.startswith(ws + "/"):
            matched_wrksrc = ws
            matched_origin = cached_origin
            break

    patch_basename: str | None = None
    patch_path: str | None = None
    paths = env_paths(env)
    genpatch_out = paths.writable / "work" / "genpatch-out"

    if matched_wrksrc is not None:
        # Cache hit — resolve the file's path relative to WRKSRC.
        relpath = (
            "" if path == matched_wrksrc
            else path[len(matched_wrksrc) + 1:]
        )
        if not relpath:
            # Caller passed the WRKSRC root itself, not a file under
            # it. genpatch can't operate on a directory.
            return _exec_result(
                1, "", f"path {path!r} is the WRKSRC root, not a file",
                error="genpatch expects a file path under WRKSRC",
                path=path,
            )
        patch_basename = (
            "patch-" + relpath.replace("_", "__").replace("/", "_")
        )
        patch_path = f"{matched_wrksrc}/{patch_basename}"
        cmd = (
            f'cd {shlex.quote(matched_wrksrc)} && '
            f'WORKTREE={shlex.quote(WRKDIRPREFIX)} '
            f'genpatch {shlex.quote(relpath)}'
        )
    else:
        # Cache miss — legacy install_patches staging. `mkdir -p` is
        # cheap and guards against a wiped /work/genpatch-out.
        cmd = (
            'mkdir -p /work/genpatch-out && '
            'cd /work/genpatch-out && '
            f'WORKTREE={shlex.quote(WRKDIRPREFIX)} '
            f'genpatch {shlex.quote(path)}'
        )

    p = _exec(env, "/bin/sh", "-c", cmd)

    # The cache-hit path leaves the patch in WRKSRC, and install_patches
    # only ever reads genpatch-out — so on every attempt after the first
    # make_extract in this process, the sanctioned dupe -> genpatch ->
    # install_patches route dead-ended and the agent was left
    # hand-authoring the diff (poly-dq5, measured on devel/libunwind).
    # Copy it across so there is one place to install from, while
    # keeping the WRKSRC copy and its canonical name.
    if p.returncode == 0 and patch_path is not None and patch_basename is not None:
        try:
            src = _resolve_chroot_path(paths, patch_path)
            if src.is_file():
                genpatch_out.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, genpatch_out / patch_basename)
        except Exception:  # noqa: BLE001 — staging is best-effort
            pass

    # List both staging dirs for diagnostic completeness — operators
    # debugging a cache-miss case may be looking at the legacy dir
    # while we expected the wrksrc one (or vice versa).
    patches: list[str] = []
    if genpatch_out.is_dir():
        for f in sorted(genpatch_out.iterdir()):
            if f.is_file() and f.name.startswith("patch-"):
                patches.append(f.name)

    return _exec_result(
        p.returncode, p.stdout, p.stderr,
        path=path,
        wrksrc=matched_wrksrc,
        origin=matched_origin,
        patch_path=patch_path,
        patch_basename=patch_basename,
        output_dir=str(genpatch_out),
        patches=patches,
    )


def _overlay_plan_for(env: str, port_origin: str):
    """The port's plan, or None when overlay.dops cannot be read or does not
    plan. Callers check that the file exists first.

    Hoisted out of the per-file loop: install_patches may carry ten
    patches, and re-planning an 86-op overlay once per file is ten full
    lex/parse/analyze passes for one answer.
    """
    from dportsv3.engine.api import build_plan  # noqa: PLC0415

    try:
        overlay = (
            env_paths(env).deltaports / "ports" / port_origin / "overlay.dops"
        )
        planned = build_plan(overlay.read_text(), overlay)
    except Exception:  # noqa: BLE001 -- e.g. a non-UTF-8 overlay
        return None
    if not planned.ok or planned.plan is None:
        return None
    return planned.plan


def _patched_path(path: Path) -> str | None:
    """The one file a unified diff changes (its single '+++ ' path), else None.

    genpatch names its output after that path, so a re-cut and the patch
    it replaces share it even when their names differ; a diff of several
    files never matches.
    """
    try:
        found = re.findall(r"^\+\+\+ (\S+)",
                           path.read_text(errors="replace"), re.M)
    except OSError:
        return None
    return found[0] if len(found) == 1 else None


def _payload_destination(plan, target: str, filename: str,
                         port_dir: Path, patched: str | None
                         ) -> tuple[str, str, str]:
    """Where install_patches writes ``filename`` for ``target``: (rel, kind, dst).

    ``rel`` is relative to the port dir; ``dst`` is the composed
    destination the file fills, which a line's own copy keeps. ``kind`` is
    one of:

    - "existing": what fills dragonfly/<filename> last on this line is a
      file.materialize reading a file under dragonfly/, or the dragonfly/
      folder itself (poly-u9n4); the path is that file. When nothing fills
      that name: the one dragonfly/patch-* destination on the line whose
      file changes the same single path (the header key; none or several,
      no match). The destination is the key, not the layout: pkg keeps
      four libpkg patches flat under @any and one scoped per line.
    - "new": nothing on this line fills it. The flat name; install_patches
      decides the lane, because it depends on whether the port had an
      overlay when the job started (poly-7pwa.27).
    - "unsafe": the winner does not read a file under dragonfly/: a
      file.copy (it reads the composed port, not the payload), or a source
      that is absolute, contains "..", or lies outside dragonfly/. Never
      followed.

    WHY dragonfly/ AND NOT THE ENGINE'S RULE. apply accepts any relative
    source inside the port dir; that is a rule for reading. install_patches
    writes. The op "file materialize overlay.dops -> dragonfly/patch-x"
    plans and applies, and with the engine's rule install_patches would
    write the re-cut over overlay.dops.
    """
    from pathlib import PurePosixPath

    def payload_file(op) -> str | None:
        src = _src_of(op)
        if src is None:
            return None
        parts = PurePosixPath(src).parts
        if (len(parts) < 2 or parts[0] != "dragonfly"
                or ".." in parts):
            return None
        return src

    winners = _line_payload(plan, target, port_dir)
    wanted = f"dragonfly/{filename}"
    op = winners.get(wanted)
    if op is None and patched:
        same = [(src, dst) for dst, w in winners.items()
                if dst.startswith("dragonfly/patch-")
                and (src := payload_file(w)) is not None
                and _patched_path(port_dir / src) == patched]
        if len(same) == 1:
            return same[0][0], "existing", same[0][1]
    if op is None:
        return wanted, "new", wanted
    src = payload_file(op)
    if src is None:
        return wanted, "unsafe", wanted
    return src, "existing", wanted


#: The ops that read a payload file from the overlay dir, and the key.
_PAYLOAD_READERS = {"file.materialize": "src", "patch.apply": "path"}


def _readers_elsewhere(plan, target: str, src: str) -> list:
    """The readers of ``src`` that do not run only on ``target``.

    That is an @any op, or another line's: a comma list expands to one op
    per line, so ``target @2026Q3,@main`` counts as @2026Q3's too. Writing
    such a file changes a build line nothing here built (poly-7pwa.27).
    A file materialize reads its ``src``, a patch apply its ``path``.

    And the dragonfly/ folder, which installs a file no op reads
    (poly-u9n4): ``dragonfly/<x>`` is read by every line, an ``@any``
    reader, and ``dragonfly/@<line>/<x>`` by that line. Those come back as
    ``FolderInstall`` rows, which carry ``target`` as an op does.
    """
    import posixpath

    from dportsv3.engine.models import FolderInstall  # noqa: PLC0415
    from dportsv3.engine.payload import (  # noqa: PLC0415
        explicit_reads, folder_destination, folder_scope,
    )

    src = posixpath.normpath(src)
    readers: list = [
        op for op in plan.ops
        if op.target != target and op.kind in _PAYLOAD_READERS
        and posixpath.normpath(
            str(op.payload.get(_PAYLOAD_READERS[op.kind]) or "")) == src
    ]
    scope = folder_scope(src)
    if scope not in (None, target) and src not in explicit_reads(plan.ops):
        readers.append(FolderInstall(src, folder_destination(src), scope))
    return readers


def _src_of(step) -> str | None:
    """The payload file an op or folder install reads, or None (a file copy)."""
    import posixpath

    from dportsv3.engine.models import FolderInstall  # noqa: PLC0415

    if isinstance(step, FolderInstall):
        return step.src
    if step.kind != "file.materialize":
        return None
    return posixpath.normpath(str(step.payload.get("src") or ""))


def _line_payload(plan, target: str, port_dir: Path, *,
                  files: set[str] | None = None) -> dict:
    """What ``target`` installs at each destination: the last op or folder
    file to fill it, in apply order (engine.payload).

    ``files`` stands in for the port's ``dragonfly/`` listing, for a
    caller asking about a file it has not written yet.
    """
    import posixpath

    from dportsv3.engine.models import (  # noqa: PLC0415
        FolderInstall, order_ops_for_target,
    )
    from dportsv3.engine.payload import (  # noqa: PLC0415
        folder_installs, with_folder_installs,
    )

    winners: dict = {}
    for step in with_folder_installs(
            order_ops_for_target(plan.ops, target),
            folder_installs(port_dir, plan.ops, target, files=files)):
        if isinstance(step, FolderInstall):
            winners[step.dst] = step
        elif (step.kind in ("file.materialize", "file.copy")
              and step.target in ("@any", target)):
            winners[posixpath.normpath(
                str(step.payload.get("dst") or ""))] = step
    return winners


def _folder_delivers(plan, target: str, port_dir: Path, rel: str,
                     dst: str) -> bool:
    """Whether ``rel``, once written, is what ``target`` installs at ``dst``
    with no op of its own: the folder installs it there, and no later op
    on the line fills ``dst`` from another file.
    """
    import posixpath

    from dportsv3.engine.payload import payload_files  # noqa: PLC0415

    rel = posixpath.normpath(rel)
    files = {*payload_files(port_dir), rel}
    winner = _line_payload(plan, target, port_dir, files=files).get(dst)
    return winner is not None and _src_of(winner) == rel


def _read_on_another_line(plan, target: str, src: str) -> bool:
    """True when an op that does not run only on ``target`` reads ``src``."""
    return bool(_readers_elsewhere(plan, target, src))


def _committed_paths(env: str, rels: list[str]) -> set[str] | None:
    """Which of ``rels`` (relative to the DeltaPorts tree) the job started with.

    The job's tree is a worktree whose HEAD is where the job began; the
    agent's edits stay uncommitted until the job ends. So a path in HEAD
    existed before this job, and one that is not was written by it. None
    when git could not say: callers must then assume the safer answer.

    In the chroot, because host-side git cannot read a linked worktree
    (see _git_diff_with_untracked).
    """
    if not rels:
        return set()
    try:
        p = _exec(env, "git", "-C", PORTS_DIR, "ls-tree", "-r",
                  "--name-only", "HEAD", "--", *rels, cwd=PORTS_DIR)
    except Exception:  # noqa: BLE001 -- an env that cannot exec
        return None
    if p.returncode != 0:
        return None
    return {line.strip() for line in (p.stdout or "").splitlines()
            if line.strip()}


def _head_text(env: str, rel: str) -> str | None:
    """``rel`` as the job's HEAD has it, or None when git cannot show it."""
    try:
        p = _exec(env, "git", "-C", PORTS_DIR, "show", f"HEAD:{rel}",
                  cwd=PORTS_DIR)
    except Exception:  # noqa: BLE001
        return None
    return p.stdout if p.returncode == 0 else None


def _plan_op_count(text: str | None) -> int | None:
    """How many ops an overlay text plans to, or None when it does not plan."""
    if text is None:
        return None
    from dportsv3.engine.api import build_plan  # noqa: PLC0415

    try:
        planned = build_plan(text, None)
    except Exception:  # noqa: BLE001
        return None
    if not planned.ok or planned.plan is None:
        return None
    return len(planned.plan.ops)


def _fresh_probe(port_dir: Path, prefix: str) -> list[str]:
    """The paths ``_started_fresh`` needs ``_committed_paths`` to answer for.

    The dragonfly/ directory itself -- git lists what is under it -- and
    the files there now, for an answer that names files only.
    """
    from dportsv3.engine.payload import payload_files  # noqa: PLC0415

    return [prefix + "overlay.dops", prefix + "dragonfly",
            *(prefix + rel for rel in payload_files(port_dir))]


def _started_fresh(env: str, prefix: str, committed: set[str]) -> bool:
    """Row 1 of poly-7pwa.27: the port had no overlay content at job start.

    That is no overlay ops AND no dragonfly/ files (poly-u9n4, Q4). Once
    the folder is the install, a port whose overlay is only a header can
    still install patches on every line, and new work there is not
    "nothing was built with it". Not "no file" either: the preflight can
    commit a bootstrap header before the attempt, and a header has no
    ops. A HEAD that cannot be read counts as ops. ``committed`` is
    ``_committed_paths`` of ``_fresh_probe``.
    """
    lane = prefix + "dragonfly"
    if any(p == lane or p.startswith(lane + "/") for p in committed):
        return False
    return (prefix + "overlay.dops" not in committed
            or _plan_op_count(_head_text(env, prefix + "overlay.dops")) == 0)


def install_patches(env: str, origin: str, patches: list[str] | None = None) -> dict:
    """Copy patches from ``/work/genpatch-out/`` into DeltaPorts overlay.

    A re-cut replaces the file this build line installs at that name --
    ``dragonfly/<name>`` or ``dragonfly/@<target>/<name>``, read by an op
    or installed by the folder, found per file by destination, else by
    the file the patch changes (``_payload_destination``). A new patch,
    and a re-cut of a file other build lines read too, go to this line's
    own ``dragonfly/@<target>/``; only a port that had no overlay content
    when the job started gets a flat patch (poly-7pwa.27). Either way the
    dragonfly/ folder installs it, so no op is needed (poly-u9n4) --
    unless an op in the line's block fills the same destination later,
    and then ``scope_note`` gives the op to add. A port with no
    overlay.dops is composed in compat mode, which copies dragonfly/ as
    it is: flat, and no op. ``installed`` carries the real paths. The
    copy is host-side; one chroot git call asks which files the job
    started with. If ``patches`` is None, every ``patch-*`` file in
    ``genpatch-out/`` is installed.

    NEVER OVER A SHARED FILE (poly-7pwa.27, row 5a). A file an @any op or
    another line's op reads is not overwritten when the job started with
    it: the env builds one line, so nothing here can show the re-cut is
    right for the others. Overwriting it made the lines ping-pong -- a
    @main re-cut broke @2026Q3, whose own re-cut landed on the same file
    and broke @main. A file this job wrote itself is its own to replace.

    Two things this refuses to do quietly, both measured in poly-7jw:

    - Install nothing and report success. With ``patches=None`` and an
      empty ``genpatch-out``, this used to return ``installed=[]`` and
      the dispatcher stamped ``ok=True`` on it. genpatch had produced
      no diff because the file it diffed was already corrupted, and the
      agent read the empty success as "patches installed".
    - Install a structurally broken diff. A malformed hunk copies fine
      and only surfaces much later, as a do-patch failure with no link
      back to the tool call that caused it.

    A third, added in poly-lt5q: install into a directory the build
    never reads. For a slave port ``DFLY_PATCHDIR`` resolves into the
    *master's* tree, so ``ports/<slave>/dragonfly/`` is written and
    ignored — the patch simply has no effect, and the agent spends its
    remaining attempts wondering why. The destination is redirected to
    the resolved patch origin and the result says so, rather than
    refusing: the model has no way to know the relation, so telling it
    to try again somewhere else would just cost a turn.
    """
    paths = env_paths(env)
    src = paths.writable / "work" / "genpatch-out"
    dest_origin = patch_origin_for(env, origin)
    if not src.is_dir():
        raise FileNotFoundError(f"genpatch output dir does not exist: {src}")
    if patches is None:
        candidates = [f for f in sorted(src.iterdir()) if f.is_file() and f.name.startswith("patch-")]
    else:
        bad = [n for n in patches
               if not n or n in (".", "..") or "/" in n or "\\" in n]
        if bad:
            return {
                "ok": False,
                "error": (f"install_patches: patches must be file names in "
                          f"{src}, not paths: {bad}"),
                "origin": origin,
                "installed": [],
            }
        candidates = [src / name for name in patches]
        missing = [str(p) for p in candidates if not p.is_file()]
        if missing:
            raise FileNotFoundError(f"missing patches: {missing}")

    if not candidates:
        return {
            "ok": False,
            "error": (
                f"install_patches: nothing to install — no patch-* file in "
                f"{src}. genpatch produced no diff, which usually means the "
                f"file it diffed matches its .orig (the edit did not land) or "
                f"the .orig itself is wrong. Re-check the WRKSRC edit before "
                f"treating this as done."
            ),
            "origin": origin,
            "source_dir": str(src),
            "installed": [],
        }

    rejected = [
        problem
        for f in candidates
        if (problem := _validate_unified_diff(f.name, f.read_text(errors="replace"))) is not None
    ]
    if rejected:
        return {
            "ok": False,
            "error": (
                "install_patches: refusing to install malformed patch(es): "
                + "; ".join(rejected)
            ),
            "origin": origin,
            "rejected": rejected,
            "installed": [],
        }

    # PER FILE, because the lane is a property of the file and not of the
    # port: pkg keeps four libpkg patches flat under @any and one scoped
    # per target, in one overlay (poly-7pwa.2).
    port_dir = paths.deltaports / "ports" / dest_origin
    target = peek_env_target(env) or ""
    compat = not (port_dir / "overlay.dops").is_file()
    plan = (_overlay_plan_for(env, dest_origin)
            if target and not compat else None)

    decided: list[tuple[Path, str, str, str]] = []
    for f in candidates:
        if plan is None:
            rel = dst = f"dragonfly/{f.name}"
            kind = "compat" if compat else "undecided"
        else:
            rel, kind, dst = _payload_destination(
                plan, target, f.name, port_dir, _patched_path(f))
        decided.append((f, rel, kind, dst))

    # WHAT THE JOB STARTED WITH (poly-7pwa.27), in one git call: whether
    # the port had overlay content -- a port without any gets the flat
    # folder, the rest get this line's -- and which shared files predate
    # the job. When git cannot say, assume the overlay and the files were
    # there: that only ever keeps a change on this line.
    shared: set[str] = set()
    fresh_overlay = False
    if plan is not None:
        shared = {rel for _, rel, kind, _ in decided
                  if kind == "existing"
                  and _read_on_another_line(plan, target, rel)}
        prefix = f"ports/{dest_origin}/"
        committed = _committed_paths(
            env, [*_fresh_probe(port_dir, prefix),
                  *(prefix + r for r in sorted(shared))])
        if committed is not None:
            shared = {r for r in shared if prefix + r in committed}
            fresh_overlay = _started_fresh(env, prefix, committed)
    lane = f"dragonfly/{target}/"

    installed: list[str] = []
    held: list[str] = []
    held_shared: list[str] = []
    rerouted: list[str] = []
    unsafe: list[str] = []
    undecided: list[str] = []
    kept_shared: list[str] = []
    new_on_line: list[str] = []
    written: list[tuple[str, str, str, str]] = []
    for f, rel, kind, dst in decided:
        if kind == "new" and not fresh_overlay:
            rel = lane + dst.rsplit("/", 1)[-1]
            kind = "line"
            new_on_line.append(f.name)
        elif kind == "existing" and rel in shared:
            own = lane + dst.rsplit("/", 1)[-1]
            if own == rel:
                # A target list reads this line's own folder: no copy of
                # it is this line's alone.
                held_shared.append(f.name)
                continue
            kept_shared.append(rel)
            rel = own
            kind = "line"
        dest = port_dir / rel
        if kind == "undecided" and target and dest.exists():
            # The overlay does not plan, so nothing says which build
            # lines read that file: do not overwrite it.
            held.append(f.name)
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, dest)
        installed.append(str(dest.relative_to(paths.deltaports)))
        if kind == "existing" and rel != f"dragonfly/{f.name}":
            rerouted.append(rel)
        elif kind in ("line", "new"):
            written.append((f.name, rel, dst, kind))
        elif kind == "unsafe":
            unsafe.append(f.name)
        elif kind == "undecided":
            undecided.append(f.name)

    # THE FOLDER IS THE INSTALL (poly-u9n4): a line's own copy and a new
    # patch reach the build with no op -- unless an op on the line fills
    # the same destination after the folder does. Asked of the tree as
    # written, so the answer is the engine's and not a guess.
    delivered = {rel for _, rel, dst, _ in written
                 if _folder_delivers(plan, target, port_dir, rel, dst)}
    line_folder = [rel for _, rel, _, kind in written
                   if kind == "line" and rel in delivered]
    line_ops = [(rel, dst) for _, rel, dst, kind in written
                if kind == "line" and rel not in delivered]
    flat_new = [rel for _, rel, _, kind in written
                if kind == "new" and rel in delivered]
    needs_op = [name for name, rel, _, kind in written
                if kind == "new" and rel not in delivered]

    result = {
        "origin": origin,
        "patch_origin": dest_origin,
        # Always a string. `installed` is the authoritative per-file answer;
        # a field that is a str on most calls and a list on some is the
        # shape that breaks both a caller and a reading model.
        "destination": str(port_dir / "dragonfly"),
        "installed": installed,
    }
    if held or held_shared:
        result["not_installed"] = held + held_shared

    # ONE explanation plus a list, not the explanation once per file.
    parts: list[str] = []
    if not compat:
        if not target:
            parts.append(
                "No compose target is cached for this env, so the lane could "
                "not be decided and everything went to the flat dragonfly/, "
                "which every build line installs."
            )
        elif plan is None:
            part = (
                f"ports/{dest_origin}/overlay.dops does not plan (see "
                f"validate_dops), so the file {target} reads could not be "
                f"decided."
            )
            if undecided:
                part += (
                    f" Written to the flat dragonfly/, which every build line "
                    f"installs: {', '.join(undecided)}; once the overlay "
                    f"plans, check that each belongs on every line."
                )
            if held:
                part += (
                    f" Not installed, because dragonfly/ already has a file of "
                    f"that name and another build line may read it: "
                    f"{', '.join(held)}. Fix the overlay (validate_dops) and "
                    f"call install_patches again."
                )
            parts.append(part)
        if rerouted:
            parts.append(
                f"Written where {target} already installs them from: "
                f"{', '.join(rerouted)}. overlay.dops needs no edit for these. Do "
                f"not add a `file materialize` for them: a second op for one "
                f"destination either never lands (validate_dops rejects it) or "
                f"switches every build line without its own op to your patch "
                f"untested, and an op that reads a file takes it out of the "
                f"dragonfly/ folder on every line the op does not run on."
            )
        if unsafe:
            parts.append(
                f"The op that fills {', '.join(unsafe)} on {target} does not read "
                f"a file under dragonfly/, so install_patches did not follow it: "
                f"the patch went to dragonfly/, where that op does not read it. "
                f"Point the op's source at that file."
            )
        if held_shared:
            parts.append(
                f"Not installed: {', '.join(held_shared)}. {target} reads the "
                f"file through an op it shares with another build line (a "
                f"`target` list), and the file sits in {target}'s own folder, "
                f"so there is no other path for {target}'s copy and writing "
                f"it would change that line too. Leave it uninstalled and say "
                f"so in your report: an operator has to give each line its "
                f"own file."
            )
        if line_folder or line_ops:
            part = ""
            if kept_shared:
                part += (
                    f"Not written over {', '.join(kept_shared)}: other build "
                    f"lines read {'it' if len(kept_shared) == 1 else 'them'} "
                    f"too, and only {target} is built here. {target} gets its "
                    f"own copy; the shared file stays as it is. "
                )
            if new_on_line:
                part += (
                    f"This port had overlay content before this job, so "
                    f"{', '.join(new_on_line)} is {target}'s alone: no other "
                    f"build line was built with it. "
                )
            if line_folder:
                one = len(line_folder) == 1
                part += (
                    f"Written to {target}'s own folder: "
                    f"{', '.join(line_folder)}. The dragonfly/ folder installs "
                    f"{'it' if one else 'them'} on {target} only, as "
                    f"dragonfly/<name> and after the files every line shares, "
                    f"so overlay.dops needs no edit. Do not add a `file "
                    f"materialize` for {'it' if one else 'them'}. "
                )
            if line_ops:
                one = len(line_ops) == 1
                part += (
                    f"An op in {target}'s block fills "
                    f"{', '.join(dst for _, dst in line_ops)} after the folder "
                    f"does, so {'this copy needs an op' if one else 'these copies need ops'} "
                    f"of {'its' if one else 'their'} own. Add at the end of "
                    f"ports/{dest_origin}/overlay.dops, the `target` line "
                    f"included, so the ops land in {target}'s block whichever "
                    f"block is last now:\n"
                    f"target {target}\n"
                    + "\n".join(f"file materialize {src} -> {dst}"
                                for src, dst in line_ops)
                )
            parts.append(part.rstrip())
        if flat_new:
            parts.append(
                f"Written to the flat dragonfly/: {', '.join(flat_new)}. This "
                f"port had no overlay content when the job started, so a new "
                f"patch goes to every build line: the dragonfly/ folder "
                f"installs it there with no op, and overlay.dops needs no edit "
                f"for it."
            )
        if needs_op:
            part = (
                f"No op installs {', '.join(needs_op)} yet, and the dragonfly/ "
                f"folder does not either, so the build will not see "
                f"{'it' if len(needs_op) == 1 else 'them'}. This port had no "
                f"overlay content when the job started, so its ops go in @any. "
                f"Add to the `target @any` block of "
                f"ports/{dest_origin}/overlay.dops:\n"
                + "\n".join(f"file materialize dragonfly/{n} -> dragonfly/{n}"
                            for n in needs_op)
            )
            if any((op.target or "@any") != "@any" for op in plan.ops):
                part += (
                    "\nThis overlay has per-target blocks, so put the line in the "
                    "`target @any` block itself: appended at the end of the file "
                    "it lands in the last block."
                )
            parts.append(part)
    if parts:
        result["scope_note"] = " ".join(parts)
    if (held or held_shared) and not installed:
        result["ok"] = False
        result["error"] = "install_patches: nothing installed; see scope_note."
    if dest_origin != origin:
        result["note"] = (
            f"{origin} is a slave port; its DFLY_PATCHDIR resolves into "
            f"{dest_origin}, so the patches were installed there. Author "
            f"the overlay at ports/{dest_origin}/overlay.dops and build "
            f"with dsynth_build({origin!r}) as usual."
        )
    return result


DSYNTH_LOGS_DIR = "/work/dsynth/logs"


def _dsynth_log_stem(origin: str) -> str:
    """dsynth's log filename stem: '/' becomes '___' in the origin."""
    return origin.replace("/", "___")


def _dsynth_log_candidates(env: str, origin: str) -> list[Path]:
    """Every per-port log dsynth wrote for ``origin``, newest first.

    dsynth writes one log PER FLAVOR, suffixed ``@<flavor>``, so a
    flavored port has no ``<origin>.log`` at all — devel/glib20 produces
    devel___glib20@bootstrap.log and devel___glib20@default.log and
    nothing else. Building the unflavored name and stopping there is why
    this used to report "no log" for a port whose logs were sitting in
    the directory the agent then listed by hand.
    """
    stem = _dsynth_log_stem(origin)
    try:
        logs = env_paths(env).writable / "work" / "dsynth" / "logs"
        found = [p for p in (logs / f"{stem}.log",) if p.is_file()]
        found += sorted(logs.glob(f"{stem}@*.log"))
        return sorted(set(found), key=lambda p: p.stat().st_mtime,
                      reverse=True)
    except (OSError, RuntimeError):
        # Resolving the env can fail outright. Callers use this to
        # decorate a result, never to decide anything, so degrade to
        # "no logs known" rather than turning a hint into an exception.
        return []


def _dsynth_log_path(origin: str) -> str:
    """The unflavored in-chroot log path, for messages only.

    Only a hint: a flavored port has no such file. Callers that need a
    real path use ``_dsynth_log_candidates``.
    """
    return f"{DSYNTH_LOGS_DIR}/{_dsynth_log_stem(origin)}.log"


def _dsynth_run(env: str, origin: str, subcommand: str,
                tool: str, *, also: Sequence[str] = ()) -> dict:
    """Shared body for the dsynth-driving tools.

    ``subcommand`` is dsynth's; ``tool`` is the agent-facing name,
    used only so a refusal names the tool the model actually called.
    Parameterised because there were briefly two of these — see
    poly-9sw for why there is now one.

    ``also`` builds further origins in the same dsynth invocation.
    dsynth takes a port list, so the sibling set of a master fix costs
    one run rather than N (poly-lt5q). The verdict is over the whole
    list: any port in it failing means ``rebuild_ok=False``, which is
    the point — a master fix that breaks a sibling is not a fix.
    """
    # Stale-compose guard: refuse if substrate state at last
    # successful materialize_dports doesn't match the substrate
    # state now. Without this, dsynth builds against a stale
    # compose tree from an earlier materialize and falsely reports
    # rebuild_ok=true even when the agent's intervening edits
    # haven't been re-composed (seen on devel_gperf-20260526-064013Z
    # — 3 mid-attempt materialize failures but dsynth still passed
    # against the pre-corruption tree).
    baseline = _MATERIALIZE_STATE.get((env, origin))
    if baseline is None:
        return {
            "ok": False,
            "rebuild_ok": False,
            "origin": origin,
            "error": (
                f"{tool} refused: no successful "
                f"materialize_dports for {origin!r} in this attempt. "
                f"Call materialize_dports first; the compose tree "
                f"on disk may be from a stale state."
            ),
            "blocked_by": "stale_compose",
        }
    current = _subtree_hash_for(
        env, origin, invariant_origins(env, origin)[1:],
    )
    if current and current != baseline:
        return {
            "ok": False,
            "rebuild_ok": False,
            "origin": origin,
            "error": (
                f"{tool} refused: ports/{origin}/ has changed "
                f"since the last successful materialize_dports "
                f"(baseline sha {baseline[:12]}…, now {current[:12]}…). "
                f"Re-run materialize_dports to refresh the compose "
                f"tree before building."
            ),
            "blocked_by": "stale_compose",
        }

    # Read DPORTS_DSYNTH_PROFILE inside the chroot (set by dev-env's
    # build_env_dict at helpers.py:113) and invoke dsynth directly.
    # Using sh -c so we can reference the env var on the chroot side.
    #
    # ``/work/.dports-agent-hooks-disabled`` short-circuits
    # dsynth-hooks/hook_common.sh so an agent-driven build never
    # produces a new failure bundle. There is one env per target —
    # the same env the operator uses for production dsynth runs — so
    # without this guard every failed attempt the agent makes would
    # fire the hooks, upload a new bundle, and the runner would
    # enqueue another triage job for an origin the agent is already
    # actively patching. That's an unbounded loop in the worst case
    # and pure waste in the best.
    #
    # A flag file (not an env var) because dsynth strips arbitrary
    # env vars before invoking hooks. The trap on EXIT cleans up even
    # if dsynth exits non-zero. ``/work`` is the dev-env's writable
    # overlay so we can write/remove it freely from any in-chroot
    # process.
    build_origins = origin_set(origin, also)
    # For reset_port's package drop (poly-jao2). Before the run, not after:
    # one that fails or times out can still have built part of the list.
    _BUILT_ORIGINS.setdefault(env, set()).update(build_origins)
    cmd = (
        'flag=/work/.dports-agent-hooks-disabled; '
        'trap "rm -f \\"$flag\\"" EXIT; '
        ': > "$flag"; '
        f'dsynth -S -y -p "$DPORTS_DSYNTH_PROFILE" {subcommand} "$@"'
    )
    p = _exec(env, "/bin/sh", "-c", cmd, "_", *build_origins)
    # Name the log dsynth actually wrote. The unflavored path is a
    # guess that is wrong for every flavored port, and handing the
    # model a path that does not exist costs it turns discovering so.
    written = _dsynth_log_candidates(env, origin)
    log_hint = (f"{DSYNTH_LOGS_DIR}/{written[0].name}" if written
                else _dsynth_log_path(origin))
    return _exec_result(
        p.returncode, p.stdout, p.stderr,
        origin=origin,
        rebuild_ok=p.returncode == 0,
        log_hint=log_hint,
        log_flavors=[_dsynth_log_flavor(x, origin) for x in written],
        built_origins=build_origins,
    )


def dsynth_build(
    env: str, origin: str, *, also: Sequence[str] | None = None,
) -> dict:
    """Run ``dsynth test <origin>`` inside the chroot — build + gate.

    Invokes dsynth directly (not via the ``dbuild`` / ``dtest`` helpers,
    which are written for humans at a terminal and pass neither flag):
    - ``-S`` to disable the ncurses TUI (otherwise stdout is curses
      escape codes the LLM can't parse)
    - ``-y`` to assume-yes on all prompts (no stdin gymnastics)

    The subcommand is ``test``, not ``build``, and that is the whole
    point (poly-9sw). ``test`` is what ``verify-fix`` runs — dev-env
    ``apply-and-build`` invokes ``dtest`` — so building any other way
    means the loop is proved by something other than the gate it is
    judged by, which is what poly-8ni was about.

    There was briefly a second tool for this, kept apart on the
    assumption the gate was expensive. It is not. Measured over six
    ports, ``test`` costs 103% of ``build`` on one that actually
    compiles: the same work, plus install / deinstall / check-plist.
    Since ``test`` also force-rebuilds — removing any existing package
    so its verdict cannot be contaminated by a cached one — running
    both meant compiling the port twice to learn 3% more. The port's
    own test suite is NOT run; there is no ``test`` phase.

    The result dict carries ``log_hint``: the in-chroot path to the
    per-port build log dsynth actually wrote, and ``log_flavors`` when
    the port has more than one. On failure, the agent should call
    ``dsynth_log(origin)`` to read it — stdout/stderr_tail here only
    capture the wrapper output, not the actual build error.

    ``also`` extends the run to further origins (poly-lt5q). Left
    unset it resolves to the port's patch origin — for a slave, the
    master whose ``dragonfly/`` the fix was written into — so the agent
    loop proves both halves of the thing it just changed without the
    model having to know the relation. At most one extra port, so the
    inner loop stays cheap.

    The *full* sibling set is deliberately not swept here: a master like
    ``lang/php82`` has dozens of slaves, and building them on every
    agent iteration would cost more than it teaches. Verify does that
    sweep once, against the final fix — see
    :func:`verify_fix.sibling_origins_for`.

    Pass ``also=()`` to force a single-port build.
    """
    if also is None:
        also = invariant_origins(env, origin)[1:]
    return _dsynth_run(env, origin, "test", "dsynth_build", also=also)


def _dsynth_log_flavor(path: Path, origin: str) -> str:
    """The flavor a log filename encodes, or "" for an unflavored one."""
    stem = _dsynth_log_stem(origin)
    name = path.name[:-len(".log")] if path.name.endswith(".log") else path.name
    return name[len(stem) + 1:] if name.startswith(f"{stem}@") else ""


def _last_lines_within(lines: list[str], max_bytes: int) -> tuple[list[str], bool]:
    """The longest suffix of ``lines`` that joins to at most ``max_bytes``.

    Whole lines only, so a cut never leaves half a compiler diagnostic at
    the top. A single line longer than the whole budget keeps its tail
    bytes rather than returning nothing.
    """
    used = 0
    start = len(lines)
    for i in range(len(lines) - 1, -1, -1):
        cost = len(lines[i].encode()) + (1 if start < len(lines) else 0)
        if used + cost > max_bytes:
            break
        used += cost
        start = i
    if start == 0:
        return lines, False
    if start == len(lines):
        return [lines[-1].encode()[-max_bytes:].decode(errors="ignore")], True
    return lines[start:], True


def dsynth_log(env: str, origin: str, tail_lines: int = 200,
               flavor: str = "", max_bytes: int = _MAX_STREAM_BYTES) -> dict:
    """Read the tail of dsynth's per-port build log.

    Call this when ``dsynth_build`` returned ``rebuild_ok=false``;
    the actual error message lives here, not in dsynth_build's
    stdout (which is just wrapper output).

    dsynth writes one log per flavor. Pass ``flavor`` to pick one;
    without it the most recently written is used and the rest are
    named in ``available_flavors`` so a second call can be exact.

    Capped by bytes as well as lines (poly-9hjm). Lines are not the cost:
    a build's lines can run to kilobytes, and a re-read sized from
    ``total_lines`` returned megabytes. The byte cap is a default, not a
    ceiling, because a large structured error block such as a check-plist
    list is worth reading whole; ``requested_bytes`` sizes that read.
    """
    candidates = _dsynth_log_candidates(env, origin)
    if flavor:
        stem = _dsynth_log_stem(origin)
        wanted = f"{stem}@{flavor.lstrip('@')}.log"
        picked = [p for p in candidates if p.name == wanted]
        if not picked:
            return {
                "ok": False,
                "error": (
                    f"no log for flavor {flavor!r}; dsynth wrote "
                    f"{[p.name for p in candidates]}"
                ),
                "origin": origin,
                "log_path": "",
                "available_flavors": [_dsynth_log_flavor(p, origin)
                                      for p in candidates],
                "tail": "",
            }
        candidates = picked
    if not candidates:
        logs_dir = env_paths(env).writable / "work" / "dsynth" / "logs"
        return {
            "ok": False,
            "error": (
                f"dsynth wrote no log for {origin} under {DSYNTH_LOGS_DIR}. "
                f"It writes one only after a build starts, so run "
                f"dsynth_build first."
            ),
            "origin": origin,
            "log_path": "",
            "available_flavors": [],
            "tail": "",
        }
    log_path = candidates[0]
    try:
        text = log_path.read_text(errors="replace")
    except OSError as exc:
        return {
            "ok": False,
            "error": f"read failed: {exc}",
            "origin": origin,
            "log_path": str(log_path),
            "tail": "",
        }
    lines = text.splitlines()
    kept = lines[-tail_lines:] if 0 < tail_lines < len(lines) else lines
    truncated_by = "lines" if len(kept) < len(lines) else ""
    requested_bytes = len("\n".join(kept).encode())
    limit = max_bytes if max_bytes > 0 else _MAX_STREAM_BYTES
    kept, byte_cut = _last_lines_within(kept, limit)
    if byte_cut:
        truncated_by = "bytes"
    return {
        "ok": True,
        "origin": origin,
        "log_path": f"{DSYNTH_LOGS_DIR}/{log_path.name}",
        "flavor": _dsynth_log_flavor(log_path, origin),
        "available_flavors": [_dsynth_log_flavor(p, origin)
                              for p in candidates],
        "tail": "\n".join(kept),
        "truncated": bool(truncated_by),
        "truncated_by": truncated_by,
        "total_lines": len(lines),
        "total_bytes": len(text.encode()),
        "requested_bytes": requested_bytes,
        "max_bytes": limit,
    }
