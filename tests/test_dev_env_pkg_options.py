"""dev_env.pkg_options: pkg configuration options for provisioning (poly-d7ca).

Every pkg call that builds a base gets ``-o KEY=VALUE`` per option in
front of its subcommand. The options are a base input, but only when set,
so the bases every existing env runs on keep their ids.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
OPTIONS = ["IGNORE_OSVERSION=yes", "ABI=dragonfly:6.4:x86:64"]


@pytest.fixture
def config_with(set_setting, tmp_path):
    def _load(options: list[str] | None):
        from dports_dev_env.config import load_config

        set_setting("dev_env.cache_root", str(tmp_path / "cache"))
        if options is not None:
            set_setting("dev_env.pkg_options", options)
        return load_config()

    return _load


# -- the setting -----------------------------------------------------------------


def test_unset_is_no_options(config_with):
    assert config_with(None).pkg_options == []


def test_options_load_in_order(config_with):
    assert config_with(OPTIONS).pkg_options == OPTIONS


def test_an_empty_value_is_an_option(config_with):
    assert config_with(["PKG_DBDIR="]).pkg_options == ["PKG_DBDIR="]


@pytest.mark.parametrize("entry", [
    "IGNORE_OSVERSION",
    "=yes",
    "-o IGNORE_OSVERSION=yes",
    "-oIGNORE_OSVERSION=yes",
    "IGNORE OSVERSION=yes",
    "ignore_osversion=yes",
    "",
])
def test_an_entry_that_is_not_key_value_is_refused_by_name(config_with, entry):
    from dports_dev_env.errors import ConfigError

    with pytest.raises(ConfigError, match=re.escape(repr(entry))):
        config_with(["ABI=dragonfly:6.4:x86:64", entry])


# -- the base id -----------------------------------------------------------------


def archive(tmp_path):
    from dports_dev_env.base import BaseArchive

    return BaseArchive("world.tar.gz", tmp_path / "world.tar.gz", "abc123")


def test_without_options_the_base_inputs_are_what_they_were(config_with, tmp_path):
    """No key at all, not an empty one: either would change every base id,
    and every env's next rebase would provision again for nothing."""
    from dports_dev_env.base import provisioned_base_inputs

    assert "pkg_options" not in provisioned_base_inputs(config_with(None), archive(tmp_path))
    assert "pkg_options" not in provisioned_base_inputs(config_with([]), archive(tmp_path))


def test_options_give_another_base(config_with, tmp_path):
    from dataclasses import replace

    from dports_dev_env.base import provisioned_base_id

    plain = config_with(None)
    ids = {
        provisioned_base_id(plain, archive(tmp_path)),
        provisioned_base_id(replace(plain, pkg_options=OPTIONS), archive(tmp_path)),
        provisioned_base_id(replace(plain, pkg_options=OPTIONS[:1]), archive(tmp_path)),
    }
    assert len(ids) == 3


def test_metadata_records_the_options(config_with, tmp_path):
    from dports_dev_env.provision import BaseProvisioner

    base_dir = tmp_path / "base"
    base_dir.mkdir()
    BaseProvisioner(config_with(OPTIONS)).write_metadata(base_dir, archive(tmp_path), "0123456789ab")

    assert json.loads((base_dir / "metadata.json").read_text())["pkg_options"] == OPTIONS


# -- the pkg calls ---------------------------------------------------------------


@pytest.fixture
def recorded(monkeypatch):
    """Run provisioning with every chroot command recorded instead of run.

    Recorded where ChrootRunner hands the command to subprocess, so what
    is checked is the real ``chroot ROOT /usr/bin/env -i K=V ... argv``.
    pkg is present unless a test says otherwise, and appears once make
    pkg-bootstrap ran; Python is absent until a pkg install of a python
    candidate, so the candidate loop runs too.
    """
    from dports_dev_env import chroot, provision

    calls: list[tuple[dict[str, str], list[str]]] = []
    failing: set[str] = set()
    state = {"pkg": True, "python": False, "profile_python": ""}

    def run(command, *, text=True, check=False, capture_output=False):
        assert command[0] == "chroot" and command[2:4] == ["/usr/bin/env", "-i"], command
        rest = command[4:]
        split = next(i for i, word in enumerate(rest) if "=" not in word)
        env = dict(word.split("=", 1) for word in rest[:split])
        argv = rest[split:]
        calls.append((env, argv))
        if argv[0] == "pkg-static":
            words = argv[1:]
            while words[0] == "-o":
                words = words[2:]
            subcommand = words[0]
            if subcommand == "install" and any(w.startswith("python") for w in argv):
                state["python"] = True
            if subcommand in failing:
                return subprocess.CompletedProcess(command, 1, "", "")
        if argv[:2] == ["/bin/sh", "-c"] and "make pkg-bootstrap" in argv[2]:
            if "make pkg-bootstrap" in failing:
                return subprocess.CompletedProcess(command, 1, "", "")
            state["pkg"] = True
        return subprocess.CompletedProcess(command, 0, state["profile_python"], "")

    def command_exists(_root, command):
        if command == "pkg-static":
            return state["pkg"]
        if command.startswith("python"):
            return state["python"]
        return True

    monkeypatch.setattr(chroot.subprocess, "run", run)
    monkeypatch.setattr(provision, "command_exists", command_exists)
    monkeypatch.setattr(provision, "prepare_root_runtime", lambda _config, _root: [])
    monkeypatch.setattr(provision, "unmount_targets", lambda _targets: None)
    monkeypatch.setattr(provision, "unmount_under", lambda _root: None)
    monkeypatch.setattr(provision, "mounts_under", lambda _root: [])
    monkeypatch.setattr(provision, "write_helper_scripts", lambda _root: None)

    class Recorded:
        def __init__(self):
            self.calls = calls
            self.failing = failing
            self.state = state

        def pkg(self):
            return [argv for _env, argv in calls if argv[0] == "pkg-static"]

        def pkg_environments(self):
            return [env for env, argv in calls if argv[0] == "pkg-static"]

        def pkg_bootstrap(self):
            """The environment of each make pkg-bootstrap run."""
            return [env for env, argv in calls
                    if argv[:2] == ["/bin/sh", "-c"] and "make pkg-bootstrap" in argv[2]]

    return Recorded()


@pytest.mark.parametrize("pkg_present", [False, True], ids=["new-world", "pkg-present"])
@pytest.mark.parametrize("options", [OPTIONS, []], ids=["options", "none"])
def test_every_pkg_call_of_a_provisioning_carries_the_options(
        config_with, recorded, tmp_path, options, pkg_present):
    from dports_dev_env.provision import BaseProvisioner

    config = config_with(options)
    recorded.state["pkg"] = pkg_present
    recorded.state["profile_python"] = config.runtime_profile.python
    BaseProvisioner(config).bootstrap(tmp_path / "root")

    prefix = ["pkg-static"] + [w for option in options for w in ("-o", option)]
    pkg_calls = recorded.pkg()
    assert all(argv[:len(prefix)] == prefix for argv in pkg_calls), pkg_calls
    subcommands = [argv[len(prefix)] for argv in pkg_calls]
    # bootstrap packages, required, the python candidate, the runtime
    # profile, then one install per optional package.
    installs = 4 + len(config.tool_pkgs_optional)
    assert subcommands == ["bootstrap", "update", *["install"] * installs, "clean"]
    # pkg-static only: the dynamic pkg cannot load on a world newer than
    # its packages (poly-q9fo).
    assert not [argv for _env, argv in recorded.calls if argv[0] == "pkg"]
    # -o only: none of the options rides in a pkg call's environment.
    assert all(env["ASSUME_ALWAYS_YES"] == "yes" and not env.keys() & {"IGNORE_OSVERSION", "ABI"}
               for env in recorded.pkg_environments())


def test_a_new_world_bootstraps_pkg_with_the_options_in_its_environment(config_with, recorded, tmp_path):
    """A world has no pkg: make pkg-bootstrap runs the world's pkg-static
    from /usr/Makefile, where no -o can be added. Without the options it
    took the world's own ABI, for which the mirror had no packages."""
    from dports_dev_env.provision import BaseProvisioner

    recorded.state["pkg"] = False
    BaseProvisioner(config_with(OPTIONS)).bootstrap_pkg(tmp_path / "root")

    [env] = recorded.pkg_bootstrap()
    assert env["IGNORE_OSVERSION"] == "yes"
    assert env["ABI"] == "dragonfly:6.4:x86:64"
    assert env["PATH"] and env["HOME"] == "/root"


def test_a_new_world_without_options_bootstraps_pkg_as_before(config_with, recorded, tmp_path):
    from dports_dev_env.chroot import chroot_env
    from dports_dev_env.provision import BaseProvisioner

    recorded.state["pkg"] = False
    BaseProvisioner(config_with(None)).bootstrap_pkg(tmp_path / "root")

    assert recorded.pkg_bootstrap() == [chroot_env()]


def test_a_value_with_an_equals_sign_reaches_the_environment_whole(config_with, recorded, tmp_path):
    from dports_dev_env.provision import BaseProvisioner

    recorded.state["pkg"] = False
    BaseProvisioner(config_with(["PKG_ENV_HINT=a=b"])).bootstrap_pkg(tmp_path / "root")

    [env] = recorded.pkg_bootstrap()
    assert env["PKG_ENV_HINT"] == "a=b"


def test_a_failing_pkg_bootstrap_names_the_options(config_with, recorded, tmp_path):
    from dports_dev_env.errors import ProvisionError
    from dports_dev_env.provision import BaseProvisioner

    recorded.state["pkg"] = False
    recorded.failing.add("make pkg-bootstrap")
    with pytest.raises(ProvisionError, match=re.escape(
            "failed to bootstrap pkg inside the chroot; "
            "dev_env.pkg_options in use: IGNORE_OSVERSION=yes")):
        BaseProvisioner(config_with(OPTIONS[:1])).bootstrap_pkg(tmp_path / "root")


def test_provision_spells_a_pkg_command_in_one_place():
    """Any other spelling of a pkg argv would miss the options."""
    text = (REPO / "dev-env" / "dports_dev_env" / "provision.py").read_text()
    assert len(re.findall(r'\[\s*PKG\s*,', text)) == 1
    assert not re.findall(r'\[\s*"pkg(-static)?"', text)


def test_a_failing_update_warns_naming_the_options(config_with, recorded, tmp_path, capsys):
    from dports_dev_env.provision import BaseProvisioner

    recorded.failing.add("update")
    BaseProvisioner(config_with(OPTIONS[:1])).bootstrap_pkg(tmp_path / "root")

    err = capsys.readouterr().err
    assert ("WARN: pkg update -f failed (exit 1); "
            "dev_env.pkg_options in use: IGNORE_OSVERSION=yes\n") in err


def test_a_failing_update_without_options_warns_plainly(config_with, recorded, tmp_path, capsys):
    from dports_dev_env.provision import BaseProvisioner

    recorded.failing.add("update")
    BaseProvisioner(config_with(None)).bootstrap_pkg(tmp_path / "root")

    assert "WARN: pkg update -f failed (exit 1)\n" in capsys.readouterr().err


def test_a_failing_bootstrap_is_not_a_warning(config_with, recorded, tmp_path, capsys):
    """pkg bootstrap -yf fails on every DragonFly provisioning ("pkg(7)
    bootstrapper not found at /usr/sbin/pkg"): a warning would be noise
    on every base."""
    from dports_dev_env.provision import BaseProvisioner

    recorded.failing.add("bootstrap")
    BaseProvisioner(config_with(OPTIONS)).bootstrap_pkg(tmp_path / "root")

    assert "WARN" not in capsys.readouterr().err


def test_the_log_names_the_options_once(config_with, recorded, tmp_path, capsys):
    from dports_dev_env.provision import BaseProvisioner

    BaseProvisioner(config_with(OPTIONS)).bootstrap_pkg(tmp_path / "root")

    err = capsys.readouterr().err
    line = ("INFO: every pkg call gets dev_env.pkg_options: "
            "-o IGNORE_OSVERSION=yes -o ABI=dragonfly:6.4:x86:64\n")
    assert err.count(line) == 1


def test_without_options_the_log_does_not_mention_them(config_with, recorded, tmp_path, capsys):
    from dports_dev_env.provision import BaseProvisioner

    BaseProvisioner(config_with(None)).bootstrap_pkg(tmp_path / "root")

    assert "pkg_options" not in capsys.readouterr().err


# -- a world of a new ABI (poly-vc4s) ----------------------------------------------


def test_a_failing_pkg_bootstrap_without_abi_points_past_a_new_abi(config_with, recorded, tmp_path):
    """A world of a new dev version asks for an ABI with no packages yet,
    and fails here; the error says how through."""
    from dports_dev_env.errors import ProvisionError
    from dports_dev_env.provision import BaseProvisioner

    recorded.state["pkg"] = False
    recorded.failing.add("make pkg-bootstrap")
    with pytest.raises(ProvisionError) as raised:
        BaseProvisioner(config_with(None)).bootstrap_pkg(tmp_path / "root")
    message = str(raised.value)
    assert message.startswith("failed to bootstrap pkg inside the chroot; if the repository")
    assert "set ABI in dev_env.pkg_options" in message
    assert "dev_env.world or --asset" in message


def test_a_failing_pkg_bootstrap_with_abi_set_says_nothing_of_it(config_with, recorded, tmp_path):
    from dports_dev_env.errors import ProvisionError
    from dports_dev_env.provision import BaseProvisioner

    recorded.state["pkg"] = False
    recorded.failing.add("make pkg-bootstrap")
    with pytest.raises(ProvisionError) as raised:
        BaseProvisioner(config_with(OPTIONS)).bootstrap_pkg(tmp_path / "root")
    assert str(raised.value) == ("failed to bootstrap pkg inside the chroot; "
                                 "dev_env.pkg_options in use: " + " ".join(OPTIONS))
