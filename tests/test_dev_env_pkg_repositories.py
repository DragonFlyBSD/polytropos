"""dev_env.pkg_repositories: more pkg repositories for provisioning (poly-onsj).

Each entry is a pkg repository object, handed to pkg as JSON. A file:// url
names a host directory, which is mounted read-only in the root while the
base is provisioned. A base's id follows what those directories hold.
"""

from __future__ import annotations

import io
import json
import re
import subprocess
import tarfile
from dataclasses import replace
from pathlib import Path

import pytest

from dports_dev_env import builder as builder_mod, chroot, provision
from dports_dev_env.base import BaseArchive, provisioned_base_id, provisioned_base_inputs
from dports_dev_env.config import load_config
from dports_dev_env.errors import ConfigError, ProvisionError, UsageError
from dports_dev_env.pkg_repositories import (
    REPOS_DIR,
    catalogue_digest,
    host_directories,
    mount_point,
    repos_conf,
)
from dports_dev_env.provision import BaseProvisioner
from dports_dev_env.runtime import MAX_STATFS_MOUNT_TARGET_LEN

VV = """Version                 : 2.9.2
REPOS_DIR [
    "/etc/pkg/",
]
Repositories:
  Avalon: {{
    url             : "https://mirror.example/dports/LATEST",
    enabled         : yes,
    priority        : 0
  }}
{extra}"""


def catalogue(directory: Path, *packages: str) -> Path:
    """A directory with the catalogue `pkg repo` would write for packages."""
    directory.mkdir(parents=True, exist_ok=True)
    lines = "".join(json.dumps({"name": p, "sum": f"sum-of-{p}"}) + "\n" for p in packages).encode()
    with tarfile.open(directory / "packagesite.pkg", "w:xz") as archive:
        member = tarfile.TarInfo("packagesite.yaml")
        member.size = len(lines)
        archive.addfile(member, io.BytesIO(lines))
    return directory


@pytest.fixture
def config_with(set_setting, tmp_path):
    def _load(repositories=None, pkg_options=None):
        set_setting("dev_env.cache_root", str(tmp_path / "cache"))
        if repositories is not None:
            set_setting("dev_env.pkg_repositories", repositories)
        if pkg_options is not None:
            set_setting("dev_env.pkg_options", pkg_options)
        return load_config()

    return _load


@pytest.fixture
def packages(tmp_path) -> Path:
    return catalogue(tmp_path / "packages", "py312-fastapi", "jq")


def local(directory: Path, **more) -> dict:
    return {"local": {"url": f"file://{directory}", **more}}


ARCHIVE = BaseArchive("world.tar.gz", Path("/nowhere/world.tar.gz"), "abc123")


# -- the setting -----------------------------------------------------------------


def test_unset_is_no_repositories(config_with):
    assert config_with().pkg_repositories == {}


def test_entries_load_as_written(config_with):
    table = {
        "Avalon": {"priority": 10},
        "builder-b": {"url": "https://b.example/${ABI}/LATEST", "enabled": False,
                      "signature_type": "none", "ip_version": 4, "env": {"SSL_NO_VERIFY_PEER": "1"}},
    }
    assert config_with(table).pkg_repositories == table


@pytest.mark.parametrize("table, said", [
    ({"a b": {"url": "file:///p"}}, "'a b' is not a repository name"),
    ({"local": "file:///p"}, "dev_env.pkg_repositories.local: 'file:///p' is not a table"),
    ({"local": {"prority": 3}}, "local: 'prority' is not a key of a pkg repository"),
    ({"local": {"priority": "10"}}, "local.priority: '10' is not an integer"),
    ({"local": {"priority": True}}, "local.priority: True is not an integer"),
    ({"local": {"priority": -1}}, "local.priority: -1 is negative"),
    ({"local": {"enabled": "yes"}}, "local.enabled: 'yes' is not true or false"),
    ({"local": {"url": 3}}, "local.url: 3 is not a string"),
    ({"local": {"env": {"A": 1}}}, "local.env: {'A': 1} is not a table of strings"),
    ({"local": {"signature_type": "gpg"}}, "local.signature_type: 'gpg' is not one of"),
    ({"local": {"url": "file://p"}}, "local.url: 'file://p' does not name a directory"),
    ({"local": {"url": "file:/p"}}, "local.url: 'file:/p' does not name a directory"),
    ({"local": {"url": "FILE:///p"}}, "local.url: 'FILE:///p' does not name a directory"),
    ({"local": {"url": "file:///p/${ABI}"}}, "local.url: 'file:///p/${ABI}' has a variable"),
])
def test_what_pkg_would_ignore_or_misread_is_refused_by_name(config_with, table, said):
    with pytest.raises(ConfigError, match=re.escape(said)):
        config_with({"fine": {"url": "https://ok.example"}, **table})


def test_a_value_that_is_not_a_table_is_refused(config_with):
    with pytest.raises(Exception, match="dev_env.pkg_repositories: expected a TOML table"):
        config_with("file:///p")


def test_repos_dir_in_pkg_options_at_the_same_time_is_refused(config_with, packages):
    with pytest.raises(ConfigError, match="dev_env.pkg_options sets REPOS_DIR"):
        config_with(local(packages), pkg_options=["REPOS_DIR=/mine/"])


def test_repos_dir_in_pkg_options_alone_still_loads(config_with):
    assert config_with(pkg_options=["REPOS_DIR=/mine/"]).pkg_options == ["REPOS_DIR=/mine/"]


def test_a_missing_directory_does_not_stop_the_configuration_from_loading(config_with, tmp_path):
    """Every dev-env command and the agent's health probe load it."""
    assert config_with(local(tmp_path / "gone")).pkg_repositories


# -- what pkg reads ----------------------------------------------------------------


def test_the_conf_is_the_table_with_mounted_urls_rewritten():
    table = {
        "Avalon": {"priority": 10},
        "off": {"url": "file:///off", "enabled": False},
        "one": {"url": "file:///srv/one", "priority": 5},
        "web": {"url": "https://b.example/${ABI}"},
        "two": {"url": "file:///srv/two"},
    }
    assert json.loads(repos_conf(table)) == {
        "Avalon": {"priority": 10},
        "off": {"url": "file:///off", "enabled": False},
        "one": {"url": "file:///var/tmp/r/0", "priority": 5},
        "web": {"url": "https://b.example/${ABI}"},
        "two": {"url": "file:///var/tmp/r/1"},
    }
    assert host_directories(table) == {"one": Path("/srv/one"), "two": Path("/srv/two")}
    assert table["one"]["url"] == "file:///srv/one", "the configuration itself was changed"


def test_repos_dir_keeps_the_directories_pkg_reads_by_default():
    assert REPOS_DIR == "REPOS_DIR=/etc/pkg/,/usr/local/etc/pkg/repos/,/var/tmp/pkgconf/"


def test_mount_points_fit_the_limit_under_the_default_cache_root():
    root = Path("/root/.cache/dports-dev/bases/p") / ("0123456789ab" + ".tmp") / "root"
    assert len(str(root / mount_point(99))) < MAX_STATFS_MOUNT_TARGET_LEN


# -- the catalogue digest ------------------------------------------------------------


def test_the_digest_follows_the_packages_not_the_file(tmp_path):
    """`pkg repo` writes the lines in another order each time."""
    one = catalogue(tmp_path / "one", "a", "b", "c")
    again = catalogue(tmp_path / "again", "c", "a", "b")
    other = catalogue(tmp_path / "other", "a", "b", "d")
    assert (one / "packagesite.pkg").read_bytes() != (again / "packagesite.pkg").read_bytes()
    assert catalogue_digest("x", one) == catalogue_digest("x", again)
    assert catalogue_digest("x", one) != catalogue_digest("x", other)


def test_a_directory_pkg_could_not_use_is_refused_saying_what_to_do(tmp_path):
    with pytest.raises(UsageError, match="x: .*/gone is not a directory on this host.*x.enabled = false"):
        catalogue_digest("x", tmp_path / "gone")
    (tmp_path / "bare" / "All").mkdir(parents=True)
    with pytest.raises(UsageError, match="has no pkg catalogue.*dsynth rebuild-repository.*pkg repo"):
        catalogue_digest("x", tmp_path / "bare")
    (tmp_path / "bare" / "packagesite.pkg").write_text("not an archive")
    with pytest.raises(UsageError, match="x: cannot read packagesite.yaml from"):
        catalogue_digest("x", tmp_path / "bare")


# -- the base id ---------------------------------------------------------------------


def test_without_repositories_the_base_inputs_are_what_they_were(config_with):
    """An extra key would change every base id, and every env's next rebase
    would provision again for nothing."""
    for config in (config_with(), config_with({})):
        assert set(provisioned_base_inputs(config, ARCHIVE)) == {
            "schema", "asset", "archive_sha256", "bootstrap_packages", "required_packages",
            "required_commands", "python_packages", "python_commands", "runtime_profile",
            "optional_packages", "helper_signature",
        }


def test_the_base_id_follows_the_table_and_the_local_catalogues(config_with, packages):
    config = config_with(local(packages))
    first = provisioned_base_id(config, ARCHIVE)

    catalogue(packages, "jq", "py312-fastapi")
    assert provisioned_base_id(config, ARCHIVE) == first, "same packages, catalogue rebuilt"

    catalogue(packages, "jq", "py312-fastapi", "git")
    changed = provisioned_base_id(config, ARCHIVE)
    ranked = provisioned_base_id(replace(config, pkg_repositories=local(packages, priority=5)), ARCHIVE)
    unset = provisioned_base_id(replace(config, pkg_repositories={}), ARCHIVE)
    assert len({first, changed, ranked, unset}) == 4


def test_only_enabled_local_repositories_are_read(config_with, tmp_path):
    config = config_with({
        "web": {"url": "https://b.example"},
        "off": {"url": f"file://{tmp_path}/gone", "enabled": False},
    })
    assert provisioned_base_inputs(config, ARCHIVE)["pkg_repositories"]["catalogues"] == {}


# -- provisioning --------------------------------------------------------------------


class Chroot:
    """Provisioning with every chroot command and mount recorded, not run.

    ``seen`` is the repositories file as each command would have read it.
    """

    def __init__(self, monkeypatch, root: Path) -> None:
        self.root = root
        self.calls: list[tuple[dict[str, str], list[str]]] = []
        self.seen: list[str | None] = []
        self.mounts: list[tuple[Path, Path, bool]] = []
        self.events: list[str] = []
        self.failing: set[str] = set()
        self.listed = "  local: {\n    enabled         : yes\n  }\n"
        self.installed = "git-2.56 Avalon\njq-1.8 local\npkg-2.9 local\nold-1 unknown-repository\n"
        self.python = ""
        self.pkg = False
        monkeypatch.setattr(chroot.subprocess, "run", self.run)
        monkeypatch.setattr(provision, "command_exists",
                            lambda _root, command: self.pkg if command == "pkg-static" else True)
        monkeypatch.setattr(provision, "prepare_root_runtime", lambda _config, _root: [])
        monkeypatch.setattr(provision, "mount_null_checked", self.mount)
        monkeypatch.setattr(provision, "unmount_targets", self.unmount)
        monkeypatch.setattr(provision, "unmount_under", lambda _root: None)
        monkeypatch.setattr(provision, "mounts_under", lambda _root: [])
        monkeypatch.setattr(provision, "write_helper_scripts", lambda _root: None)

    def mount(self, source, target, *, read_only=False):
        target.mkdir(parents=True)
        self.mounts.append((source, target, read_only))
        self.events.append("mount")
        return True

    def unmount(self, targets):
        self.events.append("unmount " + " ".join(str(t.relative_to(self.root)) for t in targets))

    def run(self, command, *, text=True, check=False, capture_output=False):
        assert command[:4] == ["chroot", str(self.root), "/usr/bin/env", "-i"], command
        rest = command[4:]
        split = next(i for i, word in enumerate(rest) if "=" not in word)
        argv = rest[split:]
        self.calls.append((dict(word.split("=", 1) for word in rest[:split]), argv))
        conf = self.root / "var/tmp/pkgconf/repos.conf"
        self.seen.append(conf.read_text() if conf.exists() else None)
        name = self.name(argv)
        self.events.append(name)
        if name in self.failing:
            return subprocess.CompletedProcess(command, 1, "", "pkg: it broke\n")
        if name == "make pkg-bootstrap":
            self.pkg = True
        # Without capture_output the output goes to the log, as for real.
        out = {"-vv": VV.format(extra=self.listed), "query": self.installed,
               "python3": self.python}.get(name, "") if capture_output else None
        return subprocess.CompletedProcess(command, 0, out, "")

    @staticmethod
    def name(argv: list[str]) -> str:
        if argv[0] != "pkg-static":
            return "make pkg-bootstrap" if "make pkg-bootstrap" in " ".join(argv) else argv[0]
        words = argv[1:]
        while words[0] == "-o":
            words = words[2:]
        return words[0]

    def pkg_calls(self) -> list[list[str]]:
        return [argv for _env, argv in self.calls if argv[0] == "pkg-static"]


@pytest.fixture
def fake(monkeypatch, tmp_path) -> Chroot:
    return Chroot(monkeypatch, tmp_path / "root")


def provision_base(config, fake: Chroot) -> None:
    fake.python = config.runtime_profile.python
    BaseProvisioner(config).bootstrap(fake.root)


def test_provisioning_mounts_the_directory_and_points_every_pkg_at_the_file(config_with, fake, packages):
    config = config_with({"Avalon": {"priority": 10}, **local(packages)}, pkg_options=["A=b"])
    provision_base(config, fake)

    assert fake.mounts == [(packages, fake.root / "var/tmp/r/0", True)]
    prefix = ["pkg-static", "-o", "A=b", "-o", REPOS_DIR]
    assert fake.pkg_calls() and all(argv[:5] == prefix for argv in fake.pkg_calls())
    [bootstrap] = [env for env, argv in fake.calls if fake.name(argv) == "make pkg-bootstrap"]
    assert bootstrap["REPOS_DIR"] == REPOS_DIR.removeprefix("REPOS_DIR=")
    assert bootstrap["A"] == "b"
    read = {seen for seen, (_env, argv) in zip(fake.seen, fake.calls)
            if fake.name(argv) == "make pkg-bootstrap" or argv[0] == "pkg-static"}
    assert read == {repos_conf(config.pkg_repositories)}
    # The mount comes before any command, and its target is unmounted.
    assert fake.events[0] == "mount"
    assert fake.events[-1] == "unmount var/tmp/r/0"


def test_provisioning_leaves_nothing_of_it_in_the_base(config_with, fake, packages):
    provision_base(config_with(local(packages)), fake)
    assert list((fake.root / "var/tmp").iterdir()) == []


def test_unset_provisioning_does_nothing_new(config_with, fake):
    config = config_with()
    provision_base(config, fake)
    assert fake.mounts == []
    assert set(fake.seen) == {None}
    assert not [argv for argv in fake.pkg_calls() if "-o" in argv]
    assert not [event for event in fake.events if event in ("-vv", "query")]
    assert not any("REPOS_DIR" in env for env, _argv in fake.calls)


def test_a_failing_update_stops_naming_the_setting(config_with, fake, packages):
    """pkg installs nothing while one repository cannot be read, whichever
    repository has the package."""
    fake.failing.add("update")
    with pytest.raises(ProvisionError, match=re.escape(
            "pkg update -f failed (exit 1); dev_env.pkg_repositories in use: local")):
        provision_base(config_with(local(packages)), fake)
    assert "install" not in fake.events


def test_a_failing_pkg_bootstrap_names_the_setting(config_with, fake, packages):
    fake.failing.add("make pkg-bootstrap")
    with pytest.raises(ProvisionError, match=re.escape(
            "failed to bootstrap pkg inside the chroot; dev_env.pkg_repositories in use: local")):
        provision_base(config_with(local(packages)), fake)


def test_the_new_abi_hint_offers_a_repository(config_with, fake):
    fake.failing.add("make pkg-bootstrap")
    with pytest.raises(ProvisionError, match="add a repository that has them with dev_env.pkg_repositories"):
        provision_base(config_with(), fake)


def test_a_misspelled_name_with_no_url_stops_before_any_install(config_with, fake, packages):
    config = config_with({"Avlon": {"priority": 10}, **local(packages)})
    with pytest.raises(ProvisionError, match=r"Avlon: pkg has no repository Avlon.*pkg lists: Avalon, local"):
        provision_base(config, fake)
    assert "install" not in fake.events and "update" not in fake.events


def test_pkg_not_answering_is_an_error(config_with, fake, packages):
    fake.failing.add("-vv")
    with pytest.raises(ProvisionError, match="pkg -vv failed .exit 1.*it broke"):
        provision_base(config_with(local(packages)), fake)


def test_the_log_names_what_came_from_the_added_repositories(config_with, fake, packages, capsys):
    provision_base(config_with({"Avalon": {"priority": 10}, **local(packages)}), fake)
    err = capsys.readouterr().err
    assert "2 package(s) came from local\n" in err
    assert "INFO: from local: jq-1.8 pkg-2.9\n" in err
    assert "came from Avalon" not in err


def test_the_log_names_the_repositories_but_not_their_urls(config_with, fake, packages, capsys):
    """A url can carry a password."""
    table = {**local(packages), "web": {"url": "https://user:secret@b.example"}}
    fake.listed += "  web: {\n  }\n"
    provision_base(config_with(table), fake)
    err = capsys.readouterr().err
    assert "INFO: every pkg call reads dev_env.pkg_repositories: local, web\n" in err
    assert "secret" not in err


def test_a_failing_query_does_not_cost_the_base(config_with, fake, packages, capsys):
    fake.failing.add("query")
    provision_base(config_with(local(packages)), fake)
    assert "WARN: cannot tell which packages came from dev_env.pkg_repositories" in capsys.readouterr().err


# -- the base that comes out ------------------------------------------------------------


@pytest.fixture
def prepare(monkeypatch):
    """BaseProvisioner.prepare with the chroot work replaced by ``during``."""
    def _prepare(config, during=lambda: None):
        monkeypatch.setattr(BaseProvisioner, "extract_archive", lambda self, path, root: None)
        monkeypatch.setattr(BaseProvisioner, "bootstrap", lambda self, root: during())
        return BaseProvisioner(config).prepare(ARCHIVE)

    return _prepare


def test_metadata_records_the_repositories_and_their_catalogues(config_with, prepare, packages):
    table = {"Avalon": {"priority": 10}, **local(packages)}
    prepared = prepare(config_with(table))
    recorded = json.loads(prepared.metadata_path.read_text())["pkg_repositories"]
    assert recorded == {"repositories": table, "catalogues": {"local": catalogue_digest("x", packages)}}


def test_metadata_without_repositories_does_not_mention_them(config_with, prepare):
    assert "pkg_repositories" not in json.loads(prepare(config_with()).metadata_path.read_text())


def test_a_repository_that_changes_meanwhile_gives_an_error_and_no_base(config_with, prepare, packages):
    config = config_with(local(packages))
    with pytest.raises(ProvisionError, match="changed while the base was provisioned.*run this again"):
        prepare(config, during=lambda: catalogue(packages, "something-else"))
    assert list(config.provisioned_bases_dir.iterdir()) == []


# -- create ------------------------------------------------------------------------------


def test_create_refuses_an_unusable_repository_before_the_env_exists(config_with, tmp_path, monkeypatch):
    from dports_dev_env.store import EnvironmentStore

    config = config_with(local(tmp_path / "gone"))
    monkeypatch.setattr(builder_mod.EnvironmentBuilder, "validate", lambda self: None)
    monkeypatch.setattr(builder_mod, "select_world",
                        lambda _config: pytest.fail("chose a world for an env it cannot provision"))
    options = builder_mod.CreateOptions(
        name="e", target="@2026Q4", origin=None, delta_root=tmp_path, tool_root=tmp_path,
        backend="chroot", freebsd_branch=None, dports_branch="staged", allow_dirty=False,
        no_initial_compose=True, oracle_profile="off")
    with pytest.raises(UsageError, match="dev_env.pkg_repositories.local: .*/gone is not a directory"):
        builder_mod.EnvironmentBuilder(config, EnvironmentStore(config), options).create()
    assert list(config.envs_dir.iterdir()) == []
