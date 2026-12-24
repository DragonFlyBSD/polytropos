from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .base import BaseArchive, ProvisionedBase, provisioned_base_id
from .chroot import ChrootRunner, command_exists
from .config import DevEnvConfig
from .errors import ProvisionError
from .fs import safe_remove_tree
from .helpers import write_helper_scripts
from .locks import CacheLock
from .log import info, step_timer, subphase, warn
from .mounts import mounts_under, unmount_targets, unmount_under
from .pkg_repositories import (
    CONF_FILE,
    REPOS_DIR,
    SETTING as PKG_REPOSITORIES,
    check_known_to_pkg,
    host_directories,
    mount_point,
    packages_by_repository,
    repos_conf,
    repository_inputs,
)
from .runtime import mount_null_checked, prepare_root_runtime


#: The pkg every provisioning call runs. pkg-static is pkg statically
#: linked: same program, same options, and it ships wherever pkg does. The
#: dynamic pkg links the world's private LibreSSL, so on a world newer than
#: its packages (the first builds of a new ABI, with dev_env.pkg_options
#: pointing at the previous one) it cannot load: the 6.6 pkg wants
#: libprivate_ssl.so.53, and the 6.7-DEV world ships .so.60 (poly-q9fo).
PKG = "pkg-static"


class BaseProvisioner:
    def __init__(self, config: DevEnvConfig) -> None:
        self.config = config

    def prepare(self, archive: BaseArchive) -> ProvisionedBase:
        base_id = provisioned_base_id(self.config, archive)
        base_dir = self.config.provisioned_bases_dir / base_id
        root = base_dir / "root"
        metadata_path = base_dir / "metadata.json"
        with CacheLock(self.config.locks_dir, f"provision-{base_id}", timeout=3600):
            if self.is_ready(root, base_dir / "ready"):
                info(f"reusing provisioned base root {root}")
                return ProvisionedBase(base_id, root, metadata_path)
            if base_dir.exists():
                warn(f"discarding stale provisioned base {base_dir}")
                # Stale base_dir may have leftover mounts from a prior crash;
                # unmount and refuse to rmtree if any survivor remains.
                safe_remove_tree(self.config, base_dir)
            tmp_dir = self.config.provisioned_bases_dir / f"{base_id}.tmp"
            if tmp_dir.exists():
                safe_remove_tree(self.config, tmp_dir)
            tmp_root = tmp_dir / "root"
            tmp_root.mkdir(parents=True)
            try:
                subphase("extracting world archive")
                with step_timer("extract DragonFly world archive"):
                    self.extract_archive(archive.path, tmp_root)
                with step_timer("bootstrap provisioned base"):
                    self.bootstrap(tmp_root)
                self.check_repositories_unchanged(archive, base_id)
                self.write_metadata(tmp_dir, archive, base_id)
                (tmp_dir / "ready").write_text("")
                tmp_dir.replace(base_dir)
            except (Exception, KeyboardInterrupt):
                # Best-effort unmount; if anything is still mounted under
                # tmp_root, refuse to rmtree -- otherwise rmtree would walk
                # into the live mount and damage host files. KeyboardInterrupt
                # is BaseException, not Exception, so list it explicitly.
                unmount_under(tmp_root)
                survivors = mounts_under(tmp_root)
                if survivors:
                    warn(
                        f"refusing to remove {tmp_dir}; mounts remain under it: "
                        + ", ".join(str(m.target) for m in survivors)
                    )
                elif tmp_dir.exists():
                    # Use safe_remove_tree so chflags -R noschg,nouchg
                    # clears DragonFly's immutable flags before rmtree.
                    # Raw shutil.rmtree fails with EPERM on /sbin/init
                    # and friends.
                    safe_remove_tree(self.config, tmp_dir)
                raise
            return ProvisionedBase(base_id, root, metadata_path)

    def check_repositories_unchanged(self, archive: BaseArchive, base_id: str) -> None:
        """Refuse a base whose id no longer says what it was built from.

        A file:// repository can be the directory a running dsynth writes
        to, and provisioning takes minutes.
        """
        if self.config.pkg_repositories and provisioned_base_id(self.config, archive) != base_id:
            raise ProvisionError(
                f"a repository in {PKG_REPOSITORIES} changed while the base was provisioned "
                "from it; wait until nothing writes to it and run this again")

    def is_ready(self, root: Path, ready: Path) -> bool:
        return ready.exists() and root.is_dir() and self.validate_tools(root)

    def extract_archive(self, archive_path: Path, root: Path) -> None:
        result = subprocess.run(["tar", "-xpf", str(archive_path), "-C", str(root)], text=True)
        if result.returncode != 0:
            raise ProvisionError(f"failed to extract world archive: {archive_path}")

    def bootstrap(self, root: Path) -> None:
        mounted_targets: list[Path] = []
        try:
            mounted_targets = prepare_root_runtime(self.config, root)
            mounted_targets += self.add_pkg_repositories(root)
            self.bootstrap_pkg(root)
            self.install_bootstrap_packages(root)
            self.install_required_packages(root)
            self.ensure_python(root)
            self.install_runtime_profile_packages(root)
            self.check_profile_python(root)
            self.install_optional_packages(root)
            write_helper_scripts(root)
            self.prepare_mountpoints(root)
            self.report_pkg_repositories(root)
            # In-chroot pkg clean needs the bind mounts live (it shells
            # out to `pkg`, which expects /dev, /proc, etc.).
            self.run_pkg_clean(root)
        finally:
            unmount_targets(mounted_targets)
            unmount_under(root)
        # Refuse to publish a provisioned base while any mount is still live
        # under it. Validating + writing `ready` past surviving mounts would
        # leave the cached base referencing host filesystems.
        survivors = mounts_under(root)
        if survivors:
            raise ProvisionError(
                "provisioned base still has live mounts after bootstrap: "
                + ", ".join(str(mount.target) for mount in survivors)
            )
        if not self.validate_tools(root):
            raise ProvisionError("provisioned base is missing required developer tools")
        # Wholesale cache wipe happens AFTER unmount. Doing this while
        # bind mounts (especially the host's repos cache at
        # ``root/.cache/dports-dev/repos``) are still live would walk
        # rmtree into host filesystems and — were the mount not RO —
        # destroy the operator's local git clones. The survivor check
        # above guarantees no mounts remain under ``root`` at this point.
        self.wipe_cache_dirs(root)
        self.prepare_mountpoints(root)

    def add_pkg_repositories(self, root: Path) -> list[Path]:
        """Make dev_env.pkg_repositories visible in the root; the mounts made.

        Nothing here is undone here: bootstrap unmounts everything under the
        root, and wipe_cache_dirs then empties /var/tmp.
        """
        repositories = self.config.pkg_repositories
        if not repositories:
            return []
        mounted: list[Path] = []
        for number, directory in enumerate(host_directories(repositories).values()):
            target = root / mount_point(number)
            if mount_null_checked(directory, target, read_only=True):
                mounted.append(target)
        conf = root / CONF_FILE
        conf.parent.mkdir(parents=True, exist_ok=True)
        conf.write_text(repos_conf(repositories))
        # Names only: a url can carry a password.
        info(f"every pkg call reads {PKG_REPOSITORIES}: {', '.join(repositories)}")
        return mounted

    def pkg_settings(self) -> list[str]:
        """KEY=VALUE options for everything that runs pkg on a base."""
        return [*self.config.pkg_options, *([REPOS_DIR] if self.config.pkg_repositories else [])]

    def run_pkg(
        self, root: Path, *args: str, capture_output: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Run pkg-static in the chroot with pkg_settings in front of the
        subcommand. Every pkg call that builds a base comes through here."""
        options = [word for option in self.pkg_settings() for word in ("-o", option)]
        return ChrootRunner(root).run(
            [PKG, *options, *args],
            env={"ASSUME_ALWAYS_YES": "yes"},
            capture_output=capture_output,
        )

    def bootstrap_pkg(self, root: Path) -> None:
        runner = ChrootRunner(root)
        options = self.config.pkg_options
        repositories = self.config.pkg_repositories
        in_use = f"; dev_env.pkg_options in use: {' '.join(options)}" if options else ""
        if repositories:
            in_use += f"; {PKG_REPOSITORIES} in use: {', '.join(repositories)}"
        if options:
            info("every pkg call gets dev_env.pkg_options: "
                 + " ".join(f"-o {option}" for option in options))
        if not command_exists(root, PKG):
            subphase("bootstrapping pkg from /usr")
            info(f"{PKG} is not present; bootstrapping pkg from /usr"
                 + (", with dev_env.pkg_options in its environment" if options else ""))
            # A world has no pkg, so this runs on every new base. /usr/Makefile
            # fetches a bootstrap pkg-static and runs it, and -o cannot be
            # added there; pkg reads its options from the environment too,
            # as that Makefile's own ABIVERS does (poly-d7ca).
            environment = {key: value for key, _, value
                           in (setting.partition("=") for setting in self.pkg_settings())}
            result = runner.run_shell("cd /usr && make pkg-bootstrap >/dev/null", env=environment)
            if result.returncode != 0:
                raise ProvisionError("failed to bootstrap pkg inside the chroot" + in_use
                                     + self.new_abi_hint())
        if repositories:
            self.check_pkg_repositories(root)
        subphase("refreshing pkg repository")
        # Fails on DragonFly, which has no pkg(7) for pkg to hand -f to:
        # "pkg(7) bootstrapper not found at /usr/sbin/pkg" in every recent
        # provisioning log on a builder. Its status has never been checked,
        # and is not now; a warning would fire on every base (poly-d7ca).
        self.run_pkg(root, "bootstrap", "-yf")
        result = self.run_pkg(root, "update", "-f")
        if result.returncode != 0 and repositories:
            # One repository pkg cannot read fails every install after it,
            # whichever repository has the package (measured, pkg 2.9.2).
            raise ProvisionError(
                f"pkg update -f failed (exit {result.returncode}){in_use}. pkg installs nothing "
                "while it cannot read one of its repositories; its output, just before this, "
                "names the one. Packages of another ABI in a repository also cause it. Fix the "
                "repository, or turn it off with enabled = false")
        if result.returncode != 0:
            # Not fatal, as before: the required installs that follow stop
            # provisioning when pkg cannot work. This says where it broke.
            warn(f"pkg update -f failed (exit {result.returncode}){in_use}")

    def check_pkg_repositories(self, root: Path) -> None:
        result = self.run_pkg(root, "-vv", capture_output=True)
        if result.returncode != 0:
            raise ProvisionError(
                f"pkg -vv failed (exit {result.returncode}) with {PKG_REPOSITORIES} set: "
                f"{result.stderr.strip()[:200]}")
        check_known_to_pkg(self.config.pkg_repositories, result.stdout)

    def report_pkg_repositories(self, root: Path) -> None:
        """Say which packages came from the repositories the setting defines.

        pkg takes a dependency from whichever repository has the newest
        version, so this can be more than the priorities suggest.
        """
        if not self.config.pkg_repositories:
            return
        result = self.run_pkg(root, "query", "-a", "%n-%v %R", capture_output=True)
        if result.returncode != 0:
            warn(f"cannot tell which packages came from {PKG_REPOSITORIES}: "
                 f"pkg query failed (exit {result.returncode})")
            return
        for name, packages in packages_by_repository(
                self.config.pkg_repositories, result.stdout).items():
            subphase(f"{len(packages)} package(s) came from {name}")
            if packages:
                info(f"from {name}: {' '.join(packages)}")

    def new_abi_hint(self) -> str:
        """Where to go when make pkg-bootstrap fails, unless ABI is set.

        A world of a new dev version asks pkg for an ABI the repository has
        no packages for yet (6.7-DEV asks for dragonfly:6.8), and fails
        here. Checking before the download would need the repository's URL,
        which the world's own pkg configuration holds (poly-vc4s).
        """
        if any(option.startswith("ABI=") for option in self.config.pkg_options):
            return ""
        return ("; if the repository has no packages for this world's ABI yet "
                "(a new dev version), set ABI in dev_env.pkg_options to one it has, "
                f"add a repository that has them with {PKG_REPOSITORIES}, "
                "or choose another world with dev_env.world or --asset (see "
                "\"Building for a new ABI\" in docs/dev-chroot-environment.md)")

    def install_bootstrap_packages(self, root: Path) -> None:
        if not self.config.bootstrap_pkgs:
            return
        subphase(f"installing bootstrap packages ({len(self.config.bootstrap_pkgs)})")
        info(f"installing bootstrap packages {' '.join(self.config.bootstrap_pkgs)}")
        result = self.run_pkg(root, "install", "-y", *self.config.bootstrap_pkgs)
        if result.returncode != 0:
            raise ProvisionError("failed to install bootstrap packages in chroot")

    def install_required_packages(self, root: Path) -> None:
        if not self.config.tool_pkgs_required:
            return
        subphase(f"installing required packages ({len(self.config.tool_pkgs_required)})")
        info(f"installing required packages {' '.join(self.config.tool_pkgs_required)}")
        result = self.run_pkg(root, "install", "-y", *self.config.tool_pkgs_required)
        if result.returncode != 0:
            raise ProvisionError("failed to install required packages in chroot")

    def ensure_python(self, root: Path) -> None:
        if self.find_python(root):
            self.ensure_python3_shim(root)
            return
        for package in self.config.python_pkgs:
            subphase(f"installing python candidate {package}")
            info(f"installing python candidate {package}")
            result = self.run_pkg(root, "install", "-y", package)
            if result.returncode != 0:
                warn(f"python candidate unavailable or failed: {package}")
            if self.find_python(root):
                self.ensure_python3_shim(root)
                return
        raise ProvisionError("failed to install a python3 runtime inside the chroot")

    def find_python(self, root: Path) -> str | None:
        for command in self.config.python_commands:
            if command_exists(root, command):
                return command
        return None

    def ensure_python3_shim(self, root: Path) -> None:
        if command_exists(root, "python3"):
            return
        python = self.find_python(root)
        if not python:
            raise ProvisionError("failed to find python command for python3 shim")
        result = ChrootRunner(root).run_shell('cmd=$(command -v "$1") && ln -sf "$cmd" /usr/local/bin/python3', python)
        if result.returncode != 0:
            raise ProvisionError("failed to create a python3 shim inside the chroot")

    def install_optional_packages(self, root: Path) -> None:
        if not self.config.tool_pkgs_optional:
            return
        subphase(f"installing optional packages ({len(self.config.tool_pkgs_optional)})")
        for package in self.config.tool_pkgs_optional:
            info(f"installing optional package {package}")
            result = self.run_pkg(root, "install", "-y", package)
            if result.returncode != 0:
                warn(f"optional package unavailable or failed: {package}")

    def install_runtime_profile_packages(self, root: Path) -> None:
        packages = self.config.runtime_profile.packages
        if not packages:
            return
        subphase(
            f"installing runtime profile {self.config.runtime_profile.name} "
            f"packages ({len(packages)})"
        )
        info(
            f"installing runtime profile {self.config.runtime_profile.name} packages "
            + " ".join(packages)
        )
        result = self.run_pkg(root, "install", "-y", *packages)
        if result.returncode != 0:
            raise ProvisionError(
                f"failed to install runtime profile {self.config.runtime_profile.name} packages"
            )

    def check_profile_python(self, root: Path) -> None:
        """Refuse a base whose python3 is not the profile's Python.

        The generator venv is built on plain ``python3``. When that is
        another minor than the profile's modules are for (the ports tree
        moved PYTHON_DEFAULT), the venv cannot import them and pip falls
        back to building pydantic-core from source, which needs a Rust
        toolchain the base does not have. Say so here, by name.
        """
        profile = self.config.runtime_profile
        result = ChrootRunner(root).run(
            ["python3", "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
            capture_output=True,
        )
        found = result.stdout.strip() if result.returncode == 0 else ""
        if found != profile.python:
            raise ProvisionError(
                f"python3 in this base is {found or 'not runnable'}, but runtime profile "
                f"{profile.name} is for Python {profile.python}; select the profile for "
                "the repo's Python (runtime-profiles.toml)"
            )

    def validate_tools(self, root: Path) -> bool:
        return all(command_exists(root, command) for command in self.config.tool_cmds_required)

    def prepare_mountpoints(self, root: Path) -> None:
        for path, mode in [
            (root / "work", 0o755),
            (root / "root", 0o700),
            (root / "tmp", 0o1777),
            (root / "var/tmp", 0o1777),
            (root / "etc/dsynth", 0o755),
            (root / "construction", 0o755),
        ]:
            path.mkdir(parents=True, exist_ok=True)
            path.chmod(mode)
        # /work/repos is a bind-mount target during prepare_root_runtime;
        # never chmod it while the bind mount may be live.
        (root / "work/repos").mkdir(parents=True, exist_ok=True)
        repos_link = root / "root/.cache/dports-dev/repos"
        repos_link.parent.mkdir(parents=True, exist_ok=True)
        if not repos_link.exists() and not repos_link.is_symlink():
            repos_link.symlink_to("/work/repos")
        # /usr/distfiles is a bind-mount target during prepare_root_runtime;
        # ensure it exists in the provisioned base so future env shells can
        # mount onto it, but never chmod -- the bind-mount would forward the
        # mode change to the host's distdir.
        (root / "usr/distfiles").mkdir(parents=True, exist_ok=True)

    def run_pkg_clean(self, root: Path) -> None:
        """Run ``pkg clean -ay`` inside the chroot. Needs live mounts."""
        info("cleaning package caches from provisioned base")
        self.run_pkg(root, "clean", "-ay")

    def wipe_cache_dirs(self, root: Path) -> None:
        """Wipe contents of cache directories on the unmounted base.

        Preserves the directories themselves so pkg/etc. don't have to
        recreate them on first env use. Must run with **no live mounts**
        under ``root`` — otherwise rmtree would descend into bind-mounted
        host filesystems. Callers must guarantee that invariant; this
        function does not re-check.
        """
        for path in [root / "root/.cache", root / "var/cache/pkg",
                     root / "tmp", root / "var/tmp"]:
            if not path.is_dir():
                continue
            for child in path.iterdir():
                if child.is_symlink() or child.is_file():
                    child.unlink()
                elif child.is_dir():
                    shutil.rmtree(child)

    def write_metadata(self, base_dir: Path, archive: BaseArchive, base_id: str) -> None:
        metadata: dict[str, Any] = {
            "schema": 1,
            "id": base_id,
            "archive": {"asset": archive.asset, "path": str(archive.path), "sha256": archive.sha256},
            "bootstrap_packages": self.config.bootstrap_pkgs,
            "required_packages": self.config.tool_pkgs_required,
            "required_commands": self.config.tool_cmds_required,
            "python_packages": self.config.python_pkgs,
            "python_commands": self.config.python_commands,
            "runtime_profile": {
                "schema": self.config.runtime_profile.schema,
                "name": self.config.runtime_profile.name,
                "python": self.config.runtime_profile.python,
                "packages": self.config.runtime_profile.packages,
            },
            "optional_packages": self.config.tool_pkgs_optional,
            "pkg_options": self.config.pkg_options,
        }
        if self.config.pkg_repositories:
            metadata["pkg_repositories"] = repository_inputs(self.config.pkg_repositories)
        (base_dir / "metadata.json").write_text(json.dumps(metadata, indent=2, sort_keys=True) + "\n")
