"""Frozen generations of the packages dsynth built in an env (poly-uypr).

Beside the directory dsynth builds into, on the host:

    writable/work/dsynth/packages/             where dsynth builds
    writable/work/dsynth/gens/<name>/          a generation, a frozen copy
    writable/work/dsynth/gens/served -> <name> the one a web server serves

A generation is a hard-linked copy. dsynth writes a new package beside the
old one and renames it into place, so building in ``packages`` never changes
a generation. ``pkg repo`` does rewrite the catalogue in place, so every copy
gets its own top-level files.

``packages`` is always a real directory. ``pkg repo`` does not follow a
symlink given as its root: it finds no packages there and leaves an empty
catalogue next to the old one.

Machines that publish packages copy the whole of ``gens``, so its names and
layout are an interface: nothing half-made may appear in it.
"""

from __future__ import annotations

import os
import re
import shutil
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .config import DevEnvConfig
from .dsynth import DSYNTH_PACKAGES_DIR
from .errors import MountError, StateError, UsageError
from .locks import CacheLock
from .log import to_user
from .mounts import holders_under, list_mounts
from .rebase import job_findings, mounts_at_or_below, refuse_if_busy
from .session import refuse_in_flight
from .state import EnvironmentState
from .store import EnvironmentStore

PACKAGES_RELATIVE = DSYNTH_PACKAGES_DIR.removeprefix("/")

#: The link in ``gens`` a web server follows, so not a generation's name.
SERVED = "served"

_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,63}")

#: What a failed ``pkg repo`` leaves beside the archives it packs them into.
CATALOGUE_LEFTOVERS = ("packagesite.yaml", "data")


@dataclass(frozen=True)
class PackageDirs:
    """An env's packages and their generations, all in one directory: hard
    links and renames need one filesystem."""

    packages: Path

    @property
    def gens(self) -> Path:
        return self.packages.with_name("gens")

    @property
    def new(self) -> Path:
        """Where every copy is made, before a rename puts it in place."""
        return self.packages.with_name(".packages.new")

    @property
    def served_link(self) -> Path:
        return self.gens / SERVED

    @classmethod
    def of(cls, writable_dir: Path) -> PackageDirs:
        return cls(writable_dir / PACKAGES_RELATIVE)

    def generations(self) -> list[str]:
        if not self.gens.is_dir():
            return []
        return sorted(
            entry.name for entry in self.gens.iterdir()
            if entry.is_dir() and not entry.is_symlink() and entry.name != SERVED)

    def served(self) -> str | None:
        """What gens/served points at, whether or not that exists."""
        return os.readlink(self.served_link) if self.served_link.is_symlink() else None


def snapshot(config: DevEnvConfig, store: EnvironmentStore, env: str,
             name: str | None, *, dry_run: bool) -> None:
    """Freeze the env's packages as gens/<name>."""
    name = name or now()
    with changing(config, store, env) as (state, dirs):
        check_new_name(dirs, name)
        check_packages(state, dirs)
        refuse_if_busy(env, building(state))
        problem = catalogue_problem(dirs.packages)
        if problem:
            raise UsageError(
                f"{dirs.packages}: {problem}; make the catalogue first "
                "(dsynth rebuild-repository, in the env)")
        if dry_run:
            to_user(f"would hard-link {dirs.packages} into {dirs.gens / name}")
            return
        with linked_copy(dirs.packages, dirs.new):
            # A build that started meanwhile may have changed what was copied.
            refuse_if_busy(env, building(state))
            dirs.gens.mkdir(exist_ok=True)
            dirs.new.rename(dirs.gens / name)
    to_user(f"{env}: packages kept as generation {name}")


def restore(config: DevEnvConfig, store: EnvironmentStore, env: str,
            name: str, keep: str | None, *, dry_run: bool) -> None:
    """Make the env's packages a copy of gens/<name>, and keep the current
    ones as gens/<keep>."""
    keep = keep or now()
    with changing(config, store, env) as (state, dirs):
        source = existing_generation(dirs, name)
        check_new_name(dirs, keep)
        check_packages(state, dirs)
        refuse_if_busy(env, building(state))
        kept = dirs.gens / keep
        if dry_run:
            to_user(f"would move {dirs.packages} to {kept} and replace it with a copy of {source}")
            return
        with linked_copy(source, dirs.new):
            refuse_if_busy(env, building(state))
            try:
                dirs.packages.rename(kept)
                dirs.new.rename(dirs.packages)
            except BaseException:
                if not dirs.packages.exists():
                    kept.rename(dirs.packages)
                raise
    to_user(
        f"{env}: packages are a copy of generation {name}; the previous ones are now "
        f"generation {keep}")


def publish(config: DevEnvConfig, store: EnvironmentStore, env: str,
            name: str, *, dry_run: bool) -> None:
    """Point gens/served at gens/<name>, in one rename: a client sees the
    old generation or the new one."""
    with changing(config, store, env) as (_state, dirs):
        problem = catalogue_problem(existing_generation(dirs, name))
        if problem:
            raise UsageError(f"generation {name}: {problem}")
        if os.path.lexists(dirs.served_link) and not dirs.served_link.is_symlink():
            raise StateError(f"{dirs.served_link} is not a symlink")
        current = dirs.served()
        if current == name:
            to_user(f"{env}: generation {name} is already served")
            return
        was = f" (was {current})" if current else ""
        if dry_run:
            to_user(f"would point {dirs.served_link} at {name}{was}")
            return
        link = dirs.packages.with_name(".served.new")
        link.unlink(missing_ok=True)
        link.symlink_to(name)
        link.replace(dirs.served_link)
    to_user(f"{env}: {dirs.served_link} serves generation {name}{was}")


def list_generations(store: EnvironmentStore, env: str) -> None:
    dirs = PackageDirs.of(store.load(env).writable_dir)
    served = dirs.served()
    generations = dirs.generations()
    print(f"in {dirs.packages.parent}")
    if dirs.packages.is_dir():
        print_line("packages", "live", dirs.packages)
    for name in generations:
        print_line(name, SERVED if name == served else "", dirs.gens / name)
    if served is not None and served not in generations:
        print(f"gens/{SERVED} points at {served}, which is not a generation")


def print_line(name: str, role: str, directory: Path) -> None:
    print(f"{name:<24} {role:<7} {catalogue_problem(directory) or 'catalogue ok'}")


def now() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


@contextmanager
def changing(config: DevEnvConfig, store: EnvironmentStore,
             env: str) -> Iterator[tuple[EnvironmentState, PackageDirs]]:
    """One command at a time per env, under the lock create and rebase take."""
    with CacheLock(config.locks_dir, f"env-{env}", timeout=0):
        state = store.load(env)
        refuse_in_flight(state)
        try:
            yield state, PackageDirs.of(state.writable_dir)
        except OSError as exc:
            raise StateError(f"{env}: {exc}") from exc


def check_new_name(dirs: PackageDirs, name: str) -> None:
    if not _NAME.fullmatch(name) or name == SERVED:
        raise UsageError(
            f"{name!r} cannot name a generation (letters, digits, dot, _ and -, at most 64, "
            f"not starting with a dot or -, and not {SERVED!r})")
    if os.path.lexists(dirs.gens / name):
        raise UsageError(f"{dirs.gens / name} already exists")


def existing_generation(dirs: PackageDirs, name: str) -> Path:
    if name not in dirs.generations():
        raise UsageError(f"no generation {name!r} in {dirs.gens}")
    return dirs.gens / name


def check_packages(state: EnvironmentState, dirs: PackageDirs) -> None:
    """The directory this module sees must be the one dsynth builds into."""
    if dirs.packages.is_symlink():
        raise StateError(f"{dirs.packages} is a symlink; it has to be the directory itself")
    if not dirs.packages.is_dir():
        raise StateError(
            f"{dirs.packages} is missing. If a restore was interrupted, the packages are in "
            f"{dirs.gens}, under the name they were to be kept as (by default the date and "
            "time): move them back")
    for mount in mounts_at_or_below(list_mounts(), state.root_dir / PACKAGES_RELATIVE):
        raise StateError(
            f"{mount.source} is mounted at {mount.target}, so dsynth does not build into "
            f"{dirs.packages}")


def building(state: EnvironmentState) -> list[str]:
    """What may be changing the env's packages: a job, or a dsynth.

    Not rebase.busy_findings, which wants the env empty: an open shell, or
    the runner's health probe once a minute, changes no package. Nor dsynth's
    worker mounts, which a crashed run leaves behind.
    """
    findings = job_findings(state)
    try:
        holders = holders_under(state.root_dir)
    except MountError as exc:
        return [*findings, f"{exc}; refusing rather than assuming nothing is building"]
    pids = sorted({holder.pid for holder in holders if holder.cmd.startswith("dsynth")}, key=int)
    if pids:
        findings.append(f"dsynth is running in the env (pid {', '.join(pids)})")
    return findings


def catalogue_problem(directory: Path) -> str | None:
    """Why pkg cannot use the catalogue in ``directory``; None when it can."""
    if not (directory / "packagesite.pkg").is_file():
        return "no packagesite.pkg"
    for name in CATALOGUE_LEFTOVERS:
        if (directory / name).exists():
            return f"{name} left over from a failed pkg repo"
    return None


@contextmanager
def linked_copy(source: Path, target: Path) -> Iterator[None]:
    """``target`` as a copy of ``source``, to be renamed into place in the
    body. Whatever is still at ``target`` afterwards is removed.

    Packages are hard links; the top-level files, the catalogue ``pkg repo``
    rewrites in place, are copies.
    """
    def copy(src: str, dst: str) -> None:
        if os.path.dirname(src) == str(source):
            shutil.copy2(src, dst)
            return
        try:
            os.link(src, dst)
        except OSError as exc:
            # Not an OSError: copytree would collect it and try every other
            # package too.
            raise StateError(f"cannot hard-link {src}: {exc.strerror}") from exc

    # Left by a run that was killed; the lock says nobody is using it.
    remove(target)
    try:
        shutil.copytree(source, target, symlinks=True, copy_function=copy)
        yield
    finally:
        remove(target)


def remove(directory: Path) -> None:
    if directory.exists():
        shutil.rmtree(directory)
