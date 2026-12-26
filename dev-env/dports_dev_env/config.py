from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import confschema
from .confschema import Schema, Setting
from .errors import ConfigError
from .pkg_repositories import parse_repositories
from .runtime_profiles import RuntimeProfile, load_runtime_profile


@dataclass(frozen=True)
class DevEnvConfig:
    cache_root: Path
    bases_dir: Path
    archives_dir: Path
    provisioned_bases_dir: Path
    envs_dir: Path
    packages_dir: Path | None
    repos_dir: Path
    venvs_dir: Path
    generator_venvs_dir: Path
    locks_dir: Path
    avalon_releases_url: str
    world: str
    freebsd_ports_url: str
    dports_url: str
    deltaports_branch: str
    dports_branch: str
    host_distdir: Path
    bootstrap_pkgs: list[str]
    tool_pkgs_required: list[str]
    tool_cmds_required: list[str]
    python_pkgs: list[str]
    tool_pkgs_optional: list[str]
    python_commands: list[str]
    pkg_options: list[str]
    pkg_repositories: dict[str, dict[str, Any]]
    runtime_profile: RuntimeProfile
    dsynth_builders: int
    dsynth_jobs: int
    dsynth_ccache: bool


#: The dev-env's own settings, in the ``[dev_env]`` section of the same
#: file the generator reads. Same engine, separate table: this package
#: does not know what a bundle or a tracker is, and must not learn.
#:
#: None of these carries an ``env=``. Every one is a cache directory, an
#: upstream URL or a package list — all knowable when the file is
#: written, and all previously settable only by exporting a variable no
#: sample or script mentioned.
SETTINGS: list[Setting] = [
    Setting("dev_env.cache_root", "path", Path("/root/.cache/dports-dev"),
            "Everything below defaults to a position inside this."),
    Setting("dev_env.archives_dir", "path", None,
            "Downloaded base archives. Default: <cache_root>/bases/archives."),
    Setting("dev_env.provisioned_bases_dir", "path", None,
            "Provisioned bases. Default: <cache_root>/bases/p."),
    Setting("dev_env.envs_dir", "path", None,
            "The environments themselves. Default: <cache_root>/envs."),
    Setting("dev_env.packages_dir", "path", None,
            "Where new environments keep the packages dsynth builds, each in\n"
            "<packages_dir>/<env>, with their generations. For another disk, or\n"
            "a place a web server can read. Default: inside the environment.\n"
            "\n"
            "Read by create. An environment keeps the directory it was created\n"
            "with, and destroy leaves that directory alone (poly-pc97)."),
    Setting("dev_env.repos_dir", "path", None,
            "Mirror clones. Default: <cache_root>/repos."),
    Setting("dev_env.generator_venvs_dir", "path", None,
            "Generator venvs. Default: <cache_root>/venvs/generator."),
    Setting("dev_env.locks_dir", "path", None,
            "Lock files. Default: <cache_root>/locks."),
    Setting("dev_env.host_distdir", "path", Path("/usr/distfiles"),
            "The host distfiles directory, bind-mounted into a chroot."),
    Setting("dev_env.avalon_releases_url", "str",
            "https://avalon.dragonflybsd.org/snapshots/x86_64/assets/releases/",
            "Where base archives are fetched from."),
    Setting("dev_env.world", "str", "host",
            "Which DragonFly world create and rebase build on, from\n"
            "dev_env.avalon_releases_url's listing:\n"
            "\n"
            "\"host\": the newest world of the host's version, as uname -r\n"
            "gives it (6.6 on 6.6-RELEASE, 6.7 on 6.7-DEVELOPMENT). With none,\n"
            "the newest of an older version: a chroot runs on the host's\n"
            "kernel, which runs an older world but not a newer one.\n"
            "\"latest\": the newest world listed, whatever the host runs.\n"
            "\"X.Y\", e.g. \"6.7\": the newest world of that version.\n"
            "\n"
            "--asset NAME overrides it for one create or rebase (poly-vc4s)."),
    Setting("dev_env.freebsd_ports_url", "str",
            "https://git.FreeBSD.org/ports.git", "Upstream ports tree."),
    Setting("dev_env.dports_url", "str",
            "https://github.com/DragonFlyBSD/DPorts.git", "The DPorts tree."),
    Setting("dev_env.deltaports_branch", "str", "master",
            "Branch of DeltaPorts an environment tracks."),
    Setting("dev_env.dports_branch", "str", "staged",
            "Branch of DPorts an environment tracks."),
    Setting("dev_env.bootstrap_pkgs", "list", ["indexinfo"],
            "Installed before anything else can run."),
    Setting("dev_env.tool_pkgs_required", "list",
            ["bash", "curl", "git", "patch", "jq"],
            "Must be present; provisioning fails without them."),
    # No dsynth: the world ships it in /usr/bin. The DPorts package, once
    # the repo had one (2026Q4), went to /usr/local/bin ahead of it on
    # PATH, and its 1.0.2 cannot create a Template (poly-0nfd).
    Setting("dev_env.tool_pkgs_optional", "list",
            ["python311", "python312", "python313",
             "py311-pip", "py312-pip", "py313-pip", "genpatch", "ccache"],
            "Installed when available; absence is not fatal."),
    Setting("dev_env.tool_cmds_required", "list",
            ["pkg", "indexinfo", "bash", "curl", "git", "patch", "jq",
             "python3"],
            "Commands checked for after provisioning."),
    Setting("dev_env.python_pkgs", "list",
            ["python3", "python313", "python312", "python311"],
            "Python packages tried, in order."),
    Setting("dev_env.python_commands", "list",
            ["python3", "python3.13", "python3.12", "python3.11"],
            "Interpreter names tried, in order."),
    Setting("dev_env.pkg_options", "list", [],
            "pkg configuration options for provisioning, as KEY=VALUE.\n"
            "\n"
            "Each becomes -o KEY=VALUE on every pkg call that builds a base\n"
            "(bootstrap, update, install, clean), and an environment variable\n"
            "for the make pkg-bootstrap a new world needs first. For when the\n"
            "world archive and the package repository disagree, e.g.\n"
            "[\"ABI=dragonfly:6.6:x86:64\"]. A change provisions a new base. pkg\n"
            "run later inside an env does not get them (poly-d7ca)."),
    Setting("dev_env.pkg_repositories", "table", {},
            "More pkg repositories for provisioning, by name, each with the\n"
            "keys pkg gives a repository (url, priority, enabled, ...), e.g.\n"
            "{ local = { url = \"file:///path/on/this/host\" }, Avalon = { priority = 10 } }\n"
            "\n"
            "An entry without a url changes a repository pkg already has. A\n"
            "file:// directory needs a catalogue (dsynth rebuild-repository, or\n"
            "pkg repo). pkg's own rules choose between repositories: a package\n"
            "provisioning names comes from the highest priority, a dependency\n"
            "from whichever has the newest version. Applies to every base made\n"
            "on this host. A change provisions a new base (poly-onsj)."),
    Setting("dev_env.dsynth_builders", "int", 2,
            "Parallel dsynth builders. Must be positive."),
    Setting("dev_env.dsynth_jobs", "int", 2,
            "Make jobs per builder. Must be positive."),
    Setting("dev_env.dsynth_ccache", "bool", False,
            "Point dsynth's Directory_ccache at /work/dsynth/ccache instead\n"
            "of leaving it disabled, so a rebuild reuses compiler output.\n"
            "\n"
            "dsynth force-rebuilds every round by design, so without this the\n"
            "agent recompiles the whole port for a one-file edit: ~45 min on\n"
            "www/firefox, ~13 h on www/chromium (54,854 targets). Off by\n"
            "default because it only helps once ccache is installed in the\n"
            "env, and because the first build after enabling is a cold cache\n"
            "that saves nothing (poly-dei7)."),
]

_schema: Schema | None = None
_schema_path: Path | None = None


def settings_path() -> Path | None:
    """The shared settings file, found the same way the generator finds
    it — ``$DPORTSV3_CONFIG_DIR`` first, then the conventional locations.

    The same file, so it has to be the same search. This used to read the
    variable directly, which meant a ``[dev_env]`` setting in
    ``/usr/local/etc/polytropos/polytropos.toml`` was ignored while the
    generator's settings in the very same file were honoured (poly-mrl):
    ``dev_env.cache_root`` silently stayed at its default and the envs
    went on being built under ``/root/.cache/dports-dev``.

    This package still owns only its own table; ``confschema.config_dir``
    knows where the file is and nothing about what is in it.
    """
    directory = confschema.config_dir()
    return directory / "polytropos.toml" if directory is not None else None


def schema() -> Schema:
    global _schema, _schema_path
    current = settings_path()
    if _schema is None or _schema_path != current:
        _schema = Schema(SETTINGS, name="dports-dev-env")
        _schema.load(current)
        _schema_path = current
    return _schema


def reset_schema() -> None:
    """Drop the loaded schema. For tests."""
    global _schema, _schema_path
    _schema = None
    _schema_path = None


def load_config() -> DevEnvConfig:
    """Resolve the dev-env's configuration.

    Every value used to come from a ``DPORTS_DEV_*`` environment
    variable, and not one of the 22 was named in any sample or rc script
    — so on a packaged install there was nowhere to put a value at all.
    They are settings now.
    """
    s = schema()

    def value(name: str):
        return s.get(f"dev_env.{name}")

    cache_root = Path(value("cache_root"))
    bases_dir = cache_root / "bases"
    venvs_dir = cache_root / "venvs"

    def directory(name: str, fallback: Path) -> Path:
        # The derived paths default to positions under cache_root, so an
        # operator who moves the cache moves all of them and one who
        # names a directory explicitly keeps it.
        configured = value(name)
        return Path(configured) if configured is not None else fallback

    envs_dir = directory("envs_dir", cache_root / "envs")
    bootstrap = list(value("bootstrap_pkgs"))
    pkg_options = _pkg_options(list(value("pkg_options")))
    return DevEnvConfig(
        cache_root=cache_root,
        bases_dir=bases_dir,
        archives_dir=directory("archives_dir", bases_dir / "archives"),
        provisioned_bases_dir=directory("provisioned_bases_dir", bases_dir / "p"),
        envs_dir=envs_dir,
        packages_dir=_packages_dir(value("packages_dir"), envs_dir),
        repos_dir=directory("repos_dir", cache_root / "repos"),
        venvs_dir=venvs_dir,
        generator_venvs_dir=directory("generator_venvs_dir",
                                      venvs_dir / "generator"),
        locks_dir=directory("locks_dir", cache_root / "locks"),
        avalon_releases_url=value("avalon_releases_url"),
        world=_world(value("world")),
        freebsd_ports_url=value("freebsd_ports_url"),
        dports_url=value("dports_url"),
        deltaports_branch=value("deltaports_branch"),
        dports_branch=value("dports_branch"),
        host_distdir=Path(value("host_distdir")),
        bootstrap_pkgs=bootstrap,
        tool_pkgs_required=without_words(
            list(value("tool_pkgs_required")), bootstrap,
        ),
        tool_cmds_required=list(value("tool_cmds_required")),
        python_pkgs=list(value("python_pkgs")),
        tool_pkgs_optional=list(value("tool_pkgs_optional")),
        python_commands=list(value("python_commands")),
        pkg_options=pkg_options,
        pkg_repositories=parse_repositories(value("pkg_repositories"), pkg_options),
        runtime_profile=load_runtime_profile(),
        dsynth_builders=_positive("dev_env.dsynth_builders",
                                  value("dsynth_builders")),
        dsynth_jobs=_positive("dev_env.dsynth_jobs", value("dsynth_jobs")),
        dsynth_ccache=bool(value("dsynth_ccache")),
    )


def _positive(path: str, value: int) -> int:
    if int(value) <= 0:
        raise ConfigError(f"{path} must be a positive integer, got {value!r}")
    return int(value)


def _packages_dir(value: Path | None, envs_dir: Path) -> Path | None:
    """``value`` if environments can keep their packages there, else raise."""
    if value is None:
        return None
    path = Path(value)
    if not path.is_absolute():
        raise ConfigError(f"dev_env.packages_dir must be absolute: {path}")
    if path.resolve(strict=False).is_relative_to(envs_dir.resolve(strict=False)):
        # An environment there by its place: list would show it, and destroy
        # of its name would delete it.
        raise ConfigError(
            f"dev_env.packages_dir must be outside the environments' directory {envs_dir}: {path}")
    return path


_WORLD = re.compile(r"host|latest|\d+\.\d+")


def _world(value: str) -> str:
    """``value`` if dev_env.world can mean it, else raise."""
    if not _WORLD.fullmatch(str(value)):
        raise ConfigError(
            f'dev_env.world: {value!r} is not "host", "latest" or a version X.Y '
            '(e.g. "6.6")'
        )
    return str(value)


_PKG_OPTION = re.compile(r"[A-Z_][A-Z0-9_]*=")


def _pkg_options(entries: list[str]) -> list[str]:
    """``entries`` if each is KEY=VALUE, else raise naming the first
    that is not. The value is one argv word, so anything goes there.

    KEY in capitals, as pkg.conf spells it: make pkg-bootstrap gets the
    options as environment variables, and pkg looks those up by the
    capitalised name only, so a lowercase key would reach every pkg call
    but that one."""
    for entry in entries:
        if not _PKG_OPTION.match(entry):
            raise ConfigError(
                f"dev_env.pkg_options: {entry!r} is not KEY=VALUE with KEY in "
                "capitals (write the option, e.g. \"IGNORE_OSVERSION=yes\", "
                "without -o)"
            )
    return entries


def without_words(values: list[str], excluded: list[str]) -> list[str]:
    excluded_set = set(excluded)
    return [value for value in values if value not in excluded_set]


Config = DevEnvConfig


def validate_cache_root(cache_root: Path) -> None:
    if not cache_root.is_absolute():
        raise ConfigError(f"dev_env.cache_root must be absolute: {cache_root}")
    if str(cache_root) in {"/", "/root", "/home", "/usr", "/var", "/tmp"}:
        raise ConfigError(
            f"dev_env.cache_root is too broad for safe cleanup: {cache_root}")


def ensure_cache_dirs(config: DevEnvConfig) -> None:
    validate_cache_root(config.cache_root)
    for path in [
        config.cache_root,
        config.bases_dir,
        config.archives_dir,
        config.provisioned_bases_dir,
        config.envs_dir,
        config.repos_dir,
        config.venvs_dir,
        config.generator_venvs_dir,
        config.locks_dir,
    ]:
        path.mkdir(parents=True, exist_ok=True)


def require_root() -> None:
    if os.geteuid() != 0:
        raise ConfigError("dports dev-env must run as root")
