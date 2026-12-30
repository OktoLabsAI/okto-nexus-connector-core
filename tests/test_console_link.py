"""What survives when the connection between Nexus and another computer is lost."""

import asyncio
import json

import pytest
import pytest_asyncio
from console_pair import Pair

from nexus_connector_core.console import link, pairing
from nexus_connector_core.console.errors import CONTENT_TOO_LARGE, NOT_FOUND, UNREACHABLE, ConsoleError
from nexus_connector_core.console.link import LinkLost, Peer

pytestmark = pytest.mark.asyncio


class Side:
    def __init__(self, serve=None):
        self.done, self.told, self.gate = [], [], asyncio.Event()
        self.gate.set()

        async def work(op, given):
            if op == "refuse":
                raise ConsoleError(NOT_FOUND, "Nothing there.", {"what": 1})
            if op == "bug":
                raise RuntimeError("secret detail")
            await self.gate.wait()
            self.done.append((op, given))
            return {"op": op, **given}

        self.peer = Peer(serve or work, told=self.told.append, name="studio")
        self.run = self.peer.run


@pytest_asyncio.fixture
async def pair():
    pair = Pair(Side(), Side())
    await pair.join()
    yield pair
    pair.nexus.peer.forget()
    pair.machine.peer.forget()


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


async def test_questions_go_both_ways_and_errors_keep_their_meaning(pair):
    assert await pair.nexus.peer.ask("a", {"x": 1}) == {"op": "a", "x": 1}
    assert await pair.machine.peer.ask("b", {}) == {"op": "b"}
    with pytest.raises(ConsoleError) as refused:
        await pair.nexus.peer.ask("refuse", {})
    assert (refused.value.code, refused.value.message, refused.value.details) == (NOT_FOUND, "Nothing there.", {"what": 1})
    with pytest.raises(ConsoleError) as failed:
        await pair.nexus.peer.ask("bug", {})
    assert "secret" not in failed.value.message
    await until(lambda: not pair.machine.peer._work)  # Nothing is kept after the answer arrived.


async def test_work_runs_once_when_the_connection_is_lost_during_it(pair):
    pair.machine.gate.clear()
    question = asyncio.create_task(pair.nexus.peer.ask("once", {}))
    await until(lambda: pair.machine.peer._work)
    await pair.cut()
    pair.machine.gate.set()  # It ends while nobody can hear the answer.
    await until(lambda: pair.machine.done)
    await pair.join()
    assert await question == {"op": "once"}
    assert pair.machine.done == [("once", {})]


async def test_an_answer_that_was_lost_on_the_way_arrives_later(pair):
    pair.machine.gate.clear()
    question = asyncio.create_task(pair.nexus.peer.ask("once", {}))
    await until(lambda: pair.machine.peer._work)
    pair.cable.silent = True
    pair.machine.gate.set()
    await until(lambda: any("answer" in message for message in pair.cable.passed))
    await pair.cut()
    await pair.join()
    assert await question == {"op": "once"}
    assert len(pair.machine.done) == 1


async def test_a_question_without_a_connection_waits_and_then_goes_out(pair):
    await pair.cut()
    questions = [asyncio.create_task(pair.nexus.peer.ask("n", {"n": n})) for n in range(20)]
    await asyncio.sleep(0.01)
    await pair.join()
    await asyncio.gather(*questions)
    assert [given["n"] for _, given in pair.machine.done] == list(range(20))  # In the order of the person.


async def test_patience_ends_only_without_a_connection(pair):
    pair.machine.gate.clear()
    question = asyncio.create_task(pair.nexus.peer.ask("long", {}, patience=0.05))
    await asyncio.sleep(0.15)
    assert not question.done()
    await pair.cut()
    with pytest.raises(ConsoleError) as error:
        await question
    assert error.value.code == UNREACHABLE and error.value.message == "studio does not answer now."
    pair.machine.gate.set()
    await pair.join()  # The other side forgets the answer that nobody waits for.
    await until(lambda: not pair.machine.peer._work)


async def test_a_new_process_on_the_other_side_never_repeats_sent_work(pair):
    pair.machine.gate.clear()
    sent = asyncio.create_task(pair.nexus.peer.ask("sent", {}, patience=None))
    await until(lambda: pair.machine.peer._work)
    await pair.cut()
    unsent = asyncio.create_task(pair.nexus.peer.ask("unsent", {}, patience=None))
    await asyncio.sleep(0)
    pair.machine = Side()
    await pair.join()
    with pytest.raises(ConsoleError) as error:
        await sent
    assert error.value.details == {"restarted": True}
    assert await unsent == {"op": "unsent"}
    assert pair.machine.done == [("unsent", {})]


async def test_work_for_an_earlier_process_does_not_answer_a_new_one(pair):
    pair.machine.gate.clear()
    first = asyncio.create_task(pair.nexus.peer.ask("old", {}, patience=0.01))
    await until(lambda: pair.machine.peer._work)
    await pair.cut()
    with pytest.raises(ConsoleError):
        await first
    pair.nexus = Side()
    await pair.join()
    question = asyncio.create_task(pair.nexus.peer.ask("new", {}))  # It has the same number as the old one.
    await asyncio.sleep(0.02)
    pair.machine.gate.set()
    assert await question == {"op": "new"}


async def test_a_silent_connection_ends_on_both_sides(monkeypatch):
    monkeypatch.setattr(link, "PING_SECONDS", 0.02)
    monkeypatch.setattr(link, "SILENT_SECONDS", 0.1)
    pair = Pair(Side(), Side())
    await pair.join()
    await asyncio.sleep(0.3)  # The pings hold a connection that nobody uses.
    assert pair.nexus.peer.connected.is_set() and pair.machine.peer.connected.is_set()
    pair.cable.silent = True
    async with asyncio.timeout(1):
        await asyncio.gather(*pair.running)
    assert not pair.nexus.peer.connected.is_set() and not pair.machine.peer.connected.is_set()


async def test_a_newer_connection_takes_over(pair):
    old, cable = pair.running, pair.cable
    await pair.join()
    async with asyncio.timeout(5):
        await asyncio.gather(*old)
    assert cable.cut and await pair.nexus.peer.ask("a", {}) == {"op": "a"}


async def test_a_message_that_is_not_valid_ends_only_the_connection(pair):
    pair.cable.right.inbox.put_nowait('{"ask": 1}')
    async with asyncio.timeout(5):
        await asyncio.gather(*pair.running)
    await pair.join()
    assert await pair.nexus.peer.ask("a", {}) == {"op": "a"}


async def test_a_message_that_is_too_large_is_refused_and_the_connection_stays(pair, monkeypatch):
    monkeypatch.setattr(link, "MAX_MESSAGE", 1000)
    with pytest.raises(ConsoleError) as question:
        await pair.nexus.peer.ask("a", {"text": "\u00e9" * 200})  # In JSON, each one has six letters.
    assert question.value.code == CONTENT_TOO_LARGE and not pair.nexus.peer._questions

    async def much(op, given):
        return "x" * 1000

    pair.machine.peer._serve = much
    with pytest.raises(ConsoleError) as answer:
        await pair.nexus.peer.ask("a", {})
    assert answer.value.code == CONTENT_TOO_LARGE and pair.nexus.peer.connected.is_set()


async def test_the_pairing_code_changes_with_every_part():
    from nexus_connector_core.console.pairing import digest, pairing_code, valid_name

    parts = dict(certificate="a" * 64, token_hash="b" * 64, computer="one", nexus="two")
    code = pairing_code(**parts)
    assert len(code) == 7 and code[3] == "-" and not set(code) & set("IO01")
    assert pairing_code(**parts) == code
    assert all(pairing_code(**parts | {name: parts[name] + "x"}) != code for name in parts)
    assert digest("ab", "c") != digest("a", "bc")
    assert valid_name("Studio-2.local") and not any(valid_name(name) for name in ("", "-a", "a b", "a/b", None, "x" * 41))


class _Script:
    """The answers of Nexus in order, and what the computer sent."""

    def __init__(self, *answers):
        self.answers, self.sent = list(answers), []

    async def send_object(self, message):
        self.sent.append(message)

    async def receive_object(self):
        if not self.answers:
            raise LinkLost("gone")
        return self.answers.pop(0)


async def test_a_new_computer_never_sends_its_token_while_it_waits_for_the_person():
    wire, shown = _Script({"number": "n"}, {"wait": "studio"}, {"allowed": "studio"}), []

    async def show(*found):
        shown.append(found)

    name = await pairing.ask_to_join(wire, certificate="c", token="secret", about={"name": None}, show=show)
    assert name == "studio" and "secret" not in json.dumps(wire.sent)
    hello, number = wire.sent
    assert hello["pair"] == pairing.digest("secret") and hello["promise"] == pairing.digest(number["number"])
    assert shown == [("studio", pairing.pairing_code(certificate="c", token_hash=hello["pair"], computer=number["number"], nexus="n"))]


async def test_a_refusal_says_why_and_a_strange_answer_ends_the_connection():
    with pytest.raises(pairing.Refused) as refused:
        await pairing.enter(_Script({"refused": "removed", "message": "Gone."}), token="t", boot="b", about={})
    assert (refused.value.reason, refused.value.message) == ("removed", "Gone.")
    for strange in ({}, {"welcome": 1}, {"allowed": "studio"}):
        with pytest.raises(LinkLost):
            await pairing.enter(_Script(strange), token="t", boot="b", about={})


async def test_what_arrives_before_the_person_confirmed_is_never_shown():
    async def show(name, code):
        raise AssertionError(name)

    copy = "studio?" + "\n" * 80 + "  studio   ABC-DEF\n\nDoes Nexus show the code ABC-DEF for studio?"
    for wanted, given in ((None, copy), (None, "ABC-DEF"), (None, "abc-def"), ("studio", copy), ("studio", "other"), (None, "a b")):
        wire = _Script({"number": "n"}, {"wait": given}, {"allowed": given})
        with pytest.raises(LinkLost):
            await pairing.ask_to_join(wire, certificate="c", token="t", about={"name": wanted}, show=show)
    with pytest.raises(pairing.Refused) as refused:
        await pairing.ask_to_join(_Script({"refused": "x\n" * 99, "message": "No.\n\x1b[2J" + "y" * 999}), certificate="c", token="t",
                                  about={"name": None}, show=show)
    assert "\n" not in refused.value.message and "\x1b" not in refused.value.message and len(refused.value.message) == 400


async def test_the_name_does_not_change_after_the_person_confirmed_it():
    async def show(name, code):
        pass

    with pytest.raises(LinkLost):
        await pairing.ask_to_join(_Script({"number": "n"}, {"wait": "studio"}, {"allowed": "other"}), certificate="c", token="t",
                                  about={"name": None}, show=show)
    with pytest.raises(LinkLost):
        await pairing.enter(_Script({"welcome": "a\nb", "boot": "b"}), token="t", boot="b", about={})
