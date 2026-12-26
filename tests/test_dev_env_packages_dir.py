"""dev_env.packages_dir: an env's packages in another host directory (poly-pc97).

The directory is mounted where dsynth has always built, so the risks are a
mount that is missing or shows something else: dsynth would then build into
another directory without a word. The directories, the renames, the store and
every function above the mount(8), umount(8) and fstat(1) calls are real.
Those three are faked, with DragonFly's rule that a directory mounted
somewhere cannot be renamed (nullfs marks its source, vfs_syscalls.c refuses;
seen on HAMMER2 and tmpfs).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from dports_dev_env import builder, cli, mounts, packages, runtime
from dports_dev_env.builder import CreateOptions, EnvironmentBuilder
from dports_dev_env.config import load_config
from dports_dev_env.dsynth import host_packages_dir, write_dsynth_config
from dports_dev_env.errors import ConfigError, ProvisionError, StateError, UsageError
from dports_dev_env.session import EnvironmentSession
from dports_dev_env.store import EnvironmentStore

IN_ENV = "work/dsynth/packages"


def ident(path: Path) -> tuple[int, int]:
    return path.stat().st_dev, path.stat().st_ino


class Host:
    """The mount table and the process list."""

    def __init__(self, monkeypatch) -> None:
        #: target, source, and the directory the source was at mount time
        self.table: list[tuple[Path, str, tuple[int, int]]] = []
        self.holders: list[str] = []
        self.stuck: set[Path] = set()
        self.commands: list[list[str]] = []
        #: Called with each command before it runs.
        self.hook = lambda cmd: None
        monkeypatch.setattr(mounts.subprocess, "run", self.run)
        monkeypatch.setattr(mounts.shutil, "which", lambda name: f"/usr/bin/{name}")
        monkeypatch.setattr(mounts.time, "sleep", lambda seconds: None)
        for module in (runtime, builder):
            monkeypatch.setattr(module, "check_mount_target_length", lambda target: None)
        for module in (runtime, packages):
            monkeypatch.setattr(module, "same_directory", self.same_directory)
        real = Path.rename

        def rename(path, target):
            if any(shows == ident(path) for _at, _source, shows in self.table):
                raise OSError(22, "Invalid argument")
            return real(path, target)
        monkeypatch.setattr(Path, "rename", rename)

    def run(self, cmd, **kw):
        self.commands.append(cmd)
        self.hook(cmd)
        out, rc = "", 0
        if cmd == ["mount"]:
            out = "".join(f"{source} on {target} (null, local)\n" for target, source, _ in self.table)
        elif cmd == ["fstat"]:
            out = "USER CMD PID FD PATH INUM MODE SZ|DV R/W\n" + "".join(self.holders)
        elif cmd[0] in ("mount_null", "mount_procfs"):
            source, target = cmd[-2:]
            self.mount(source, Path(target))
        elif cmd[0] == "umount":
            rc = self.umount(Path(cmd[1]))
        else:
            assert cmd[0] in ("fstat", "chflags"), cmd
        return SimpleNamespace(returncode=rc, stdout=out, stderr="")

    def mount(self, source: str, target: Path) -> None:
        shows = ident(Path(source)) if os.path.isabs(source) else (0, 0)
        self.table.append((target.resolve(), source, shows))

    def umount(self, target: Path) -> int:
        on = [entry for entry in self.table if entry[0] == target.resolve()]
        if not on or target.resolve() in self.stuck:
            return 1
        self.table.remove(on[-1])
        return 0

    def shows(self, target: Path) -> tuple[int, int] | None:
        found = [shows for at, _source, shows in self.table if at == target.resolve()]
        return found[-1] if found else None

    def same_directory(self, a: Path, b: Path) -> bool:
        try:
            return (self.shows(a) or ident(a)) == ident(b)
        except OSError:
            return False

    def holder(self, cmd: str, pid: int, path: Path) -> None:
        self.holders.append(f"root {cmd} {pid} wd {path.resolve()} 1 drwxr-xr-x 1 r\n")


class World:
    def __init__(self, tmp_path: Path, monkeypatch, set_setting, capsys, host: Host) -> None:
        self.host, self.capsys, self.monkeypatch = host, capsys, monkeypatch
        self.set_setting = set_setting
        self.disk = tmp_path / "disk2"
        set_setting("dev_env.cache_root", str(tmp_path / "cache"))
        set_setting("dev_env.host_distdir", str(tmp_path / "distfiles"))
        self.use(self.disk)
        base = self.config.provisioned_bases_dir / "abc"
        (base / "root").mkdir(parents=True)
        (base / "ready").touch()
        monkeypatch.setattr(cli, "require_root", lambda: None)
        self.fake_build(base / "root")

    def use(self, packages_dir: Path | None) -> None:
        self.set_setting("dev_env.packages_dir", str(packages_dir or ""))
        self.config = load_config()
        self.store = EnvironmentStore(self.config)

    def fake_build(self, base_root: Path) -> None:
        """What create does besides mounting and saving the state."""
        monkeypatch = self.monkeypatch
        for name in ("RepoCache", "link_ports_tree", "write_shell_rc", "GeneratorVenvCache"):
            monkeypatch.setattr(builder, name, MagicMock())
        monkeypatch.setattr(builder, "ensure_base_archive", lambda config, asset: None)
        monkeypatch.setattr(builder, "BaseProvisioner", lambda config: SimpleNamespace(
            prepare=lambda archive: SimpleNamespace(id="abc", root=base_root)))
        for name in ("validate", "resolve_world"):
            monkeypatch.setattr(EnvironmentBuilder, name, lambda self: None)
        #: What dsynth's directory showed when its configuration was written.
        self.at_config: list[tuple[int, int] | None] = []

        def config_written(config, state):
            self.at_config.append(self.host.shows(state.root_dir / IN_ENV))
            write_dsynth_config(config, state)
        monkeypatch.setattr(builder, "write_dsynth_config", config_written)

    def create(self, name: str = "e") -> str:
        self.capsys.readouterr()
        options = CreateOptions(
            name=name, target="@2026Q4", origin=None, delta_root=Path("/d"), tool_root=Path("/t"),
            backend="chroot", freebsd_branch=None, dports_branch="staged", allow_dirty=False,
            no_initial_compose=True, oracle_profile="off")
        result = EnvironmentBuilder(self.config, self.store, options).create()
        assert result.exit_code == 0
        link = self.store.writable_dir(name) / "work" / "DeltaPorts"
        link.symlink_to("ports-main")
        out = self.capsys.readouterr()
        return out.out + out.err

    def at(self, name: str = "e") -> Path:
        """Where dsynth finds its packages in the mounted env."""
        return self.store.root_dir(name) / IN_ENV

    def builds_into(self, directory: Path, name: str = "e") -> bool:
        return self.host.shows(self.at(name)) == ident(directory)

    def enter(self, name: str = "e") -> None:
        EnvironmentSession(self.config, self.store).ensure_root_mounted(
            self.store.env_dir(name), self.store.load(name))

    def unmount(self, name: str = "e") -> None:
        assert mounts.unmount_under(self.store.env_dir(name))
        assert self.host.shows(self.at(name)) is None

    def fill(self, *names: str, env: str = "e") -> Path:
        """Packages and a catalogue, where the env's dsynth would put them."""
        directory = host_packages_dir(self.store.load(env))
        (directory / "All").mkdir(parents=True, exist_ok=True)
        for name in names:
            (directory / "All" / name).write_text(name)
        (directory / "packagesite.pkg").write_text("catalogue")
        return directory

    def run(self, *argv: str) -> tuple[int, str]:
        self.capsys.readouterr()
        with pytest.raises(SystemExit) as exit_:
            cli.main(list(argv))
        out = self.capsys.readouterr()
        return exit_.value.code, out.out + out.err

    def ok(self, *argv: str) -> str:
        code, output = self.run(*argv)
        assert code == 0, output
        return output

    def refused(self, *argv: str) -> str:
        before, table = tree(self.disk), list(self.host.table)
        code, output = self.run(*argv)
        assert code == 1, output
        assert (tree(self.disk), self.host.table) == (before, table)
        return output


def tree(directory: Path) -> dict[str, int]:
    return {str(path.relative_to(directory)): path.lstat().st_ino for path in directory.rglob("*")}


@pytest.fixture
def host(monkeypatch) -> Host:
    return Host(monkeypatch)


@pytest.fixture
def world(tmp_path, monkeypatch, set_setting, capsys, host) -> World:
    return World(tmp_path, monkeypatch, set_setting, capsys, host)


# -- the setting -------------------------------------------------------------


def test_unset_is_the_default_and_keeps_the_packages_in_the_env(world):
    world.use(None)
    assert world.config.packages_dir is None
    world.create()

    state = world.store.load("e")
    assert state.packages_dir is None
    assert host_packages_dir(state) == world.store.writable_dir("e") / IN_ENV
    assert world.host.shows(world.at()) is None
    assert {at for at, _, _ in world.host.table} <= runtime.env_mount_targets(state.root_dir)
    assert not world.disk.exists()


@pytest.mark.parametrize("below", ["", "x", "../envs/x"])
def test_a_directory_among_the_envs_is_refused(world, below):
    with pytest.raises(ConfigError, match="dev_env.packages_dir must be outside"):
        world.use(world.config.envs_dir / below)


def test_a_link_into_the_envs_is_refused(world, tmp_path):
    world.config.envs_dir.mkdir(parents=True)
    (tmp_path / "link").symlink_to(world.config.envs_dir)
    with pytest.raises(ConfigError, match="dev_env.packages_dir must be outside"):
        world.use(tmp_path / "link")


def test_a_relative_directory_is_refused(world):
    with pytest.raises(ConfigError, match="dev_env.packages_dir must be absolute"):
        world.use(Path("packages"))


# -- create and mount --------------------------------------------------------


def test_create_mounts_the_directory_before_dsynth_is_configured(world):
    output = world.create()

    directory = world.disk / "e" / "packages"
    assert world.at_config == [ident(directory)]
    assert world.builds_into(directory)
    assert world.store.load("e").packages_dir == world.disk / "e"
    assert "earlier" not in output


def test_two_envs_get_two_directories(world):
    world.create("e")
    world.create("f")
    assert world.builds_into(world.disk / "e" / "packages", "e")
    assert world.builds_into(world.disk / "f" / "packages", "f")


def test_the_inside_of_the_env_is_the_same_either_way(world):
    world.create("e")
    world.use(None)
    world.create("f")
    ini = [(world.store.root_dir(name) / "etc/dsynth/dsynth.ini").read_text().replace(f"{name}", "")
           for name in ("e", "f")]
    assert "Directory_packages= /work/dsynth/packages\n" in (
        world.store.root_dir("e") / "etc/dsynth/dsynth.ini").read_text()
    assert ini[0].replace("f", "") == ini[1].replace("e", "")


def test_the_mount_is_back_after_an_unmount(world):
    world.create()
    world.unmount()
    world.enter()
    assert world.builds_into(world.disk / "e" / "packages")

    # Only this one gone: the rest of the env is mounted, and stays.
    world.host.umount(world.at())
    table = list(world.host.table)
    world.enter()
    assert world.builds_into(world.disk / "e" / "packages")
    assert world.host.table[:-1] == table


def test_a_changed_setting_does_not_move_an_existing_env(world, tmp_path):
    world.create("e")
    for changed in (tmp_path / "disk3", None):
        world.use(changed)
        world.unmount("e")
        world.enter("e")
        assert world.builds_into(world.disk / "e" / "packages", "e")
    world.create("f")
    world.use(world.disk)
    world.enter("f")
    assert world.host.shows(world.at("f")) is None


def test_a_missing_directory_is_an_error_not_an_empty_one(world):
    world.create()
    world.unmount()
    (world.disk / "e").rename(world.disk / "away")
    with pytest.raises(StateError, match="disk is not mounted, or a restore was interrupted"):
        world.enter()
    assert not (world.disk / "e").exists()


def test_a_session_refuses_another_directory_there(world, tmp_path):
    world.create()
    world.host.umount(world.at())
    (tmp_path / "other").mkdir()
    world.host.mount(str(tmp_path / "other"), world.at())
    with pytest.raises(StateError, match="does not show .*unmount it and run this again"):
        world.enter()


def test_a_place_that_cannot_be_used_leaves_no_env(world):
    world.disk.write_text("a file")
    with pytest.raises(UsageError, match="cannot make .*disk2/e/packages"):
        world.create()
    assert not world.store.env_dir("e").exists()


def test_a_name_too_long_to_mount_leaves_no_env(world, monkeypatch):
    def too_long(target):
        raise ProvisionError(f"mount target too long: {target}")
    monkeypatch.setattr(builder, "check_mount_target_length", too_long)
    with pytest.raises(ProvisionError, match="too long: .*/envs/e/root/work/dsynth/packages"):
        world.create()
    assert not world.store.env_dir("e").exists() and not world.disk.exists()


def test_env_json_without_the_record_is_an_env_with_its_packages_inside(world):
    world.create()
    path = world.store.env_dir("e") / "env.json"
    data = json.loads(path.read_text())
    assert data.pop("packages_dir") == str(world.disk / "e")
    path.write_text(json.dumps(data))
    assert world.store.load("e").packages_dir is None


# -- packages-* --------------------------------------------------------------


def test_the_generations_are_in_the_same_directory(world):
    world.create()
    world.fill("a-1.pkg")
    world.ok("packages-snapshot", "e", "gen1")
    world.ok("packages-publish", "e", "gen1")

    assert os.readlink(world.disk / "e" / "gens" / "served") == "gen1"
    assert (world.disk / "e" / "gens" / "gen1" / "All" / "a-1.pkg").read_text() == "a-1.pkg"
    assert f"in {world.disk / 'e'}\n" in world.ok("packages-list", "e")
    assert not (world.store.writable_dir("e") / "work/dsynth/gens").exists()


def restorable(world) -> Path:
    """Packages a-1 and b-1, with a generation gen1 that has only a-1."""
    world.create()
    world.fill("a-1.pkg")
    world.ok("packages-snapshot", "e", "gen1")
    return world.fill("b-1.pkg")


def test_dsynth_builds_into_the_restored_packages(world):
    directory = restorable(world)
    world.ok("packages-restore", "e", "gen1", "before")
    assert [p.name for p in (directory / "All").iterdir()] == ["a-1.pkg"]
    assert world.builds_into(directory)
    assert len([at for at, _, _ in world.host.table if at == world.at().resolve()]) == 1


def test_a_restore_mounts_nothing_in_an_unmounted_env(world):
    restorable(world)
    world.unmount()
    world.ok("packages-restore", "e", "gen1", "before")
    assert world.host.table == []


def test_a_restore_that_fails_mounts_the_packages_again(world, monkeypatch):
    directory = restorable(world)
    before = ident(directory)
    real = Path.rename

    def rename(self, target):
        if self.name == ".packages.new":
            raise OSError(28, "No space left on device")
        return real(self, target)
    monkeypatch.setattr(Path, "rename", rename)
    assert world.run("packages-restore", "e", "gen1", "before")[0] == 1
    assert ident(directory) == before
    assert world.builds_into(directory)


@pytest.mark.parametrize("mounted", [True, False])
def test_a_session_that_comes_in_during_a_restore_stops_it(world, monkeypatch, mounted):
    directory = restorable(world)
    if not mounted:
        world.unmount()
    before = tree(world.disk)
    real = Path.rename

    def rename(self, target):
        if self.name == "packages":
            world.enter()
        return real(self, target)
    monkeypatch.setattr(Path, "rename", rename)
    code, output = world.run("packages-restore", "e", "gen1", "before")
    assert code == 1 and "Invalid argument" in output
    assert tree(world.disk) == before
    assert world.builds_into(directory)


@pytest.mark.parametrize("own", [True, False])
@pytest.mark.parametrize("slots, says", [(1, "SL00/packages. When"), (3, "SL00/packages and 2 more. When")])
def test_a_crashed_dsynths_mount_of_the_packages_stops_a_restore(world, own, slots, says):
    if not own:
        world.use(None)
    world.create()
    directory = world.fill("a-1.pkg")
    world.ok("packages-snapshot", "e", "gen1")
    for slot in range(slots):
        at = world.store.root_dir("e") / f"work/dsynth/build/SL{slot:02}/packages"
        world.host.mount(str(directory), at)
    before = tree(directory.parent)
    for extra in ((), ("--dry-run",)):
        code, output = world.run("packages-restore", "e", "gen1", "before", *extra)
        assert code == 1 and says in output and "`dsynth cleanup`" in output
    assert tree(directory.parent) == before
    world.ok("packages-snapshot", "e", "gen2")


@pytest.mark.parametrize("extra", [(), ("--dry-run",)])
def test_a_shell_inside_the_packages_stops_a_restore(world, extra):
    restorable(world)
    world.host.holder("bash", 9, world.at() / "All")
    output = world.refused("packages-restore", "e", "gen1", "before", *extra)
    assert "inside" in output and "bash (pid 9); leave it first" in output
    world.ok("packages-snapshot", "e", "gen2")


def test_a_shell_that_comes_in_during_the_copy_stops_it_too(world):
    restorable(world)

    def enters(cmd):
        if world.host.commands.count(["fstat"]) == before + 2 and not world.host.holders:
            world.host.holder("bash", 9, world.at())
    before = world.host.commands.count(["fstat"])
    world.host.hook = enters
    assert "bash (pid 9); leave it first" in world.refused("packages-restore", "e", "gen1", "before")


def test_a_dsynth_inside_the_packages_is_named_once(world):
    restorable(world)
    world.host.holder("dsynth", 42, world.at())
    output = world.refused("packages-restore", "e", "gen1", "before")
    assert "dsynth is running in the env (pid 42)" in output and "leave it first" not in output


def test_a_shell_elsewhere_in_the_env_does_not(world):
    restorable(world)
    world.host.holder("bash", 9, world.store.root_dir("e"))
    world.host.holder("bash", 9, world.store.root_dir("e") / "work/dsynth/packages-old")
    world.ok("packages-restore", "e", "gen1", "before")


def test_a_shell_inside_does_not_matter_where_nothing_is_mounted(world):
    world.use(None)
    world.create()
    world.fill("a-1.pkg")
    world.host.holder("bash", 9, world.at() / "All")
    world.ok("packages-snapshot", "e", "gen1")
    world.ok("packages-restore", "e", "gen1", "before")


def test_a_restore_inside_the_env_leaves_the_mounts_alone(world, tmp_path):
    """Even one made by hand after the check for it."""
    world.use(None)
    world.create()
    world.fill("a-1.pkg")
    world.ok("packages-snapshot", "e", "gen1")
    (tmp_path / "other").mkdir()
    before = world.host.commands.count(["fstat"])

    def mounts_it(cmd):
        if cmd == ["fstat"] and world.host.commands.count(cmd) == before + 2:
            world.host.mount(str(tmp_path / "other"), world.at())
    world.host.hook = mounts_it
    world.ok("packages-restore", "e", "gen1", "before")
    assert world.builds_into(tmp_path / "other")


def test_a_mount_that_stays_stops_a_restore(world):
    restorable(world)
    world.host.stuck = {world.at().resolve()}
    assert "Nothing was changed" in world.refused("packages-restore", "e", "gen1", "before")
    # One round of attempts, not a second one when putting the mount back.
    assert len([cmd for cmd in world.host.commands if cmd[0] == "umount"]) == 3


@pytest.mark.parametrize("where, says", [("", "does not show"), ("All", "other is mounted at")])
def test_any_other_mount_there_is_refused(world, tmp_path, where, says):
    restorable(world)
    (tmp_path / "other").mkdir()
    world.host.mount(str(tmp_path / "other"), world.at() / where)
    assert says in world.refused("packages-snapshot", "e", "gen2")
    assert says in world.refused("packages-restore", "e", "gen1")


# -- destroy, and create again -----------------------------------------------


def test_destroy_leaves_the_directory(world):
    restorable(world)
    world.ok("packages-publish", "e", "gen1")
    before = tree(world.disk)

    # Not refused for the served generation: it stays.
    output = world.ok("destroy", "e", "--yes")

    assert f"they stay: {world.disk / 'e'}" in output
    assert "go with it" not in output
    assert not world.store.env_dir("e").exists()
    assert tree(world.disk) == before


def test_an_env_of_the_same_name_uses_what_was_left_and_says_so(world):
    restorable(world)
    world.ok("destroy", "e", "--yes")
    output = world.create()
    assert f"{world.disk / 'e'} still has the packages of an earlier e" in output
    assert world.builds_into(world.disk / "e" / "packages")
    assert sorted(p.name for p in (world.disk / "e/packages/All").iterdir()) == ["a-1.pkg", "b-1.pkg"]


@pytest.mark.parametrize("gone", ["packages/All/a-1.pkg", "gens/gen1"])
def test_packages_or_generations_alone_are_worth_a_word(world, gone):
    world.create()
    world.fill("a-1.pkg")
    world.ok("packages-snapshot", "e", "gen1")
    world.ok("destroy", "e", "--yes")
    (world.disk / "e" / gone).rename(world.disk / "away")
    assert "packages of an earlier e" in world.create()


def test_an_empty_directory_left_is_not_worth_a_word(world):
    world.create()
    world.ok("destroy", "e", "--yes")
    assert "earlier" not in world.create()


def test_create_refuses_what_an_interrupted_restore_left(world):
    directory = restorable(world)
    world.ok("destroy", "e", "--yes")
    directory.rename(world.disk / "e" / "gens" / "before")
    with pytest.raises(UsageError, match="a restore was interrupted"):
        world.create()
    assert not directory.exists()
    assert not world.store.env_dir("e").exists()


def test_create_refuses_a_link_in_place_of_the_packages(world, tmp_path):
    (world.disk / "e").mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    (world.disk / "e" / "packages").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(UsageError, match="is a symlink"):
        world.create()
    assert not world.store.env_dir("e").exists()


# -- where the agent looks ---------------------------------------------------


def test_path_packages_prints_the_directory(world):
    world.create("e")
    world.use(None)
    world.create("f")
    assert world.ok("path", "e", "--packages") == f"{world.disk / 'e' / 'packages'}\n"
    assert world.ok("path", "f", "--packages") == f"{world.store.writable_dir('f') / IN_ENV}\n"
    assert world.ok("path", "e", "--writable") == f"{world.store.writable_dir('e')}\n"
    assert world.run("path", "e", "--writable", "--packages")[0] == 2


def test_the_agent_does_not_go_on_without_the_answer(monkeypatch):
    from dportsv3.agent import worker

    def dev_env(command, env, *flag):
        return SimpleNamespace(returncode=int(flag == ("--packages",)), stdout="/x\n", stderr="no such env")
    monkeypatch.setattr(worker, "_run_dev_env", dev_env)
    worker.env_paths.cache_clear()
    with pytest.raises(RuntimeError, match="path --packages failed: no such env"):
        worker.env_paths("gone")


@pytest.mark.parametrize("inside", [True, False])
def test_the_agents_file_tools_see_the_packages(world, monkeypatch, inside):
    from dportsv3.agent import worker

    if inside:
        world.use(None)
    world.create()
    world.fill("a-1.pkg")

    def dev_env(*args):
        code, output = world.run(*args)
        return SimpleNamespace(returncode=code, stdout=output, stderr="")
    monkeypatch.setattr(worker, "_run_dev_env", dev_env)
    worker.env_paths.cache_clear()
    try:
        for path in ("/work/dsynth/packages/All", "/work/dsynth/logs/../packages/All/"):
            listed = worker.list_dir("e", path)
            assert [entry["name"] for entry in listed["entries"]] == ["a-1.pkg"], listed
        logs = world.store.writable_dir("e") / "work/dsynth/logs"
        logs.mkdir(parents=True)
        (logs / "x.log").write_text("x")
        assert worker.list_dir("e", "/work/dsynth/logs")["entries"][0]["name"] == "x.log"
        assert worker.list_dir("e", "/work/dsynth/packages/../logs")["entries"][0]["name"] == "x.log"
        (host_packages_dir(world.store.load("e")) / "out").symlink_to("/etc")
        with pytest.raises(ValueError, match="escapes"):
            worker.list_dir("e", "/work/dsynth/packages/out")
    finally:
        worker.env_paths.cache_clear()
