from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .config import DevEnvConfig
from .errors import ProvisionError, StateError, UsageError
from .helpers import helper_signature
from .locks import CacheLock
from .log import info, subphase
from .names import sanitize_name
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


def fetch_latest_world_asset(config: DevEnvConfig) -> str:
    with urllib.request.urlopen(config.avalon_releases_url, timeout=120) as response:
        listing = response.read().decode("utf-8", errors="replace")
    assets = sorted(set(WORLD_ASSET_RE.findall(listing)))
    if not assets:
        raise ProvisionError("could not locate DragonFly x86_64 world asset in Avalon listing")
    return assets[-1]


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
    """What a provisioned base is built from; its id is their hash."""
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
