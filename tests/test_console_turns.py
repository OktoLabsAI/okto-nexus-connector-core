"""An answer without a terminal ends with its harness, and not with a clock."""

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from nexus_connector_core import console
from nexus_connector_core.console.errors import CONFLICT, CONTENT_TOO_LARGE, ConsoleError
from nexus_connector_core.console.turns import PosixHarnessTurns

pytestmark = pytest.mark.skipif(os.name != "posix", reason="The console needs a POSIX system.")
COMPANION = Path(console.__file__).with_name("companions") / "antigravity.py"


def answer(script, *seconds, prompt=""):
    """What the harness printed, and how long that took."""
    began = time.monotonic()
    found = asyncio.run(asyncio.wait_for(PosixHarnessTurns(*seconds).run(
        command=("/bin/sh", "-c", script), directory="/", prompt=prompt, environment={}), 20))
    return *found, time.monotonic() - began


def ended(process):
    for _ in range(250):
        try:
            os.kill(process, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.02)
    return False


def test_an_answer_has_no_limit_unless_somebody_gives_one(monkeypatch):
    waits, timeout = [], asyncio.timeout
    monkeypatch.setattr(asyncio, "timeout", lambda delay: waits.append(delay) or timeout(delay))
    assert answer("cat; sleep 0.3", prompt="done")[:2] == ("done", 0) and waits[0] is None
    with pytest.raises(ConsoleError, match="did not finish in time") as error:
        answer("sleep 20", 0.3)
    assert error.value.code == CONFLICT


@pytest.mark.parametrize("script, text, code", [
    ("sleep 60 & echo $!", "{}\n", 0),
    ("sleep 60 & echo $!; exit 3", "{}\n", 3),
    ("sleep 60 & echo $! no account >&2; exit 2", "{} no account\n", 2)])
def test_a_program_that_the_harness_left_does_not_hold_the_answer(script, text, code):
    """It has the output of the harness, for example a server that the agent started."""
    said, found, seconds = answer(script)
    left = int(said.split()[0])
    assert (said, found) == (text.format(left), code) and seconds < 10
    assert ended(left)


def test_a_harness_can_end_before_it_read_a_long_prompt():
    """The program that it left has its input too, and never reads it."""
    said, found, seconds = answer("exec 3<&0; sleep 60 & echo $! no account; exit 2", prompt="p" * 300_000)
    assert said.endswith(" no account\n") and found == 2 and seconds < 10
    assert ended(int(said.split()[0]))


def test_a_long_prompt_arrives_complete():
    assert answer("sleep 0.5; wc -c", prompt="p" * 1_000_000)[0].split() == ["1000000"]


def test_too_much_output_still_ends_the_harness():
    with pytest.raises(ConsoleError) as error:
        answer("yes")
    assert error.value.code == CONTENT_TOO_LARGE


AGY = r'''#!{python}
import json, pathlib, subprocess, sys
folder = pathlib.Path(sys.argv[sys.argv.index("--add-dir") + 1], ".agents")
text = json.loads(sys.stdin.readline())["message"]["content"]
print(json.dumps(dict(event="init", conversation_id="c-1")), flush=True)
left = subprocess.Popen(["sleep", "60"]).pid
tools = json.loads((folder / "mcp_config.json").read_text())["mcpServers"]["okto-nexus-agent"]["tools"]
print(json.dumps(dict(event="result", result=dict(status="SUCCESS", response=json.dumps([text, left, tools])))))
'''


def antigravity(folder, program, prompt):
    """What its helper gave, with this program in the place of Antigravity."""
    path = folder / "agy"
    path.write_text(program)
    path.chmod(0o755)
    request = dict(turn=True, keep=True, session=None, copy=None, tools=True, instructions="", options=[], settings={},
                   readable=[], only=False)
    # A Unix socket needs a short path.
    return subprocess.run([sys.executable, "-I", "-S", COMPANION, path, json.dumps(request)], input=prompt, cwd=folder,
                          stdout=subprocess.PIPE, encoding="utf-8", timeout=30, env=os.environ | {"TMPDIR": "/tmp"})


def test_antigravity_can_end_before_it_read_a_long_prompt(tmp_path):
    program = "#!/bin/sh\nexec 3<&0\nsleep 60 >/dev/null & echo $! > left\nexit 2\n"
    try:
        assert antigravity(tmp_path, program, "p" * 300_000).returncode == 2
    finally:
        os.kill(int((tmp_path / "left").read_text()), 9)


def test_antigravity_answers_while_a_server_of_the_agent_runs(tmp_path):
    done = antigravity(tmp_path, AGY.replace("{python}", sys.executable), "Olá" + "p" * 300_000)
    printed = json.loads(done.stdout)
    assert (done.returncode, printed["is_error"], printed["session_id"]) == (0, False, "c-1")
    text, left, tools = json.loads(printed["result"])
    os.kill(left, 9)  # Only Nexus has the process group, and this test is not Nexus.
    assert text == "Olá" + "p" * 300_000 and tools["question_create"] == tools["message_create"] == {"eager": True}
