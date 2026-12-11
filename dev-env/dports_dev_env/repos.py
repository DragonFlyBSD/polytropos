from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from .config import DevEnvConfig
from .errors import CommandError, UsageError
from .locks import CacheLock
from .log import info, step_timer, subphase


@dataclass(frozen=True)
class RepoMirrors:
    deltaports: Path
    freebsd_ports: Path
    dports: Path
    #: The tool's own repository. Mirrored from the host checkout exactly as
    #: ``deltaports`` is, so an env can be built from local, uncommitted-free
    #: tool work rather than only from what has been pushed.
    tool: Path


class RepoCache:
    def __init__(self, config: DevEnvConfig) -> None:
        self.config = config

    def refresh_all(self, delta_root: Path, tool_root: Path) -> RepoMirrors:
        deltaports = self.refresh_local_mirror("deltaports", delta_root)
        tool = self.refresh_local_mirror("polytropos", tool_root)
        freebsd_ports = self.refresh_remote_mirror("freebsd-ports", self.config.freebsd_ports_url)
        dports = self.refresh_remote_mirror("dports", self.config.dports_url)
        return RepoMirrors(deltaports=deltaports, freebsd_ports=freebsd_ports, dports=dports, tool=tool)

    def refresh_remote_mirror(self, name: str, url: str) -> Path:
        mirror = self.config.repos_dir / f"{name}.git"
        with CacheLock(self.config.locks_dir, f"repo-{name}"):
            with step_timer(f"refresh {name} mirror"):
                if not mirror.is_dir():
                    subphase(f"cloning {name} mirror (first time)")
                    info(f"creating {name} mirror at {mirror}")
                    self.run(["git", "clone", "--mirror", url, str(mirror)])
                else:
                    subphase(f"fetching {name}")
                    info(f"updating {name} mirror {mirror}")
                    self.run(["git", "--git-dir", str(mirror), "fetch", "--prune", "origin"])
        return mirror

    def refresh_local_mirror(self, name: str, source_repo: Path) -> Path:
        mirror = self.config.repos_dir / f"{name}.git"
        with CacheLock(self.config.locks_dir, f"repo-{name}"):
            with step_timer(f"refresh {name} mirror"):
                if not mirror.is_dir():
                    subphase(f"cloning {name} mirror from host repo")
                    info(f"creating {name} mirror from {source_repo}")
                    self.run(["git", "clone", "--mirror", str(source_repo), str(mirror)])
                else:
                    subphase(f"fetching {name} from host repo")
                    info(f"updating {name} mirror from {source_repo}")
                    self.run(["git", "--git-dir", str(mirror), "remote", "set-url", "origin", str(source_repo)])
                    self.run(["git", "--git-dir", str(mirror), "fetch", "--prune", "origin", "+refs/*:refs/*"])
        return mirror

    def clone_branch(self, label: str, mirror: Path, branch: str, destination: Path) -> None:
        subphase(f"cloning {label} ({branch}) into env")
        info(f"cloning {label} branch {branch} into {destination}")
        with step_timer(f"clone {label}"):
            self.run(["git", "clone", "--single-branch", "--branch", branch, str(mirror), str(destination)])

    def export_branch(self, label: str, mirror: Path, branch: str, destination: Path) -> None:
        ref = self.resolve_ref(label, mirror, branch)
        subphase(f"exporting {label} ({branch}) into env")
        info(f"exporting {label} branch {branch} into {destination}")
        destination.mkdir(parents=True, exist_ok=True)
        archive = subprocess.Popen(["git", "--git-dir", str(mirror), "archive", ref], stdout=subprocess.PIPE)
        assert archive.stdout is not None
        extract = subprocess.run(["tar", "-C", str(destination), "-xpf", "-"], stdin=archive.stdout)
        archive.stdout.close()
        archive_status = archive.wait()
        if archive_status != 0 or extract.returncode != 0:
            raise CommandError(f"failed to export {label} branch {branch}")

    def resolve_ref(self, label: str, mirror: Path, branch: str) -> str:
        for ref in [f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"]:
            result = subprocess.run(["git", "--git-dir", str(mirror), "rev-parse", "--verify", ref], text=True, capture_output=True)
            if result.returncode == 0:
                return ref
        raise CommandError(f"branch not found in {label} mirror: {branch}")

    def resolve_on_branch(self, label: str, mirror: Path, branch: str, ref: str) -> str:
        """The commit ``ref`` names in ``mirror``, refused unless it is on ``branch``.

        ``tip`` is the branch's head. compose only checks that the checkout's
        branch has the target's name, so a commit of another line would pass
        under the right one; this check is what keeps the content on it.
        """
        if ref.startswith("-"):
            raise UsageError(f"{label}: not a commit: {ref}")
        branch_ref = self.resolve_ref(label, mirror, branch)
        found = subprocess.run(
            ["git", "--git-dir", str(mirror), "rev-parse", "--verify", "--quiet",
             f"{branch_ref if ref == 'tip' else ref}^{{commit}}"],
            text=True, capture_output=True,
        )
        if found.returncode != 0:
            raise UsageError(f"{label}: no commit {ref} in the mirror")
        commit = found.stdout.strip()
        on_branch = subprocess.run(
            ["git", "--git-dir", str(mirror), "merge-base", "--is-ancestor", commit, branch_ref],
            text=True, capture_output=True,
        )
        if on_branch.returncode == 1:
            raise UsageError(f"{label}: {ref} ({commit[:12]}) is not on branch {branch}")
        if on_branch.returncode != 0:
            raise CommandError(f"{label}: cannot tell whether {commit[:12]} is on {branch}: {on_branch.stderr.strip()}")
        return commit

    def run(self, command: list[str]) -> None:
        result = subprocess.run(command, text=True)
        if result.returncode != 0:
            raise CommandError(f"command failed: {' '.join(command)}")
