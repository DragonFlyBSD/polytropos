"""Which DragonFly world an env is built on (poly-vc4s, poly-lab1).

A chroot runs on the host's kernel, which runs an older world but not a
newer one, so by default the world matches the host's version, read from
uname -r. dev_env.world overrides that ("latest", or a version X.Y), and
--asset overrides both for one command. Names are ordered by what they
say, version first, not as strings.
"""

from __future__ import annotations

import http.client
from pathlib import Path

import pytest

from dports_dev_env import base, builder as builder_mod
from dports_dev_env.base import WorldChoice, choose_world, parse_world_asset, world_is_older
from dports_dev_env.errors import ConfigError, ProvisionError, UsageError


def name(date: str, branch: str, version: str, tail: str = "-1-g0123456789") -> str:
    return f"DragonFly-x86_64-{date}-{branch}-v{version}{tail}.world.tar.gz"


DEV65 = name("20261216", "DEV", "6.5.0", "-2498-gc60b3b8755")
DEV67 = name("20261219", "DEV", "6.7.0", "-24-g8b3aa887cd")
REL66 = name("20261218", "REL", "6.6.0rc1", "-3-gabcdef0123")
REL64 = name("20261219", "REL", "6.4.3", "")  # a point release built the same day


# -- names --------------------------------------------------------------------------


@pytest.mark.parametrize("asset, branch, version, date, commits", [
    (DEV67, "DEV", (6, 7, 0), "20261219", 24),
    (REL66, "REL", (6, 6, 0), "20261218", 3),
    (REL64, "REL", (6, 4, 3), "20261219", 0),
    # newvers.sh's own form, dots for dashes
    ("DragonFly-x86_64-20261213-DEV-v6.5.0.2433.g64d08e.world.tar.gz", "DEV", (6, 5, 0), "20261213", 2433),
])
def test_a_name_says_its_version_date_and_commits(asset, branch, version, date, commits):
    world = parse_world_asset(asset)
    assert world is not None
    assert (world.branch, world.version, world.date, world.commits) == (branch, version, date, commits)


@pytest.mark.parametrize("asset", [
    "DragonFly-x86_64-20261219-DEV-something.world.tar.gz",
    "DragonFly-x86_64-2026121-DEV-v6.7.0-1-g01.world.tar.gz",
    "DragonFly-x86_64-20261219-DEV-v6.7.0-1-g01.iso.bz2",
])
def test_a_name_in_another_form_does_not_parse(asset):
    assert parse_world_asset(asset) is None


def newest(assets: list[str]) -> str:
    return choose_world(assets, "latest", "6.7-DEVELOPMENT").asset


def test_commit_counts_compare_as_numbers():
    # 2026-12-18 on Avalon: as strings -7 came last, so it was "latest".
    day = [name("20261218", "DEV", "6.7.0", f"-{n}-g0123456789") for n in (7, 11, 15)]
    assert newest(day) == day[2]


def test_within_a_version_a_later_date_beats_a_higher_count():
    earlier = name("20261218", "DEV", "6.7.0", "-99-g0123456789")
    later = name("20261219", "DEV", "6.7.0", "-1-g0123456789")
    assert newest([later, earlier]) == later


def test_a_higher_version_beats_a_later_date():
    assert newest([REL64, DEV67, REL66]) == DEV67
    assert newest([name("20261219", "DEV", "6.5.0"), name("20261201", "DEV", "6.7.0")]) \
        == name("20261201", "DEV", "6.7.0")


def test_older_is_by_the_parsed_name():
    assert world_is_older(DEV65, DEV67) and not world_is_older(DEV67, DEV65)
    assert not world_is_older(DEV67, DEV67)
    # Unknown order, no claim: "unknown" is what rebase has for a base
    # whose metadata is gone.
    assert not world_is_older(DEV65, "unknown")
    assert not world_is_older("DragonFly-x86_64-x.world.tar.gz", DEV67)


# -- dev_env.world ------------------------------------------------------------------


LISTED = [DEV65, REL66, DEV67, REL64]


@pytest.mark.parametrize("release, chosen", [
    ("6.6-RELEASE", REL66),
    ("6.7-DEVELOPMENT", DEV67),
    ("6.5-DEVELOPMENT", DEV65),
    ("6.4-RELEASE", REL64),
])
def test_host_is_the_newest_world_of_the_host_version(release, chosen):
    choice = choose_world(LISTED, "host", release)
    assert choice.asset == chosen
    assert f"the host's version (uname -r {release})" in choice.reason


def test_host_falls_back_to_the_newest_older_version_and_says_so():
    # Today: Avalon has no release worlds, so a 6.6 host gets 6.5-DEV.
    choice = choose_world([DEV65, DEV67], "host", "6.6-RELEASE")
    assert choice.asset == DEV65
    assert "the newest 6.5 world: none is listed for the host's 6.6" in choice.reason


def test_host_never_picks_a_newer_version():
    with pytest.raises(ProvisionError, match=r"no world for this host's 6\.4 .*the listing has 6\.5, 6\.7"):
        choose_world([DEV65, DEV67], "host", "6.4-RELEASE")


@pytest.mark.parametrize("system, release", [
    ("Darwin", "23.6.0"),
    ("Linux", "5.15.0-91-generic"),
    ("FreeBSD", "14.1-RELEASE"),  # parses, but is no DragonFly version
    ("DragonFly", "6.6"),
])
def test_host_on_a_host_that_is_not_dragonfly_names_the_setting(system, release):
    with pytest.raises(ConfigError, match='dev_env.world = "host" reads the DragonFly version'):
        choose_world(LISTED, "host", release, system)


def test_latest_ignores_the_host():
    choice = choose_world(LISTED, "latest", "6.4-RELEASE")
    assert choice.asset == DEV67
    assert 'dev_env.world = "latest"' in choice.reason


def test_a_version_is_the_newest_world_of_it():
    choice = choose_world(LISTED + [name("20261210", "DEV", "6.7.0")], "6.7", "6.4-RELEASE")
    assert choice.asset == DEV67
    assert choice.reason == 'the newest 6.7 world (dev_env.world = "6.7")'


def test_a_version_with_no_world_is_refused_naming_what_is_listed():
    with pytest.raises(ProvisionError, match=r'"6\.9", but no 6\.9 world is listed; the listing has 6\.4, 6\.5, 6\.6, 6\.7'):
        choose_world(LISTED, "6.9", "6.7-DEVELOPMENT")


def test_names_that_do_not_parse_are_left_out():
    odd = "DragonFly-x86_64-20991231-DEV-whatever.world.tar.gz"
    assert choose_world([odd, DEV65], "latest", "6.7-DEVELOPMENT").asset == DEV65
    with pytest.raises(ProvisionError, match="could not locate"):
        choose_world([odd], "latest", "6.7-DEVELOPMENT")


@pytest.mark.parametrize("failure", [
    OSError("no route to host"),
    http.client.IncompleteRead(b"<html>"),
])
def test_a_listing_that_fails_is_an_error_not_a_traceback(monkeypatch, failure):
    config = type("C", (), {"world": "latest", "avalon_releases_url": "https://avalon.example/r/"})()

    def fail(config):
        raise failure

    monkeypatch.setattr(base, "list_world_assets", fail)
    with pytest.raises(ProvisionError, match="cannot list https://avalon.example/r/"):
        base.select_world(config)


def test_select_world_reads_the_listing_and_uname(monkeypatch):
    config = type("C", (), {"world": "host", "avalon_releases_url": "https://avalon.example/r/"})()
    monkeypatch.setattr(base, "list_world_assets", lambda config: [DEV65, DEV67])
    uname = {"sysname": "DragonFly", "release": "6.5-DEVELOPMENT"}
    monkeypatch.setattr(base.os, "uname", lambda: type("U", (), uname)())
    assert base.select_world(config).asset == DEV65
    uname["sysname"] = "FreeBSD"
    with pytest.raises(ConfigError):
        base.select_world(config)


# -- the setting --------------------------------------------------------------------


@pytest.fixture
def config_with(set_setting, tmp_path):
    def _load(world: str | None):
        from dports_dev_env.config import load_config

        set_setting("dev_env.cache_root", str(tmp_path / "cache"))
        if world is not None:
            set_setting("dev_env.world", world)
        return load_config()

    return _load


def test_the_default_is_host(config_with):
    assert config_with(None).world == "host"


@pytest.mark.parametrize("value", ["host", "latest", "6.6", "6.10"])
def test_these_values_load(config_with, value):
    assert config_with(value).world == value


@pytest.mark.parametrize("value", ["6", "dev", "6.7.0", "v6.7", "Host", ""])
def test_other_values_are_refused_when_the_config_loads(config_with, value):
    with pytest.raises(ConfigError, match=r"dev_env\.world: .* is not \"host\", \"latest\" or a version X\.Y"):
        config_with(value)


# -- create -------------------------------------------------------------------------


@pytest.fixture
def create(config_with, tmp_path, monkeypatch):
    """create() with validation and the freebsd ref stubbed: what is under
    test is that the world is chosen before the env exists."""
    from dports_dev_env.builder import CreateOptions, EnvironmentBuilder
    from dports_dev_env.store import EnvironmentStore

    def _create(asset: str | None = None):
        config = config_with(None)
        options = CreateOptions(
            name="e", target="@2026Q4", origin=None, delta_root=tmp_path,
            tool_root=tmp_path, backend="chroot", freebsd_branch=None,
            dports_branch="staged", allow_dirty=False, no_initial_compose=True,
            oracle_profile="off", asset=asset,
        )
        made = EnvironmentBuilder(config, EnvironmentStore(config), options)
        monkeypatch.setattr(made, "validate", lambda: None)
        built: list[str] = []

        def build(state):
            built.append(made.world_asset)
            return state

        monkeypatch.setattr(made, "build", build)
        made.create()
        return made, built

    return _create


def test_create_builds_on_the_chosen_world(create, monkeypatch, capsys):
    monkeypatch.setattr(builder_mod, "select_world", lambda config: WorldChoice(DEV65, "the reason"))
    made, built = create()
    assert built == [DEV65]
    assert f"{DEV65}: the reason" in capsys.readouterr().err


def test_create_that_cannot_choose_a_world_creates_nothing(create, monkeypatch, tmp_path):
    def refuse(config):
        raise ProvisionError("no world for this host's 6.4")

    monkeypatch.setattr(builder_mod, "select_world", refuse)
    with pytest.raises(ProvisionError, match="no world"):
        create()
    assert not (tmp_path / "cache" / "envs" / "e").exists()


def test_create_asset_is_used_without_the_listing(create, monkeypatch, capsys):
    def unused(config):
        raise AssertionError("the listing is not read when --asset is given")

    monkeypatch.setattr(builder_mod, "select_world", unused)
    monkeypatch.setattr(builder_mod, "published_world_sha256", lambda config, asset: "a" * 64)
    made, built = create(asset=DEV67)
    assert built == [DEV67]
    assert f"{DEV67}: as --asset asked" in capsys.readouterr().err


def test_create_asset_that_avalon_lacks_creates_nothing(create, monkeypatch, tmp_path):
    def missing(config, asset):
        raise FileNotFoundError(asset)

    monkeypatch.setattr(builder_mod, "published_world_sha256", missing)
    with pytest.raises(UsageError, match="neither cached in .* nor published at"):
        create(asset=DEV67)
    assert not (tmp_path / "cache" / "envs" / "e").exists()


def test_create_asset_cached_needs_no_avalon(create, monkeypatch, tmp_path):
    def missing(config, asset):
        raise AssertionError("a cached archive is not looked up")

    monkeypatch.setattr(builder_mod, "published_world_sha256", missing)
    archives = tmp_path / "cache" / "bases" / "archives"
    archives.mkdir(parents=True)
    (archives / DEV67).write_bytes(b"world")
    _, built = create(asset=DEV67)
    assert built == [DEV67]


def test_a_malformed_create_asset_is_refused_by_validate(config_with, tmp_path):
    from dports_dev_env.builder import CreateOptions, EnvironmentBuilder
    from dports_dev_env.store import EnvironmentStore

    config = config_with(None)
    options = CreateOptions(
        name="e", target="@2026Q4", origin=None, delta_root=Path("/nonexistent"),
        tool_root=Path("/nonexistent"), backend="chroot", freebsd_branch=None,
        dports_branch="staged", allow_dirty=False, no_initial_compose=True,
        oracle_profile="off", asset="../" + DEV67,
    )
    with pytest.raises(UsageError, match="not a DragonFly world asset name"):
        EnvironmentBuilder(config, EnvironmentStore(config), options).validate()


def test_create_and_rebase_take_asset_on_the_command_line():
    from dports_dev_env.cli import build_parser

    parser = build_parser()
    assert parser.parse_args(["create", "--target", "@2026Q4", "--asset", DEV67]).asset == DEV67
    assert parser.parse_args(["rebase", "--asset", DEV67, "e"]).asset == DEV67
