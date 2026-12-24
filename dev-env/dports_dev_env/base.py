from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .config import DevEnvConfig
from .errors import ConfigError, ProvisionError, StateError, UsageError
from .helpers import helper_signature
from .locks import CacheLock
from .log import info, subphase
from .names import sanitize_name
from .pkg_repositories import repository_inputs
from .runtime_profiles import RuntimeProfile


WORLD_ASSET_RE = re.compile(r'DragonFly-x86_64-[^"<>\s]*\.world\.tar\.gz')
PROVISION_SCHEMA = 1


@dataclass(frozen=True)
class BaseArchive:
    asset: str
    path: Path
    sha256: str


@dataclass(frozen=True)
class ProvisionedBase:
    id: str
    root: Path
    metadata_path: Path


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


#: What a world archive's name says. Avalon names them as newvers.sh
#: names a build, DragonFly-<machine>-<date>-<SBRANCH>-<git describe>, with
#: dashes: DragonFly-x86_64-20261219-DEV-v6.7.0-24-g8b3aa887cd.world.tar.gz.
#: SBRANCH is DEV on master and REL on a release branch; the describe may
#: carry a tag suffix (v6.6.0rc1), and on the tag itself has no
#: -<commits>-g<hash>. newvers.sh's own form uses dots for those dashes.
WORLD_NAME_RE = re.compile(
    r"DragonFly-x86_64-(?P<date>\d{8})-(?P<branch>[A-Z]+)-"
    r"v(?P<major>\d+)\.(?P<minor>\d+)(?:\.(?P<patch>\d+))?"
    r"(?P<rest>[\w.-]*)\.world\.tar\.gz"
)
_COMMITS_RE = re.compile(r"[-.](\d+)[-.]g[0-9a-f]+$")

#: The value of dev_env.world that names a version: "6.6", "6.7".
WORLD_VERSION_RE = re.compile(r"(\d+)\.(\d+)")

#: uname -r on DragonFly: newvers.sh's "<X.Y>-<BRANCH>", e.g.
#: 6.7-DEVELOPMENT on master, 6.6-RELEASE on a release branch.
HOST_RELEASE_RE = re.compile(r"(\d+)\.(\d+)-[A-Z]+")


@dataclass(frozen=True)
class WorldName:
    asset: str
    branch: str
    version: tuple[int, int, int]
    date: str
    commits: int

    @property
    def series(self) -> tuple[int, int]:
        """X.Y, what uname -r says of a kernel built from the same source."""
        return self.version[0], self.version[1]

    @property
    def key(self) -> tuple[tuple[int, int, int], str, int]:
        """Newer sorts higher. The version comes first, so a point release
        of an old version built today does not beat the dev branch; within
        one version the build date, then the commit count as a number. The
        names used to be sorted as strings, which put -7 after -15 when one
        day had both (poly-lab1)."""
        return self.version, self.date, self.commits


def parse_world_asset(asset: str) -> WorldName | None:
    """The parts of a world archive's name, or None when it is not in the
    form WORLD_NAME_RE describes."""
    match = WORLD_NAME_RE.fullmatch(asset)
    if match is None:
        return None
    commits = _COMMITS_RE.search(match["rest"])
    return WorldName(
        asset=asset,
        branch=match["branch"],
        version=(int(match["major"]), int(match["minor"]), int(match["patch"] or 0)),
        date=match["date"],
        commits=int(commits[1]) if commits else 0,
    )


def world_is_older(asset: str, than: str) -> bool:
    """Whether ``asset`` is an older world than ``than``. False when either
    name does not parse: their order is then unknown."""
    a, b = parse_world_asset(asset), parse_world_asset(than)
    return a is not None and b is not None and a.key < b.key


def list_world_assets(config: DevEnvConfig) -> list[str]:
    """Every world archive named in Avalon's listing."""
    with urllib.request.urlopen(config.avalon_releases_url, timeout=120) as response:
        listing = response.read().decode("utf-8", errors="replace")
    return sorted(set(WORLD_ASSET_RE.findall(listing)))


@dataclass(frozen=True)
class WorldChoice:
    asset: str
    #: Why this world, for the log: which rule chose it, and from what.
    reason: str


def _version(series: tuple[int, int]) -> str:
    return f"{series[0]}.{series[1]}"


def choose_world(
    assets: list[str], rule: str, host_release: str, host_system: str = "DragonFly",
) -> WorldChoice:
    """The world dev_env.world = ``rule`` picks from ``assets`` (poly-vc4s).

    "host": the newest world of the host's version, read from uname -r
    (``host_release``; ``host_system`` is uname -s). A chroot runs on the
    host's kernel, which runs an older world but not a newer one, so with
    no world of its version the newest of an older version will do, and
    the reason says so. The match is by X.Y only: on a dev host the newest
    world of its version can be a few days newer than its kernel.
    "latest": the newest world, whatever the host runs.
    "X.Y": the newest world of that version.

    A listed name that does not parse is left out; --asset still takes it.
    """
    worlds = [world for world in map(parse_world_asset, assets) if world is not None]
    if not worlds:
        raise ProvisionError("could not locate DragonFly x86_64 world asset in Avalon listing")
    listed = ", ".join(sorted({_version(world.series) for world in worlds},
                              key=lambda text: tuple(map(int, text.split(".")))))

    def newest(candidates: list[WorldName]) -> WorldName:
        return max(candidates, key=lambda world: world.key)

    if rule == "latest":
        return WorldChoice(newest(worlds).asset, 'the newest world listed (dev_env.world = "latest")')

    if rule == "host":
        match = HOST_RELEASE_RE.match(host_release)
        if host_system != "DragonFly" or match is None:
            raise ConfigError(
                f'dev_env.world = "host" reads the DragonFly version from uname -r, '
                f"and this host is {host_system} {host_release}: set dev_env.world to "
                'a version such as "6.6", or to "latest"'
            )
        host = (int(match[1]), int(match[2]))
        fitting = [world for world in worlds if world.series <= host]
        if not fitting:
            raise ProvisionError(
                f"no world for this host's {_version(host)} or an older version "
                f"(uname -r {host_release}); the listing has {listed}. A newer world "
                "may not run on this kernel; to try one anyway, set dev_env.world "
                "or pass --asset"
            )
        chosen = newest(fitting)
        if chosen.series == host:
            return WorldChoice(chosen.asset, f"the newest {_version(host)} world, the "
                                             f"host's version (uname -r {host_release})")
        return WorldChoice(
            chosen.asset,
            f"the newest {_version(chosen.series)} world: none is listed for the "
            f"host's {_version(host)} (uname -r {host_release}), and a kernel runs "
            "an older world but not a newer one",
        )

    match = WORLD_VERSION_RE.fullmatch(rule)
    if match is None:  # load_config refuses these; kept for direct callers
        raise ConfigError(f"dev_env.world: {rule!r} is not \"host\", \"latest\" or a version X.Y")
    wanted = (int(match[1]), int(match[2]))
    matching = [world for world in worlds if world.series == wanted]
    if not matching:
        raise ProvisionError(
            f'dev_env.world = "{rule}", but no {rule} world is listed; the '
            f"listing has {listed}"
        )
    return WorldChoice(newest(matching).asset, f'the newest {rule} world (dev_env.world = "{rule}")')


def select_world(config: DevEnvConfig) -> WorldChoice:
    """The world create and rebase build on when no --asset is given."""
    try:
        assets = list_world_assets(config)
    except (OSError, http.client.HTTPException) as exc:
        # create lists before it records anything, so an exception other
        # than a DevEnvError here would reach the operator as a traceback.
        raise ProvisionError(f"cannot list {config.avalon_releases_url}: {exc}") from exc
    host = os.uname()
    return choose_world(assets, config.world, host.release, host.sysname)


def validate_world_asset(asset: str) -> str:
    """``asset`` if it names one world archive, else raise.

    WORLD_ASSET_RE is written for scanning a listing, so it is unanchored
    and its middle admits "/"; the name is joined onto archives_dir and the
    download URL, so both are checked here.
    """
    if "/" in asset or not WORLD_ASSET_RE.fullmatch(asset):
        raise UsageError(f"not a DragonFly world asset name: {asset!r}")
    return asset


def published_world_sha256(config: DevEnvConfig, asset: str) -> str:
    """The sha256 Avalon publishes for ``asset``, from ``<asset>.sha256``.

    That file is one line, "<64 hex> <asset>"; anything else is an error
    rather than a guess. Raises FileNotFoundError when Avalon has no such
    file (HTTP 404).
    """
    url = config.avalon_releases_url.rstrip("/") + "/" + asset + ".sha256"
    try:
        with urllib.request.urlopen(url, timeout=120) as response:
            text = response.read(4096).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise FileNotFoundError(url) from exc
        raise ProvisionError(f"cannot fetch {url}: {exc}") from exc
    except OSError as exc:
        raise ProvisionError(f"cannot fetch {url}: {exc}") from exc
    match = re.fullmatch(r"([0-9a-f]{64}) (\S+)\n?", text)
    if match is None or match.group(2) != asset:
        raise ProvisionError(f"unexpected checksum file {url}: {text[:200]!r}")
    return match.group(1)


def ensure_base_archive(config: DevEnvConfig, asset: str) -> BaseArchive:
    config.archives_dir.mkdir(parents=True, exist_ok=True)
    path = config.archives_dir / asset
    # Serialize concurrent creates that resolve the same world asset; without
    # this they race on a shared tmp path and produce a corrupt archive.
    with CacheLock(config.locks_dir, f"archive-{sanitize_name(asset)}", timeout=1800):
        if not path.exists():
            subphase(f"downloading world archive {asset}")
            url = config.avalon_releases_url.rstrip("/") + "/" + asset
            tmp_path = path.with_suffix(path.suffix + ".tmp")
            urllib.request.urlretrieve(url, tmp_path)
            tmp_path.replace(path)
        else:
            subphase(f"reusing cached world archive ({path.name})")
        return BaseArchive(asset=asset, path=path, sha256=file_sha256(path))


def provisioned_base_inputs(config: DevEnvConfig, archive: BaseArchive) -> dict:
    """What a provisioned base is built from; its id is their hash.

    Reads the catalogue of each file:// repository in
    dev_env.pkg_repositories, and raises UsageError when one cannot be used.
    """
    data = {
        "schema": PROVISION_SCHEMA,
        "asset": archive.asset,
        "archive_sha256": archive.sha256,
        "bootstrap_packages": config.bootstrap_pkgs,
        "required_packages": config.tool_pkgs_required,
        "required_commands": config.tool_cmds_required,
        "python_packages": config.python_pkgs,
        "python_commands": config.python_commands,
        "runtime_profile": {
            "schema": config.runtime_profile.schema,
            "name": config.runtime_profile.name,
            "python": config.runtime_profile.python,
            "packages": config.runtime_profile.packages,
        },
        "optional_packages": config.tool_pkgs_optional,
        "helper_signature": helper_signature(),
    }
    # Only when set: an always-present key would change every base id, and
    # every env's next rebase would provision again for nothing (poly-d7ca).
    if config.pkg_options:
        data["pkg_options"] = config.pkg_options
    if config.pkg_repositories:
        data["pkg_repositories"] = repository_inputs(config.pkg_repositories)
    return data


def provisioned_base_id(config: DevEnvConfig, archive: BaseArchive) -> str:
    data = provisioned_base_inputs(config, archive)
    encoded = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()[:12]


def provisioned_runtime_profile(config: DevEnvConfig, provisioned_base_id: str) -> RuntimeProfile | None:
    """The runtime profile base ``provisioned_base_id`` was provisioned with,
    from its metadata.json, or None when the base does not say.

    Not the configured profile: that is what the next base gets, and a base
    provisioned before the default changed has the old one's packages.
    """
    if not provisioned_base_id:
        return None
    path = config.provisioned_bases_dir / provisioned_base_id / "metadata.json"
    try:
        recorded = json.loads(path.read_text())["runtime_profile"]
        profile = RuntimeProfile(
            schema=recorded["schema"],
            name=recorded["name"],
            python=recorded["python"],
            packages=list(recorded["packages"]),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not (isinstance(profile.name, str) and profile.name
            and all(isinstance(p, str) and p for p in profile.packages)):
        return None
    return profile


def find_ready_provisioned_base(config: DevEnvConfig, provisioned_base_id: str) -> Path:
    if not provisioned_base_id:
        raise StateError("state lacks provisioned_base_id; cannot remount env root")
    root = config.provisioned_bases_dir / provisioned_base_id / "root"
    ready = config.provisioned_bases_dir / provisioned_base_id / "ready"
    if not root.is_dir() or not ready.exists():
        raise StateError(f"no ready provisioned base found: {provisioned_base_id}")
    return root
