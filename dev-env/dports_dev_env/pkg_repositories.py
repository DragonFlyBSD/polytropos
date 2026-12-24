"""dev_env.pkg_repositories: more pkg repositories for provisioning (poly-onsj).

Provisioning installs a base's packages from the repositories pkg's stock
config defines. This setting adds to those, or changes them, as pkg itself
would: each entry is a pkg repository object, and pkg's own rules decide
which repository a package comes from. It is the counterpart of
dev_env.pkg_options, for what ``-o`` cannot express: only a file can define
a repository.

The dev-env adds the one thing its chroot needs. A ``file://`` url names a
directory on the host, so provisioning mounts it in the root, read-only,
and hands pkg the path it has there.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any

from .errors import ConfigError, ProvisionError, UsageError

SETTING = "dev_env.pkg_repositories"

#: Where the host directories are mounted and the config file is written,
#: inside the chroot. Below /var/tmp, which provisioning empties at the end.
#: Short names: a mount target has to stay under
#: runtime.MAX_STATFS_MOUNT_TARGET_LEN, and the root of a base that is being
#: provisioned takes 53 characters of it with the default cache_root.
MOUNTS_DIR = "var/tmp/r"
CONF_DIR = "var/tmp/pkgconf"
CONF_FILE = f"{CONF_DIR}/repos.conf"

#: REPOS_DIR replaces pkg's list, so its two defaults are repeated. The
#: later a directory comes, the later it is read, and an entry named like
#: an earlier one changes it.
REPOS_DIR = f"REPOS_DIR=/etc/pkg/,/usr/local/etc/pkg/repos/,/{CONF_DIR}/"

#: The catalogue `pkg repo` writes, by hand or run by dsynth, and the member
#: with one JSON line per package, its checksum included.
CATALOGUE = "packagesite.pkg"
CATALOGUE_MEMBER = "packagesite.yaml"

#: The keys pkg reads from a repository object (add_repo in pkg 2.9.2's
#: pkg_config.c), with the type it wants.
KEYS: dict[str, type] = {
    "url": str,
    "enabled": bool,
    "priority": int,
    "signature_type": str,
    "fingerprints": str,
    "pubkey": str,
    "mirror_type": str,
    "type": str,
    "ip_version": int,
    "ssh_args": str,
    "rwhich_database": bool,
    "env": dict,
}
TYPE_NAMES = {str: "a string", bool: "true or false", int: "an integer", dict: "a table of strings"}
SIGNATURE_TYPES = ("none", "pubkey", "fingerprints")

_NAME = re.compile(r"[A-Za-z0-9_-]+")

Repositories = dict[str, dict[str, Any]]


def parse_repositories(table: dict[str, Any], pkg_options: list[str]) -> Repositories:
    """``table`` if pkg can use every entry, else raise naming the first it cannot.

    pkg is silent about most mistakes here, or prints a line and goes on
    without the entry: a misspelled key is ignored, a priority given as a
    string drops the repository, and a negative one wraps around to the
    highest (measured with pkg 2.9.2). So they are refused.

    Only the shape is checked. The configuration loads for every dev-env
    command and for the agent's health probe, and a directory that is gone
    must not stop those; ``catalogue_digests`` looks at the directories.
    """
    for name, entry in table.items():
        if not _NAME.fullmatch(name):
            raise ConfigError(
                f"{SETTING}: {name!r} is not a repository name (letters, digits, _ and -)")
        where = f"{SETTING}.{name}"
        if not isinstance(entry, dict):
            raise ConfigError(
                f"{where}: {entry!r} is not a table (write [{where}] with the repository's keys)")
        for key, value in entry.items():
            check_key(where, key, value)
        check_file_url(where, entry.get("url", ""))
    if table and any(option.startswith("REPOS_DIR=") for option in pkg_options):
        raise ConfigError(
            f"dev_env.pkg_options sets REPOS_DIR, which {SETTING} needs for itself; "
            "define the repositories in one of the two")
    return table


def check_key(where: str, key: str, value: Any) -> None:
    kind = KEYS.get(key)
    if kind is None:
        raise ConfigError(
            f"{where}: {key!r} is not a key of a pkg repository, and pkg would ignore it "
            f"(known: {', '.join(KEYS)})")
    # type(), not isinstance(): a bool is an int to Python and not to pkg.
    fits = type(value) is kind
    if fits and kind is dict:
        fits = all(isinstance(v, str) for v in value.values())
    if not fits:
        raise ConfigError(f"{where}.{key}: {value!r} is not {TYPE_NAMES[kind]}")
    if key == "priority" and value < 0:
        raise ConfigError(
            f"{where}.priority: {value} is negative, which pkg reads as the highest "
            "priority; 0 is the lowest")
    if key == "signature_type" and value.lower() not in SIGNATURE_TYPES:
        raise ConfigError(
            f"{where}.signature_type: {value!r} is not one of {', '.join(SIGNATURE_TYPES)}")


def check_file_url(where: str, url: str) -> None:
    if not url.lower().startswith("file:"):
        return
    if not url.startswith("file:///"):
        raise ConfigError(
            f"{where}.url: {url!r} does not name a directory of this host "
            "(write file:///absolute/path)")
    if "$" in url:
        raise ConfigError(
            f"{where}.url: {url!r} has a variable; a file:// directory is mounted before pkg "
            "runs, so write the path itself")


def is_enabled(entry: dict[str, Any]) -> bool:
    return entry.get("enabled", True)


def host_directories(repositories: Repositories) -> dict[str, Path]:
    """The directory of each enabled file:// repository, by name.

    Its position here is its mount point's number.
    """
    return {
        name: Path(entry["url"].removeprefix("file://"))
        for name, entry in repositories.items()
        if is_enabled(entry) and entry.get("url", "").startswith("file://")
    }


def mount_point(number: int) -> str:
    return f"{MOUNTS_DIR}/{number}"


def repos_conf(repositories: Repositories) -> str:
    """The config file for pkg: the table as JSON, which pkg reads as it is,
    with each mounted directory's url as the chroot sees it."""
    entries = {name: dict(entry) for name, entry in repositories.items()}
    for number, name in enumerate(host_directories(repositories)):
        entries[name]["url"] = f"file:///{mount_point(number)}"
    return json.dumps(entries, indent=2) + "\n"


def catalogue_digests(repositories: Repositories) -> dict[str, str]:
    """What each enabled file:// repository holds, as a digest by name.

    Raises UsageError for a directory pkg could not use: create and rebase
    call this before they change anything.
    """
    return {
        name: catalogue_digest(f"{SETTING}.{name}", directory)
        for name, directory in host_directories(repositories).items()
    }


def catalogue_digest(where: str, directory: Path) -> str:
    """sha256 of the catalogue's package lines, sorted.

    Not of the file: `pkg repo` writes a different one every time, with the
    lines in another order, even for the same packages.
    """
    off = f"or turn it off with {where}.enabled = false"
    if not directory.is_dir():
        raise UsageError(f"{where}: {directory} is not a directory on this host; fix the url, {off}")
    catalogue = directory / CATALOGUE
    if not catalogue.is_file():
        raise UsageError(
            f"{where}: {directory} has no pkg catalogue ({CATALOGUE}). Make one with "
            f"`dsynth rebuild-repository` where the packages were built, or with "
            f"`pkg repo {directory}`; {off}")
    result = subprocess.run(["tar", "-xOf", str(catalogue), CATALOGUE_MEMBER], capture_output=True)
    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip()[:200]
        raise UsageError(f"{where}: cannot read {CATALOGUE_MEMBER} from {catalogue}: {detail}")
    return hashlib.sha256(b"\n".join(sorted(result.stdout.splitlines()))).hexdigest()


def repository_inputs(repositories: Repositories) -> dict[str, Any]:
    """What the setting contributes to a base, for its id and its metadata.

    A remote repository counts by its definition only, as the stock ones do:
    otherwise every update of a mirror would ask for a new base.
    """
    return {"repositories": repositories, "catalogues": catalogue_digests(repositories)}


def check_known_to_pkg(repositories: Repositories, verbose_config: str) -> None:
    """Refuse an entry pkg did not take, given the output of ``pkg -vv``.

    An entry without a url changes a repository pkg already has. When the
    name is misspelled there is none, and pkg drops the entry silently.
    """
    _, _, listed = verbose_config.partition("\nRepositories:")
    known = re.findall(r"^  ([^\s:]+): \{", listed, flags=re.MULTILINE)
    for name in repositories:
        if name not in known:
            raise ProvisionError(
                f"{SETTING}.{name}: pkg has no repository {name}, and an entry without a url "
                f"only changes one it has (pkg lists: {', '.join(known) or 'none'})")


def packages_by_repository(repositories: Repositories, query: str) -> dict[str, list[str]]:
    """The packages each repository this setting defines provided, given the
    output of ``pkg query -a '%n-%v %R'``."""
    packages: dict[str, list[str]] = {
        name: [] for name, entry in repositories.items() if "url" in entry and is_enabled(entry)
    }
    for line in query.splitlines():
        package, _, repository = line.partition(" ")
        if repository in packages:
            packages[repository].append(package)
    return packages
