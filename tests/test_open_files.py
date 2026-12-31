"""A host with many sessions gets room for their open files."""

import json
import subprocess
import sys

import pytest

resource = pytest.importorskip("resource")

CHILD = """
import json, resource, sys
soft, hard = json.loads(sys.argv[1])
resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
from nexus_connector_core.open_files import allow_many_open_files
print(json.dumps([allow_many_open_files(), *resource.getrlimit(resource.RLIMIT_NOFILE)]))
"""


@pytest.mark.parametrize("soft, hard, expected", [
    (256, 9000, 8192),  # A macOS terminal.
    (256, 700, 700),    # The system allows no more.
    (8500, 9000, 8500),  # More than enough stays.
])
def test_the_limit_goes_up_and_never_down(soft, hard, expected):
    most = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
    if most != resource.RLIM_INFINITY and most < hard:
        pytest.skip("this computer allows fewer open files")
    done = subprocess.run([sys.executable, "-c", CHILD, json.dumps([soft, hard])],
                          capture_output=True, text=True, timeout=30, check=True)
    assert json.loads(done.stdout) == [expected, expected, hard]


def test_a_refusal_keeps_the_present_limit(monkeypatch):
    from nexus_connector_core.open_files import allow_many_open_files

    def refuse(*_):
        raise ValueError("not allowed")

    monkeypatch.setattr(resource, "getrlimit", lambda _: (256, resource.RLIM_INFINITY))
    monkeypatch.setattr(resource, "setrlimit", refuse)
    assert allow_many_open_files() == 256
