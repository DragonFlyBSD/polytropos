"""`dev-env packages-*`: frozen generations of an env's packages (poly-uypr).

A generation is a hard-linked copy, so what matters is what later changes
reach it and what a refusal or a failure leaves behind. The env, its
packages, the links and the renames are real files here, and every command
goes through the command line. The mount table and fstat are faked.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from dports_dev_env import cli, fs, packages
from dports_dev_env.dsynth import write_dsynth_config
from dports_dev_env.errors import MountError
from dports_dev_env.locks import CacheLock
from dports_dev_env.mounts import Holder, Mount
from dports_dev_env.state import (
    STATE_SCHEMA,
    EnvironmentState,
    RepoState,
    RuntimeState,
    SourceState,
)
from dports_dev_env.store import EnvironmentStore

STAMP = r"\d{8}-\d{6}"
DSYNTH = Holder(cmd="dsynth", pid="42", fd="root", path="/env/root")


class Env:
    """One idle env named "e" with two packages and a catalogue."""

    def __init__(self, tmp_path: Path, monkeypatch, capsys) -> None:
        cache = tmp_path / "cache"
        self.config = SimpleNamespace(
            cache_root=cache, envs_dir=cache / "envs", locks_dir=cache / "locks",
            dsynth_ccache=False, dsynth_builders=1, dsynth_jobs=1)
        self.store = EnvironmentStore(self.config)
        self.dir = self.store.env_dir("e")
        self.root = self.store.root_dir("e")
        self.dsynth = self.store.writable_dir("e") / "work" / "dsynth"
        self.packages = self.dsynth / "packages"
        self.gens = self.dsynth / "gens"
        self.capsys = capsys

        self.all = self.packages / "All"
        self.all.mkdir(parents=True)
        self.build("a-1.pkg", "a1")
        self.build("b-1.pkg", "b1")
        (self.packages / "Latest").mkdir()
        (self.packages / "Latest" / "a.pkg").symlink_to("../All/a-1.pkg")
        self.catalogue("first")
        self.link = self.dsynth.parent / "DeltaPorts"
        self.link.symlink_to("ports-main")
        self.set_status("ready")

        #: What fstat answers: one list per call, the last one from then on.
        self.holders: list[list[Holder]] = [[]]
        self.mounts: list[Mount] = []
        monkeypatch.setattr(packages, "holders_under", self.holders_under)
        monkeypatch.setattr(packages, "list_mounts", lambda: self.mounts)
        monkeypatch.setattr(cli, "require_root", lambda: None)
        monkeypatch.setattr(cli, "load_config", lambda: self.config)
        for module in (cli, fs):
            monkeypatch.setattr(module, "unmount_under", lambda path: True)
            monkeypatch.setattr(module, "mounts_under", lambda path: [])

    def holders_under(self, root: Path) -> list[Holder]:
        assert root == self.root
        return self.holders.pop(0) if len(self.holders) > 1 else self.holders[0]

    def set_status(self, status: str) -> None:
        self.state = EnvironmentState(
            schema=STATE_SCHEMA, name="e", backend="chroot", target="@2026Q4",
            origin="", status=status, created_at="2026-12-25T00:00:00Z",
            updated_at="2026-12-25T00:00:00Z", root_dir=self.root,
            writable_dir=self.store.writable_dir("e"), provisioned_base_id="abc",
            repos=RepoState("master", "2026Q4", "master", "master"),
            source=SourceState("/host/DeltaPorts", "/host/polytropos"),
            runtime=RuntimeState("/usr/distfiles", "off"))
        self.store.save(self.state)

    def build(self, name: str, content: str) -> None:
        """A package as dsynth puts it there: written aside, then renamed."""
        new = self.all / f"{name}.new"
        new.write_text(content)
        new.replace(self.all / name)

    def catalogue(self, content: str) -> None:
        """A catalogue as pkg repo writes it: into the existing files."""
        for name in ("meta.conf", "packagesite.pkg", "data.pkg"):
            with open(self.packages / name, "w") as f:
                f.write(content)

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
        """The command fails and leaves every file as it was."""
        before = self.tree()
        code, output = self.run(*argv)
        assert code == 1, output
        assert self.tree() == before
        return output

    def tree(self) -> dict[str, object]:
        return {
            str(path.relative_to(self.dsynth)):
                os.readlink(path) if path.is_symlink()
                else (path.stat().st_ino, path.read_text()) if path.is_file() else "dir"
            for path in sorted(self.dsynth.rglob("*"))
        }

    def names(self) -> list[str]:
        return sorted(path.name for path in self.gens.iterdir()) if self.gens.exists() else []


@pytest.fixture
def env(tmp_path, monkeypatch, capsys) -> Env:
    return Env(tmp_path, monkeypatch, capsys)


def inode(path: Path) -> int:
    return path.stat().st_ino


# -- snapshot ----------------------------------------------------------------


def test_a_snapshot_shares_the_packages_and_owns_its_catalogue(env):
    env.ok("packages-snapshot", "e", "gen1")

    gen = env.gens / "gen1"
    for name in ("a-1.pkg", "b-1.pkg"):
        assert inode(gen / "All" / name) == inode(env.all / name)
    assert os.readlink(gen / "Latest" / "a.pkg") == "../All/a-1.pkg"
    for name in ("meta.conf", "packagesite.pkg", "data.pkg"):
        assert inode(gen / name) != inode(env.packages / name)
        assert (gen / name).read_text() == "first"
        # A web client asks whether the file is newer than what it has.
        assert (gen / name).stat().st_mtime == (env.packages / name).stat().st_mtime
    assert not (env.dsynth / ".packages.new").exists()


def test_building_and_a_new_catalogue_leave_a_snapshot_alone(env):
    env.ok("packages-snapshot", "e", "gen1")

    env.build("a-1.pkg", "a2")
    env.build("c-1.pkg", "c1")
    (env.all / "b-1.pkg").unlink()
    env.catalogue("second")

    gen = env.gens / "gen1"
    assert sorted(p.name for p in (gen / "All").iterdir()) == ["a-1.pkg", "b-1.pkg"]
    assert (gen / "All" / "a-1.pkg").read_text() == "a1"
    assert (gen / "packagesite.pkg").read_text() == "first"


def test_names_default_to_the_date_and_time(env):
    env.ok("packages-snapshot", "e")
    [name] = env.names()
    assert re.fullmatch(STAMP, name)

    env.ok("packages-snapshot", "e", "gen1")
    (env.gens / name).rename(env.gens / "old")
    env.ok("packages-restore", "e", "gen1")
    assert [n for n in env.names() if re.fullmatch(STAMP, n)]


BAD_NAMES = ["../x", ".hidden", "a b", "a/b", "served", "x" * 65, "n\n"]


@pytest.mark.parametrize("name", BAD_NAMES)
def test_a_bad_name_is_refused(env, name):
    env.ok("packages-snapshot", "e", "gen1")
    assert "cannot name a generation" in env.refused("packages-snapshot", "e", name)
    assert "cannot name a generation" in env.refused("packages-restore", "e", "gen1", name)


def test_a_name_that_starts_with_a_dash_is_refused(env):
    assert "cannot name a generation" in env.refused("packages-snapshot", "e", "--", "-x")


def test_an_existing_name_is_refused(env):
    env.ok("packages-snapshot", "e", "gen1")
    assert "already exists" in env.refused("packages-snapshot", "e", "gen1")
    assert "already exists" in env.refused("packages-restore", "e", "gen1", "gen1")
    (env.gens / "dangling").symlink_to("nowhere")
    assert "already exists" in env.refused("packages-snapshot", "e", "dangling")


def break_catalogue(directory: Path, how: str) -> None:
    if how == "packagesite.pkg":
        (directory / how).unlink()
    else:
        (directory / how).write_text("")


@pytest.mark.parametrize("how", ["packagesite.pkg", "packagesite.yaml", "data"])
def test_an_unusable_catalogue_is_neither_kept_nor_served(env, how):
    env.ok("packages-snapshot", "e", "gen1")
    env.ok("packages-snapshot", "e", "gen2")
    env.ok("packages-publish", "e", "gen1")
    break_catalogue(env.packages, how)
    break_catalogue(env.gens / "gen2", how)

    output = env.refused("packages-snapshot", "e", "gen3")
    assert how in output and "dsynth rebuild-repository" in output
    assert how in env.refused("packages-publish", "e", "gen2")


# -- what may be building ----------------------------------------------------


def job_worktree(env):
    env.link.unlink()
    env.link.symlink_to("job-patch-1")


def link_being_swapped(env):
    env.link.unlink()


def dsynth_running(env):
    env.holders = [[DSYNTH, Holder("dsynth", "7", "wd", "/env/root/x"), DSYNTH]]


def renamed_dsynth(env):
    env.holders = [[Holder("dsynth-pkgstatic", "42", "root", "/env/root")]]


@pytest.mark.parametrize("busy, says", [
    (job_worktree, "a job holds the env"),
    (link_being_swapped, "a job may be swapping it"),
    (dsynth_running, "dsynth is running in the env (pid 7, 42)"),
    (renamed_dsynth, "dsynth is running in the env (pid 42)"),
])
def test_a_build_or_a_job_stops_snapshot_and_restore_only(env, busy, says):
    env.ok("packages-snapshot", "e", "gen1")
    busy(env)
    assert says in env.refused("packages-snapshot", "e", "gen2")
    assert says in env.refused("packages-restore", "e", "gen1")
    assert says in env.refused("packages-snapshot", "e", "gen2", "--dry-run")
    env.ok("packages-list", "e")
    env.ok("packages-publish", "e", "gen1")


def test_no_fstat_is_not_taken_for_no_dsynth(env, monkeypatch):
    def broken(root):
        raise MountError("fstat not found")
    monkeypatch.setattr(packages, "holders_under", broken)
    assert "refusing rather than assuming" in env.refused("packages-snapshot", "e", "gen1")


def test_only_nullfs_mounts_are_looked_into(env, monkeypatch):
    """A stat of a dead NFS mount does not come back."""
    def same_directory(a, b):
        raise AssertionError(a)
    env.ok("packages-snapshot", "e", "gen1")
    monkeypatch.setattr(packages, "same_directory", same_directory)
    env.mounts = [Mount("server:/x", Path("/x"), options="nfs"), Mount("tmpfs", Path("/y"))]
    env.ok("packages-restore", "e", "gen1", "before")


def test_a_shell_and_a_crashed_builds_other_mounts_do_not_stop_it(env):
    env.holders = [[Holder("bash", "9", "root", str(env.root))]]
    env.mounts = [Mount("tmpfs", env.root / "work/dsynth/build/SL00/construction")]
    env.ok("packages-snapshot", "e", "gen1")
    env.ok("packages-restore", "e", "gen1", "before")


@pytest.mark.parametrize("argv", [
    ("packages-snapshot", "e", "gen2"), ("packages-restore", "e", "gen1", "before")])
def test_a_build_that_starts_during_the_copy_undoes_it(env, argv):
    env.ok("packages-snapshot", "e", "gen1")
    env.holders = [[], [DSYNTH]]
    assert "dsynth is running" in env.refused(*argv)


# -- failures ----------------------------------------------------------------


COPIES = [("packages-snapshot", "e", "gen2"), ("packages-restore", "e", "gen1", "before")]


@pytest.mark.parametrize("argv", COPIES)
def test_a_package_that_cannot_be_linked_stops_the_copy(env, monkeypatch, argv):
    env.ok("packages-snapshot", "e", "gen1")
    calls = []

    def no_link(src, dst):
        calls.append(src)
        raise OSError(18, "Cross-device link")
    monkeypatch.setattr(os, "link", no_link)
    assert "cannot hard-link" in env.refused(*argv)
    assert len(calls) == 1


@pytest.mark.parametrize("argv", COPIES)
def test_an_interrupted_copy_leaves_nothing(env, monkeypatch, argv):
    env.ok("packages-snapshot", "e", "gen1")
    before = env.tree()

    def interrupt(src, dst):
        raise KeyboardInterrupt
    monkeypatch.setattr(os, "link", interrupt)
    assert env.run(*argv)[0] == 130
    assert env.tree() == before


def test_a_generation_appears_in_one_rename(env, monkeypatch):
    """Whoever copies gens/ meanwhile, or a kill, finds no partial one."""
    seen = []
    real = os.link

    def link(src, dst):
        seen.append(env.names())
        real(src, dst)
    monkeypatch.setattr(os, "link", link)
    env.ok("packages-snapshot", "e", "gen1")
    assert seen == [[], []]


@pytest.mark.parametrize("argv", COPIES)
def test_the_copy_of_a_killed_run_is_replaced(env, argv):
    env.ok("packages-snapshot", "e", "gen1")
    stale = env.dsynth / ".packages.new" / "All"
    stale.mkdir(parents=True)
    (stale / "stale-1.pkg").write_text("stale")
    env.ok(*argv)
    assert "stale" not in str(env.tree())
    assert not stale.exists()


# -- restore -----------------------------------------------------------------


def test_restore_brings_a_generation_back_and_keeps_the_current_packages(env):
    env.ok("packages-snapshot", "e", "gen1")
    env.build("a-1.pkg", "a2")
    env.build("c-1.pkg", "c1")
    (env.all / "b-1.pkg").unlink()
    env.catalogue("second")

    output = env.ok("packages-restore", "e", "gen1", "before")

    assert "a copy of generation gen1; the previous ones are now generation before" in output
    assert sorted(p.name for p in env.all.iterdir()) == ["a-1.pkg", "b-1.pkg"]
    assert (env.all / "a-1.pkg").read_text() == "a1"
    assert (env.packages / "packagesite.pkg").read_text() == "first"
    assert sorted(p.name for p in (env.gens / "before" / "All").iterdir()) == ["a-1.pkg", "c-1.pkg"]
    assert (env.gens / "before" / "packagesite.pkg").read_text() == "second"
    # Still a frozen copy: linked packages, a catalogue of its own.
    assert inode(env.all / "a-1.pkg") == inode(env.gens / "gen1" / "All" / "a-1.pkg")
    assert inode(env.packages / "data.pkg") != inode(env.gens / "gen1" / "data.pkg")
    assert not (env.dsynth / ".packages.new").exists()


def test_restore_works_with_the_catalogue_a_failed_build_left(env):
    env.ok("packages-snapshot", "e", "gen1")
    break_catalogue(env.packages, "data")
    env.ok("packages-restore", "e", "gen1", "broken")
    assert not (env.packages / "data").exists()
    assert "data left over" in env.refused("packages-publish", "e", "broken")


@pytest.mark.parametrize("moving", ["packages", ".packages.new"])
@pytest.mark.parametrize("failure, code", [(OSError(28, "No space left on device"), 1),
                                           (KeyboardInterrupt(), 130)])
def test_a_restore_that_cannot_finish_puts_the_packages_back(
        env, monkeypatch, moving, failure, code):
    env.ok("packages-snapshot", "e", "gen1")
    env.build("a-1.pkg", "a2")
    before = env.tree()
    real = Path.rename

    def rename(self, target):
        if self.name == moving:
            raise failure
        return real(self, target)
    monkeypatch.setattr(Path, "rename", rename)
    assert env.run("packages-restore", "e", "gen1", "before")[0] == code
    assert env.tree() == before


def test_an_interrupt_right_after_the_packages_moved_puts_them_back(env, monkeypatch):
    env.ok("packages-snapshot", "e", "gen1")
    before = env.tree()
    real = Path.rename

    def rename(self, target):
        real(self, target)
        if self.name == "packages":
            raise KeyboardInterrupt
    monkeypatch.setattr(Path, "rename", rename)
    assert env.run("packages-restore", "e", "gen1", "before")[0] == 130
    assert env.tree() == before


@pytest.mark.parametrize("name", ["nosuch", "served", "../packages", ".", "alias", "notes"])
def test_only_a_generation_is_restored_or_served(env, name):
    env.ok("packages-snapshot", "e", "gen1")
    env.ok("packages-publish", "e", "gen1")
    (env.gens / "alias").symlink_to("gen1")
    (env.gens / "notes").write_text("not a directory")
    assert len(env.ok("packages-list", "e").splitlines()) == 3
    assert "no generation" in env.refused("packages-restore", "e", name)
    assert "no generation" in env.refused("packages-publish", "e", name)


# -- publish -----------------------------------------------------------------


def test_publish_moves_one_link(env):
    env.ok("packages-snapshot", "e", "gen1")
    env.ok("packages-snapshot", "e", "gen2")

    env.ok("packages-publish", "e", "gen1")
    # Relative, so it survives a copy of gens/ to another machine.
    assert os.readlink(env.gens / "served") == "gen1"
    assert "(was gen1)" in env.ok("packages-publish", "e", "gen2")
    assert os.readlink(env.gens / "served") == "gen2"

    assert env.names() == ["gen1", "gen2", "served"]
    assert not (env.gens / "gen1" / "gen2").is_symlink()
    assert "already served" in env.ok("packages-publish", "e", "gen2")


def test_a_failed_publish_leaves_the_old_generation_served(env, monkeypatch):
    env.ok("packages-snapshot", "e", "gen1")
    env.ok("packages-snapshot", "e", "gen2")
    env.ok("packages-publish", "e", "gen1")

    def replace(self, target):
        raise OSError(5, "Input/output error")
    monkeypatch.setattr(Path, "replace", replace)
    assert env.run("packages-publish", "e", "gen2")[0] == 1
    assert os.readlink(env.gens / "served") == "gen1"
    assert env.names() == ["gen1", "gen2", "served"]


def test_the_link_of_a_killed_publish_is_replaced(env):
    env.ok("packages-snapshot", "e", "gen1")
    (env.dsynth / ".served.new").symlink_to("other")
    env.ok("packages-publish", "e", "gen1")
    assert os.readlink(env.gens / "served") == "gen1"


@pytest.mark.parametrize("make", [Path.mkdir, Path.touch])
def test_a_served_that_is_no_link_is_refused(env, make):
    env.ok("packages-snapshot", "e", "gen1")
    make(env.gens / "served")
    assert "is not a symlink" in env.refused("packages-publish", "e", "gen1")
    assert "is not a symlink" in env.refused("packages-publish", "e", "gen1", "--dry-run")
    assert "no generation" in env.refused("packages-restore", "e", "served")


# -- the env -----------------------------------------------------------------


def test_packages_that_are_a_link_are_refused(env):
    env.ok("packages-snapshot", "e", "gen1")
    env.packages.rename(env.gens / "live")
    env.packages.symlink_to("gens/live")
    assert "is a symlink" in env.refused("packages-snapshot", "e", "gen2")
    assert "is a symlink" in env.refused("packages-restore", "e", "gen1")


def test_missing_packages_name_the_interrupted_restore(env):
    env.ok("packages-snapshot", "e", "gen1")
    env.packages.rename(env.gens / "before")
    assert "If a restore was interrupted" in env.refused("packages-restore", "e", "gen1")


@pytest.mark.parametrize("below", ["", "/All"])
def test_a_mount_over_the_packages_is_refused(env, below):
    env.ok("packages-snapshot", "e", "gen1")
    env.mounts = [Mount("/other", Path(f"{env.root}/work/dsynth/packages{below}"))]
    assert "/other is mounted at" in env.refused("packages-snapshot", "e", "gen2")
    assert "/other is mounted at" in env.refused("packages-restore", "e", "gen1")


@pytest.mark.parametrize("argv", [*COPIES, ("packages-publish", "e", "gen1")])
def test_one_command_at_a_time_and_none_during_a_rebase(env, argv):
    env.ok("packages-snapshot", "e", "gen1")
    with CacheLock(env.config.locks_dir, "env-e", timeout=0):
        assert "could not acquire" in env.refused(*argv)
        env.ok("packages-list", "e")
    env.set_status("rebasing")
    assert "'rebasing'" in env.refused(*argv)
    env.ok("packages-list", "e")


def test_the_generations_are_beside_what_dsynth_builds_into(env):
    (env.root / "etc" / "dsynth").mkdir(parents=True)
    write_dsynth_config(env.config, env.state)
    ini = (env.root / "etc/dsynth/dsynth.ini").read_text()
    assert "Directory_packages= /work/dsynth/packages\n" in ini
    assert "Directory_repository= /work/dsynth/packages/All\n" in ini
    assert packages.PackageDirs.of(env.state).packages == env.packages


# -- dry runs and list -------------------------------------------------------


def test_a_dry_run_says_what_it_would_do_and_does_nothing(env):
    def dry(*argv):
        before = env.tree()
        output = env.ok(*argv, "--dry-run")
        assert env.tree() == before
        return output

    assert f"would hard-link {env.packages}" in dry("packages-snapshot", "e", "gen1")
    env.ok("packages-snapshot", "e", "gen1")
    env.ok("packages-snapshot", "e", "gen2")
    assert f"would move {env.packages}" in dry("packages-restore", "e", "gen1", "before")
    env.ok("packages-publish", "e", "gen1")
    assert "served at gen2 (was gen1)" in dry("packages-publish", "e", "gen2")


def test_list_says_what_is_served_and_what_is_usable(env):
    first = env.ok("packages-list", "e")
    assert first.splitlines() == [f"in {env.dsynth}", f"{'packages':<24} live    catalogue ok"]

    env.ok("packages-snapshot", "e", "gen1")
    env.ok("packages-snapshot", "e", "gen2")
    env.ok("packages-publish", "e", "gen2")
    break_catalogue(env.gens / "gen1", "packagesite.pkg")
    assert env.ok("packages-list", "e").splitlines()[2:] == [
        f"{'gen1':<24} {'':<7} no packagesite.pkg",
        f"{'gen2':<24} served  catalogue ok",
    ]

    (env.gens / "gen2").rename(env.gens / "gen3")
    assert "gens/served points at gen2, which is not a generation" in env.ok("packages-list", "e")


# -- destroy -----------------------------------------------------------------


def test_destroy_names_the_generations_before_it_asks(env, monkeypatch):
    env.ok("packages-snapshot", "e", "gen1")
    env.ok("packages-snapshot", "e", "gen2")
    env.ok("packages-publish", "e", "gen2")

    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    assert "which go with it: gen1, gen2 (served)" in env.refused("destroy", "e")
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    env.ok("destroy", "e")
    assert not env.dir.exists()


def test_destroy_yes_refuses_while_a_generation_is_served(env):
    env.ok("packages-snapshot", "e", "gen1")
    env.ok("packages-publish", "e", "gen1")
    assert "generation gen1 is being served" in env.refused("destroy", "e", "--yes")

    (env.gens / "served").unlink()
    env.ok("destroy", "e", "--yes")
    assert not env.dir.exists()


def test_destroy_does_not_care_about_a_link_to_nothing(env):
    env.gens.mkdir()
    (env.gens / "served").symlink_to("gone")
    env.ok("destroy", "e", "--yes")
    assert not env.dir.exists()


@pytest.mark.parametrize("partial", [False, True])
def test_an_env_without_generations_is_destroyed_as_before(env, partial):
    if partial:
        (env.dir / "env.json").unlink()
    assert "generations" not in env.ok("destroy", "e", "--yes")
    assert not env.dir.exists()
