"""Nexus uses the harnesses of another computer through a connection that breaks."""

import asyncio
import json
import os
import pathlib
import re
import time
import uuid

import pytest
import pytest_asyncio
from console_pair import Pair, install_harness

from nexus_connector_core.console import link as link_module
from nexus_connector_core.console import machine as machine_module
from nexus_connector_core.console import remote as remote_module
from nexus_connector_core.console.errors import CONFLICT, UNREACHABLE, VALIDATION_ERROR, ConsoleError
from nexus_connector_core.console.harness import Launch
from nexus_connector_core.console.machine import Machine
from nexus_connector_core.console.remote import RemoteHost

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name != "posix", reason="The console needs a pseudo terminal.")]


class Tools:
    def __init__(self):
        self.keys = {}

    def issue(self, agent_id):
        key = f"key-{len(self.keys)}"
        self.keys[key] = agent_id
        return "http://127.0.0.1:1/mcp", key

    def revoke(self, key):
        self.keys.pop(key, None)


async def nothing(op, given):
    raise AssertionError(op)


@pytest_asyncio.fixture
async def pair(tmp_path, monkeypatch):
    install_harness(monkeypatch, tmp_path)
    (tmp_path / "project").mkdir()
    tools = Tools()
    pair = Pair(RemoteHost("studio", nothing), Machine(tmp_path / "state", tools=tools))
    pair.tools, pair.home, pair.folder = tools, tmp_path, os.path.realpath(tmp_path / "project")
    await pair.join()
    yield pair
    pair.nexus.peer.forget()
    await pair.machine.shutdown()


def launch(pair, **values):
    return Launch(**dict(agent_id="ana", harness="claude_code", folder=pair.folder, session=str(uuid.uuid4()), tools=True) | values)


class Window:
    """What a browser shows."""

    def __init__(self, viewer):
        self.viewer, self.output, self.events = viewer, b"", []
        self.task = asyncio.create_task(self.follow())

    async def follow(self):
        while True:
            item = await self.viewer.read()
            if isinstance(item, bytes):
                self.output += item
            else:
                self.events.append(item)
                if item["type"] == "start" and item["replay"]:
                    self.output = b""

    async def see(self, text):
        async with asyncio.timeout(10):
            while text.encode() not in self.output:
                await asyncio.sleep(0.01)

    async def hear(self, kind):
        async with asyncio.timeout(10):
            while not any(event["type"] == kind for event in self.events):
                await asyncio.sleep(0.01)
        return next(event for event in self.events if event["type"] == kind)


async def test_the_other_computer_looks_like_this_one(pair):
    host = pair.nexus
    assert (await host.harnesses())["claude_code"] == {"available": True, "version": "2.1.358"}
    assert await host.folder(pair.folder + "/") == pair.folder
    assert [item["name"] for item in (await host.folders(str(pair.home)))["folders"]] == ["bin", "claude", "project"]
    with pytest.raises(ConsoleError) as error:
        await host.folder("/no/such/folder")
    assert error.value.code == VALIDATION_ERROR
    with pytest.raises(ConsoleError, match="supported harnesses"):
        await host.sessions("other")

    first = launch(pair)
    await host.open(first, columns=90, rows=20)
    window = Window(host.attach("ana"))
    await window.see("READY")
    window.viewer.write(b"hello there\n")
    await window.see("SAID hello there")
    window.viewer.resize(91, 21)
    window.viewer.write(b"size\n")
    await window.see("SIZE 91x21")
    assert host.running() == host.live() == {"ana"}
    assert await host.opened("ana") == first.session
    assert await host.reported("ana", first.session) == [first.session, pair.folder]
    facts = await host.inspect("ana", "claude_code", pair.folder, [first.session, "never-used"])
    assert facts["program"] and facts["folder"] and facts["report"][0] == first.session
    assert facts["kept"] == facts["spent"] == [first.session]
    state = (await host.overview({"ana": dict(harness="claude_code", folder=pair.folder, conversations=[first.session]),
                                  "bob": dict(harness="pi", folder=pair.folder, conversations=[])}))
    assert state["ana"]["open"] == first.session and state["ana"]["kept"] == [first.session]
    assert (state["bob"]["open"], state["bob"]["state"]) == (None, "off")
    found = (await host.sessions("claude_code"))["sessions"]
    assert [(item["session_id"], item["request"]) for item in found] == [(first.session, "hello there")]
    assert (await host.session("claude_code", first.session))["folder"] == pair.folder
    assert await host.session("claude_code", "not-a-session") is None

    assert list(pair.tools.keys.values()) == ["ana"]
    window.viewer.write(b"exit\n")
    assert (await window.hear("ended"))["code"] == 3
    async with asyncio.timeout(5):
        while host.running():
            await asyncio.sleep(0.01)
    assert not pair.tools.keys


async def test_a_terminal_continues_exactly_after_each_lost_connection(pair):
    await pair.nexus.open(launch(pair), columns=80, rows=24)
    window = Window(pair.nexus.attach("ana"))
    await window.see("READY")
    process = pair.machine.host.terminals._live("ana")._process.pid
    window.viewer.write(b"count 1500\n")
    for at in ("n00100", "n00500", "n00900"):
        await window.see(at)
        await pair.cut()
        await asyncio.sleep(0.1)
        await pair.join()
    await window.see("n01499")
    numbers = re.findall(rb"n(\d{5})", window.output)
    assert [int(number) for number in numbers] == list(range(1500))
    assert [event["type"] for event in window.events] == ["start"] + ["waiting", "resumed"] * 3
    assert pair.machine.host.terminals._live("ana")._process.pid == process


async def test_a_new_nexus_finds_the_terminal_and_its_output(pair):
    await pair.nexus.open(launch(pair), columns=80, rows=24)
    window = Window(pair.nexus.attach("ana"))
    await window.see("READY")
    await pair.cut()
    pair.nexus = RemoteHost("studio", nothing)
    assert not pair.nexus.running()
    window = Window(pair.nexus.attach("ana"))
    assert (await window.hear("waiting")) == {"type": "waiting"}
    await pair.join()
    await window.see("READY")
    assert window.events[-1]["replay"]
    window.viewer.write(b"again\n")
    await window.see("SAID again")
    async with asyncio.timeout(5):
        while pair.nexus.running() != {"ana"}:
            await asyncio.sleep(0.01)


async def test_a_window_without_a_terminal_says_so(pair):
    await Window(pair.nexus.attach("ana")).hear("gone")


async def test_keys_of_an_old_window_never_reach_the_next_terminal(pair):
    await pair.nexus.open(launch(pair), columns=80, rows=24)
    old = Window(pair.nexus.attach("ana"))
    await old.see("READY")
    await pair.nexus.open(launch(pair), columns=80, rows=24)
    await old.hear("ended")
    new = Window(pair.nexus.attach("ana"))
    await new.see("READY")
    old.viewer.write(b"lost\n")
    new.viewer.write(b"kept\n")
    await new.see("SAID kept")
    assert b"lost" not in new.output


async def test_a_message_enters_the_open_terminal(pair):
    await pair.nexus.open(launch(pair), columns=80, rows=24)
    window = Window(pair.nexus.attach("ana"))
    async with asyncio.timeout(10):
        while not await pair.nexus.deliver("ana", "Message from Bob", 7):
            await asyncio.sleep(0.05)
    await window.see("WOKEN Message from Bob")
    state = (await pair.nexus.overview({"ana": dict(harness="claude_code", folder=pair.folder, conversations=[])}))["ana"]
    assert state["state"] == "working" and state["entered"][0] == "7"
    assert not await pair.nexus.deliver("bob", "Nobody is there")


async def test_a_message_enters_a_terminal_once_when_its_answer_was_lost(pair):
    ana = launch(pair)
    await pair.nexus.open(ana, columns=80, rows=24)
    window = Window(pair.nexus.attach("ana"))
    async with asyncio.timeout(10):
        while not await pair.nexus.deliver("ana", "Pay the invoice", "7-msg_a"):
            await asyncio.sleep(0.05)
    await window.see("Pay the invoice")
    await pair.cut()
    await pair.join()  # Nexus did not hear the answer, or it is a new process.
    assert await asyncio.gather(*(pair.nexus.deliver("ana", "Pay the invoice", "7-msg_a") for _ in range(3))) == [True] * 3
    async with asyncio.timeout(10):
        while not await pair.nexus.deliver("ana", "And the next one", "7-msg_b"):
            await asyncio.sleep(0.05)
    await window.see("And the next one")
    assert window.output.count(b"Pay the invoice") == 1


async def test_a_window_that_does_not_read_holds_no_memory(pair, monkeypatch):
    monkeypatch.setattr(remote_module, "VIEWER_BYTES", 5000)
    ana = launch(pair)
    await pair.nexus.open(ana, columns=80, rows=24)
    slow, window = pair.nexus.attach("ana"), Window(pair.nexus.attach("ana"))
    await window.see("READY")
    window.viewer.write(b"count 1000\n")
    await window.see("n00999")
    kinds = []
    while not slow._queue.empty():
        item = await slow.read()
        kinds.append(item if isinstance(item, bytes) else item["type"])
    assert kinds[0] == "start" and kinds[-1] == "lagged" and sum(len(item) for item in kinds if isinstance(item, bytes)) <= 5000
    assert list(pair.nexus._viewers.values()) == [window.viewer]


async def test_a_computer_tells_only_about_the_agents_that_nexus_asked_for(pair):
    idle = {"state": "idle", "since": None, "typed": None, "entered": None, "open": None, "kept": []}

    async def tells(op, given):
        return answer

    pair.machine.peer._serve = tells
    answer = {"ana": dict(idle), "somebody": dict(idle)}
    assert set(await pair.nexus.overview({"ana": {}})) == {"ana"}
    for answer in (1, {"ana": 1}, {"ana": {}}, *({"ana": idle | {"since": value}} for value in ("x", -9e9, 1e300, float("nan"))),
                   *({"ana": idle | change} for change in ({"typed": "x"}, {"state": {}}, {"state": "new"}, {"open": 1}, {"kept": [1]}))):
        with pytest.raises(ConsoleError) as error:
            await pair.nexus.overview({"ana": {}})
        assert error.value.code == UNREACHABLE


async def runs(pair):
    path = pair.home / "claude" / "runs"
    return path.read_text().splitlines() if path.exists() else []


async def test_an_answer_runs_once_through_lost_connections_and_a_new_nexus(pair):
    work = launch(pair, session=None, turn=True)
    first = asyncio.create_task(pair.nexus.turn("m1-1", work, "slow question"))
    async with asyncio.timeout(10):
        while not await runs(pair):
            await asyncio.sleep(0.01)
    await pair.cut()
    await pair.join()
    assert (await first)["answer"] == "Answer to slow question"
    await pair.cut()
    pair.nexus = RemoteHost("studio", nothing)  # Nexus stopped before it wrote the answer down.
    await pair.join()
    assert (await pair.nexus.turn("m1-1", work, "slow question"))["answer"] == "Answer to slow question"
    assert await runs(pair) == ["slow question"]
    assert not pair.tools.keys
    await pair.nexus.turn_taken("m1-1")
    assert not list((pair.home / "state" / "answers").iterdir())


async def test_an_answer_stays_when_the_connector_restarts(pair):
    work = launch(pair, session=None, turn=True, tools=False)
    assert (await pair.nexus.turn("m1-1", work, "one"))["answer"] == "Answer to one"
    failed = await pair.nexus.turn("m1-2", work, "break this")
    assert failed["error"][0] == CONFLICT and "answer" not in failed
    running = asyncio.create_task(pair.nexus.turn("m1-3", work, "endless"))
    async with asyncio.timeout(10):
        while "endless" not in await runs(pair):
            await asyncio.sleep(0.01)
    await pair.cut()
    await pair.machine.shutdown()
    pair.machine = Machine(pair.home / "state", tools=pair.tools)
    pair.machine.clean()
    await pair.join()
    assert (await pair.nexus.turn("m1-1", work, "one"))["answer"] == "Answer to one"
    stopped = await running
    assert "stopped" in stopped["error"][1]
    assert await runs(pair) == ["one", "break this", "endless"]


async def test_a_crash_during_an_answer_never_repeats_it(pair):
    await asyncio.to_thread(pair.machine._write, "m1-9", None)  # It started, and then the process was killed.
    with pytest.raises(ConsoleError, match="stopped before the harness finished"):
        await pair.nexus.turn("m1-9", launch(pair, session=None, turn=True), "once")
    assert await runs(pair) == []


async def test_the_person_can_stop_an_answer(pair):
    running = asyncio.create_task(pair.nexus.turn("m1-1", launch(pair, session=None, turn=True), "endless"))
    async with asyncio.timeout(10):
        while not await runs(pair):
            await asyncio.sleep(0.01)
    await pair.nexus.turn_stop("m1-1")
    assert "stopped" in (await running)["error"][1]


async def test_stop_reaches_a_computer_that_was_away(pair):
    answer = asyncio.create_task(pair.nexus.turn("t-1", launch(pair, session=None, turn=True), "endless"))
    async with asyncio.timeout(10):
        while "endless" not in await runs(pair):
            await asyncio.sleep(0.05)
    await pair.cut()
    stop = asyncio.create_task(pair.nexus.turn_stop("t-1"))
    await asyncio.sleep(0.05)
    assert [question.patience for question in pair.nexus.peer._questions.values()] == [None, None] and pair.machine.busy()
    await pair.join()
    await asyncio.wait_for(stop, 5)
    assert not pair.machine.busy() and "stopped" in (await answer)["error"][1]


async def test_an_answer_of_five_hours_arrives(pair, monkeypatch):
    loop = asyncio.get_running_loop()
    answer = asyncio.create_task(pair.nexus.turn("m1-1", launch(pair, session=None, turn=True), "slow question"))
    async with asyncio.timeout(10):
        while not await runs(pair):
            await asyncio.sleep(0.01)
    now = loop.time
    monkeypatch.setattr(loop, "time", lambda: now() + 5 * 3600)  # Every clock that runs for it ends now.
    async with asyncio.timeout(5):
        await asyncio.gather(*pair.running)  # The connection heard nothing for too long.
    assert pair.machine.busy() and list(pair.tools.keys.values()) == ["ana"]  # Its tools still have their key.
    await pair.join()
    assert (await asyncio.wait_for(answer, 10))["answer"] == "Answer to slow question"
    assert await runs(pair) == ["slow question"] and not pair.tools.keys


async def test_an_answer_outlives_each_wait_of_the_connection(pair, monkeypatch):
    monkeypatch.setattr(link_module, "PING_SECONDS", 0.05)
    monkeypatch.setattr(link_module, "SILENT_SECONDS", 0.3)
    await pair.cut()
    await pair.join()
    answer = asyncio.create_task(pair.nexus.turn("m1-1", launch(pair, session=None, turn=True), "slow question"))
    assert (await asyncio.wait_for(answer, 10))["answer"] == "Answer to slow question"
    assert sum("now" in message for message in pair.cable.passed) > 20 and not pair.cable.cut


async def test_a_stop_that_arrives_together_with_its_question_counts(pair, monkeypatch):
    saved = pair.machine._saved
    monkeypatch.setattr(pair.machine, "_saved", lambda turn: time.sleep(0.2) or saved(turn))
    answer = asyncio.create_task(pair.nexus.turn("m1-1", launch(pair, session=None, turn=True), "endless"))
    await asyncio.sleep(0)
    await pair.nexus.turn_stop("m1-1")
    with pytest.raises(ConsoleError, match="was stopped"):
        await answer
    assert not pair.machine.busy() and await runs(pair) == []


async def test_nothing_runs_on_after_nexus_wrote_down_its_end(pair):
    answer = asyncio.create_task(pair.nexus.turn("m1-1", launch(pair, session=None, turn=True), "endless"))
    async with asyncio.timeout(10):
        while not await runs(pair):
            await asyncio.sleep(0.01)
    answer.cancel()  # Nexus had another reason to give up. It does not say stop.
    await pair.nexus.turn_taken("m1-1")
    assert not pair.machine.busy() and not pair.tools.keys
    assert not list((pair.home / "state" / "answers").iterdir())


async def test_two_agents_receive_the_same_file_at_the_same_time(pair, monkeypatch):
    monkeypatch.setattr(remote_module, "FILE_PART", 1000)
    source = pair.home / "report.bin"
    source.write_bytes(os.urandom(20_500))
    paths = await asyncio.gather(*(pair.nexus.send_file("w1", "a1", "report.bin", str(source)) for _ in range(4)))
    assert len(set(paths)) == 1 and pathlib.Path(paths[0]).read_bytes() == source.read_bytes()


async def test_files_arrive_whole_and_only_once(pair, monkeypatch):
    monkeypatch.setattr(remote_module, "FILE_PART", 1000)
    source = pair.home / "report.bin"
    for size in (0, 999, 1000, 5500):
        source.write_bytes(os.urandom(size))
        path = await pair.nexus.send_file("project-1", f"art-{size}", "../my report?.bin", str(source))
        assert open(path, "rb").read() == source.read_bytes()
        assert path == str(pair.home / "state" / "files" / "project-1" / f"art-{size}" / "_my report?.bin")
        assert os.stat(path).st_mode & 0o777 == 0o600
    before = len(pair.cable.passed)
    assert await pair.nexus.send_file("project-1", "art-5500", "../my report?.bin", str(source)) == path
    assert not any(message.get("op") == "put_file" for message in pair.cable.passed[before:])
    for place, item in (("..", "a"), ("a", ".."), ("a/b", "c")):
        with pytest.raises(ConsoleError):
            await pair.nexus.send_file(place, item, "x", str(source))
    window_launch = launch(pair, received="project-1", readable=("/one/",))
    await pair.nexus.open(window_launch, columns=300, rows=24)
    window = Window(pair.nexus.attach("ana"))
    await window.see(f"Read(/{pair.home}/state/files/project-1/**)")


async def test_nexus_cannot_send_other_programs_or_options(pair):
    host = pair.nexus
    for wrong in (dict(harness="bash"), dict(model="--dangerous"), dict(folder="relative"), dict(session="--resume"),
                  dict(permission_mode="bypassPermissions"), dict(thinking="--x")):
        with pytest.raises(ConsoleError) as error:
            launch(pair, **wrong)
        assert error.value.code == VALIDATION_ERROR
        values = machine_module.launch_values(launch(pair)) | wrong
        with pytest.raises(ConsoleError) as error:
            await host.peer.ask("open", {"launch": values, "columns": 80, "rows": 24})
        assert error.value.code == VALIDATION_ERROR
    with pytest.raises(ConsoleError, match="Update"):
        await host.peer.ask("shutdown", {})
    with pytest.raises(ConsoleError, match="different versions"):
        await host.peer.ask("open", {"launch": {"command": "rm"}, "columns": 80, "rows": 24})


async def test_a_page_does_not_wait_for_a_computer_that_is_away(pair):
    await pair.cut()
    assert await pair.nexus.harnesses() == {}
    async with asyncio.timeout(0.5):
        with pytest.raises(ConsoleError) as error:
            await pair.nexus.overview({})
    assert error.value.code == UNREACHABLE and "studio is not connected now" in error.value.message


async def test_times_follow_the_clock_of_nexus(pair, monkeypatch):
    pair.nexus.peer.behind = 3600.0  # The clock of the other computer is one hour late.
    await pair.nexus.open(launch(pair), columns=80, rows=24)
    window = Window(pair.nexus.attach("ana"))
    await window.see("READY")
    session = await pair.nexus.opened("ana")
    facts = await pair.nexus.inspect("ana", "claude_code", pair.folder, [])
    local = pair.machine.host.reports.read("ana")
    assert facts["report"] == [session, local[2] + 3600.0]


async def test_the_messages_are_json():
    values = machine_module.launch_values(Launch("ana", "pi", "/tmp", readable=("/a/",)))
    assert machine_module.read_launch(json.loads(json.dumps(values))) == Launch("ana", "pi", "/tmp", readable=("/a/",))
