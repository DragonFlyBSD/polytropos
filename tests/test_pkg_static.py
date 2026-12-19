"""pkg-static, never the dynamic pkg, inside a dev-env (poly-q9fo).

On a world newer than its packages, the first builds of a new ABI, the
dynamic pkg cannot load: it links the world's private LibreSSL, and the
6.6 pkg wants libprivate_ssl.so.53 where the 6.7-DEV world ships .so.60.
pkg-static is the same program statically linked. Provisioning and the
agent's health check are tested where they run pkg
(test_dev_env_pkg_options.py, test_health.py); the wrapper's check only
runs on DragonFly, so it is read here.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
# A pkg command, not pkg-static and not part of a longer word.
DYNAMIC_PKG = re.compile(r"(?<![-\w])pkg\s+(info|install|query|add|delete|upgrade|update)\b")


def wrapper_commands() -> list[str]:
    """bin/dportsv3's lines, without comments and the lines that only print."""
    lines = (REPO / "bin" / "dportsv3").read_text().splitlines()
    return [line for line in (raw.strip() for raw in lines)
            if line and not line.startswith("#") and not line.startswith("printf")]


def test_the_wrapper_checks_the_runtime_profile_with_pkg_static():
    assert any(line.startswith('pkg-static info -e "$p"') for line in wrapper_commands())


def test_the_wrapper_runs_no_dynamic_pkg():
    assert not [line for line in wrapper_commands() if DYNAMIC_PKG.search(line)]


def test_the_wrappers_install_hint_names_pkg_static():
    text = (REPO / "bin" / "dportsv3").read_text()
    assert '"  pkg-static install$missing_pkgs"' in text
    assert '"  pkg install$missing_pkgs"' not in text


def test_the_guard_sees_a_dynamic_pkg():
    assert DYNAMIC_PKG.search('pkg info -e "$p" >/dev/null 2>&1 || x')
    assert DYNAMIC_PKG.search("foo; pkg install bar")
    assert not DYNAMIC_PKG.search('pkg-static info -e "$p"')
    assert not DYNAMIC_PKG.search('missing_pkgs="$missing_pkgs $p"')
