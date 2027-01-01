"""The proof of a stop is never lost, whatever happens to the receipt, the disk or the computer."""
import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from nexus_connector_core.journal import SQLiteJournal
from nexus_connector_core.models import ProcessBirthEvidence
from nexus_connector_core.native.process import birth, linux_process, linux_recovery, macos_process, spawn_owned_process
from nexus_connector_core.native.process.launch_exclusion import HostLaunchExclusion
from nexus_connector_core.native.process.launch_recovery import recover_process_launch
from nexus_connector_core.native.process.macos_process import OwnedDarwinPopen
from nexus_connector_core.native.process.macos_recovery import recover_receipt
from nexus_connector_core.native.process.recovery import prove_never_started, recover_launch_container, recover_owned_container
from nexus_connector_core.native.process.windows_process import OwnedWindowsPopen
from nexus_connector_core.process_launch_control import ProcessLaunchController
from test_process_launch_storage import admitted, identity

posix = pytest.mark.skipif(os.name != "posix", reason="Uses POSIX descriptors.")
darwin = pytest.mark.skipif(sys.platform != "darwin", reason="Uses launchd.")

# The real Linux guardian. Other systems have no subreaper, no pidfd and no /proc, so only these are replaced.
_GUARDIAN = """
import ctypes, os, signal, sys
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
from nexus_connector_core.native.process import linux_process_guardian as guardian
if sys.platform != 'linux':
    guardian.ctypes = SimpleNamespace(CDLL=lambda *_, **__: SimpleNamespace(prctl=lambda *_: 0))
    def pipe2(flags):
        ends = os.pipe()
        [os.set_blocking(end, False) for end in ends]
        return ends
    os.pipe2, os.O_CLOEXEC = pipe2, 0
    guardian.pidfd_open, guardian._children = lambda pid: os.pipe()[0], lambda: []
guardian._RECEIPT_KEEP_SECONDS = .05
owner, cancel, proof, receipt = map(int, sys.argv[2:])
guardian.run(owner, cancel, proof, ['/bin/sleep', '60'], receipt)
"""


def guardian(*descriptors):
    return [sys.executable, "-c", _GUARDIAN, str(Path(birth.__file__).parents[3]), *map(str, descriptors)]


@posix
def test_linux_guardian_sends_the_proof_when_the_receipt_fails(tmp_path):
    receipt = tmp_path / "receipt"
    receipt.touch()
    owner, owner_end = os.pipe()
    cancel, cancel_end = os.pipe()
    proof_end, proof = os.pipe()
    refused = os.open(receipt, os.O_RDONLY)  # Each write fails, as on a full disk.
    try:
        os.close(owner_end)  # The owner left before the harness started.
        result = subprocess.run(
            guardian(owner, cancel, proof, refused), pass_fds=(owner, cancel, proof, refused),
            capture_output=True, text=True, timeout=30)
        os.close(proof)
        assert os.read(proof_end, 1) == b"D", result.stderr
        assert receipt.read_bytes() == b""
    finally:
        for descriptor in (owner, cancel, cancel_end, proof_end, refused):
            os.close(descriptor)


@posix
def test_linux_guardian_keeps_the_receipt_of_a_long_session_young(tmp_path):
    """systemd removes files from /tmp that are ten days old. Then the next owner would find no proof."""
    receipt = tmp_path / "receipt"
    receipt.touch()
    os.utime(receipt, (1, 1))
    owner, owner_end = os.pipe()
    cancel, cancel_end = os.pipe()
    proof_end, proof = os.pipe()
    written = os.open(receipt, os.O_WRONLY)
    process = subprocess.Popen(guardian(owner, cancel, proof, written), pass_fds=(owner, cancel, proof, written))
    try:
        for descriptor in (owner, cancel, proof, written):
            os.close(descriptor)
        deadline = time.monotonic() + 20
        while receipt.stat().st_mtime == 1 and time.monotonic() < deadline:
            time.sleep(.02)
        assert receipt.stat().st_mtime > 1 and receipt.read_bytes() == b""
        os.close(cancel_end)
        assert process.wait(20) is not None and os.read(proof_end, 1) == b"D"
        assert receipt.read_bytes() == linux_recovery._STOPPED
    finally:
        os.close(owner_end)  # The owner left. The guardian ends in any case.
        process.wait(20)
        os.close(proof_end)


@posix
def test_linux_owner_proves_the_stop_when_no_guardian_came_to_life(tmp_path, monkeypatch):
    monkeypatch.setattr(linux_process, "sys", SimpleNamespace(platform="linux", executable=str(tmp_path / "removed")))
    monkeypatch.setattr(linux_process, "pidfd_open", lambda pid: os.open(os.devnull, os.O_RDONLY))
    receipts = tmp_path / "receipts"
    receipts.mkdir(0o700)
    monkeypatch.setattr(linux_recovery, "_directory", lambda: os.open(receipts, os.O_RDONLY))
    container = "linux-guardian:" + "a" * 32
    with pytest.raises(FileNotFoundError):
        linux_process.OwnedLinuxPopen(["/bin/sh"], cwd="/", env={}, container_id=container)
    assert linux_recovery.recover_receipt(container) == "STOPPED"


def darwin_container():
    return "darwin-launchd:" + macos_process.new_job_label()


def start(container, argv=("/bin/sleep", "60"), directory="/"):
    return OwnedDarwinPopen(argv, cwd=directory, env=dict(os.environ), container_id=container)


@darwin
def test_macos_guardian_proves_that_a_harness_could_not_start(tmp_path):
    broken, container = tmp_path / "broken", darwin_container()
    broken.write_bytes(b"\0")
    broken.chmod(0o755)
    with pytest.raises(OSError, match="native_spawn"):
        start(container, [str(broken)])
    assert recover_receipt(container, timeout_seconds=10) == "STOPPED"


@darwin
@pytest.mark.parametrize("fault", ["refused", "lost"])
def test_macos_owner_proves_the_stop_when_no_guardian_came(monkeypatch, fault):
    """launchd refuses the job, or never starts it, for example after an update removed the Python."""
    container = darwin_container()
    monkeypatch.setattr(macos_process, "ACCEPT_TIMEOUT_SECONDS", .3)
    monkeypatch.setattr(macos_process, "launchctl", lambda *_, **__: SimpleNamespace(
        returncode=5 if fault == "refused" else 0, stderr=""))
    with pytest.raises(OSError, match="refused" if fault == "refused" else "did not connect"):
        start(container)
    assert recover_receipt(container) == "STOPPED"


@darwin
def test_macos_owner_leaves_the_proof_to_a_guardian_that_took_the_config(monkeypatch):
    container = darwin_container()

    def taken(*command, **_):
        if command[0] == "bootstrap":
            Path(command[2]).with_name("config.json").unlink()
        return SimpleNamespace(returncode=0, stderr="")
    monkeypatch.setattr(macos_process, "ACCEPT_TIMEOUT_SECONDS", .3)
    monkeypatch.setattr(macos_process, "launchctl", taken)
    with pytest.raises(OSError, match="did not connect"):
        start(container)
    assert recover_receipt(container) == "UNKNOWN"


# The owner prints the identity of its session, and then dies at the wanted moment.
_OWNER = """
import dataclasses, json, os, sys, time
from nexus_connector_core.native.process import birth, macos_process
if sys.argv[2] == 'handoff':
    receive = macos_process.OwnedDarwinPopen._receive
    macos_process.OwnedDarwinPopen._receive = lambda *_: os._exit(9)
process = macos_process.OwnedDarwinPopen(['/bin/sleep', '60'], cwd='/', env=dict(os.environ), container_id=sys.argv[1])
os.unlink(f'/tmp/nexus-core-darwin-containers-{os.getuid()}/' + process._label)
print(json.dumps(dataclasses.asdict(birth.snapshot_owned_process_birth(process))), flush=True)
os._exit(9)
"""


@darwin
@pytest.mark.parametrize("moment", ["handoff", "later"])
def test_macos_next_owner_waits_for_the_proof(moment):
    """The owner dies before it has the harness, or its receipt was removed during a long session."""
    container = darwin_container()
    owner = subprocess.run([sys.executable, "-c", _OWNER, container, moment], capture_output=True, text=True, timeout=30)
    assert owner.returncode == 9, owner.stderr
    if moment == "later":
        evidence = ProcessBirthEvidence(**json.loads(owner.stdout))
        assert recover_owned_container(evidence, stop=True, timeout_seconds=20) == "STOPPED"
    else:
        assert recover_receipt(container, timeout_seconds=20) == "STOPPED"
    # The dead owner cannot remove its job.
    macos_process.launchctl("bootout", f"gui/{os.getuid()}/{container.partition(':')[2]}")


@darwin
def test_macos_owner_reads_the_receipt_when_the_last_message_is_lost():
    container = darwin_container()
    process = start(container)
    real, process._control = process._control, socket.socketpair()[0]  # Its other end is closed.
    real.close()  # The guardian ends the harness, and nobody reads its message.
    assert recover_receipt(container, timeout_seconds=20) == "STOPPED"
    process.wait(timeout=20)
    assert process.tree_stopped and not process._owns_slot
    for stream in (process.stdin, process.stdout, process.stderr):
        stream.close()


@pytest.mark.skipif(sys.platform not in ("linux", "darwin"), reason="Windows proves it by the absent job.")
@pytest.mark.parametrize("fault", ["start", "authority"])
def test_a_start_that_failed_before_its_process_is_proven(tmp_path, fault):
    """Otherwise the session stays unknown, and Nexus never ends."""
    launch, asked = plan(), []

    def authority():
        asked.append(1)
        if fault == "authority" and len(asked) == 2:
            raise RuntimeError("The lease ended after the claim.")

    def failing():
        raise RuntimeError("The version check took too long.")

    async def run():
        journal = SQLiteJournal(tmp_path / "journal.db")
        controller = ProcessLaunchController(journal, HostLaunchExclusion())
        try:
            await admitted(journal, launch)
            await journal.prepare_process_launch(launch)
            with pytest.raises(RuntimeError):
                await controller.produce(launch, validate_authority=authority, start=failing,
                                         start_failed=prove_never_started)
            recovered = await controller.recover(launch, validate_authority=lambda: None,
                                                 stop_container=recover_launch_container)
            assert recovered.state == "STOPPED"
        finally:
            await journal.aclose()
    asyncio.run(run())


@darwin
def test_a_failed_start_leaves_the_proof_of_its_process_to_the_guardian(tmp_path):
    launch = plan()
    process = start(launch.container_id)
    prove_never_started(launch)
    assert recover_receipt(launch.container_id) == "UNKNOWN"
    process.kill()
    process.wait(timeout=20)
    assert recover_receipt(launch.container_id) == "STOPPED"
    for stream in (process.stdin, process.stdout, process.stderr):
        stream.close()


@darwin
@pytest.mark.parametrize("receipt", ["removed", "refused"])
def test_macos_stop_is_proven_without_its_receipt(tmp_path, receipt):
    """macOS removes the files of /tmp after three days. A session can run longer."""
    process = spawn_owned_process([sys.executable, "-c", "import time; time.sleep(60)"],
                                  cwd=str(tmp_path), env=dict(os.environ))
    path = Path(f"/tmp/nexus-core-darwin-containers-{os.getuid()}/{process._label}")
    evidence = birth.snapshot_owned_process_birth(process)
    path.unlink() if receipt == "removed" else path.write_bytes(b"foreign")
    process.kill()
    process.wait(timeout=30)
    assert process.tree_stopped and not process._owns_slot
    # The next owner can read the proof again when the file could be made.
    assert recover_owned_container(evidence) == ("STOPPED" if receipt == "removed" else "UNKNOWN")
    for stream in (process.stdin, process.stdout, process.stderr):
        stream.close()


class Darwin(OwnedDarwinPopen):
    """The real observer with a socket in place of its guardian."""

    def __init__(self):
        self._control, self.guardian = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self._pump_lock, self._ownership_lock = threading.RLock(), threading.Lock()
        self.args, self.pid, self._label, self._token = ["harness"], 1, "label", "token"
        self.returncode = self._root = self._service = self._failure_detail = None
        self.tree_stopped = self._finished = self._owns_slot = False
        self._buffer = b""


@posix
@pytest.mark.parametrize("request_stop", [Darwin.terminate, Darwin.kill])
def test_macos_stop_request_meets_the_exit_in_another_thread(request_stop):
    class Racing(Darwin):
        @property
        def _finished(self):
            self.__dict__["_control"] = None  # The other thread removes it at this moment.
            return False

        @_finished.setter
        def _finished(self, value):
            pass

    process = Racing()
    control = process._control
    request_stop(process)
    assert select.select([process.guardian], [], [], 1)[0]
    control.close()
    process.guardian.close()


def plan():
    """A launch whose container id was never used."""
    launch = identity(sys.platform)
    container = darwin_container() if sys.platform == "darwin" else "linux-guardian:" + os.urandom(16).hex()
    return replace(launch, container_id=container, producer_id=os.urandom(16).hex())


def _evidence(launch, boot):
    return ProcessBirthEvidence(launch.platform, 4321, f"boot-start:{boot}:123", launch.containment,
                                launch.container_id)


@pytest.mark.skipif(sys.platform not in ("linux", "darwin"), reason="Windows removes the container itself.")
@pytest.mark.parametrize("boot, result", [("before", "STOPPED"), ("now", "UNKNOWN")])
def test_a_restart_of_the_computer_proves_the_stop(tmp_path, monkeypatch, boot, result):
    monkeypatch.setattr(birth, "_boot_identity", lambda: "now", raising=False)
    launch = plan()

    async def run():
        journal = SQLiteJournal(tmp_path / "journal.db")
        try:
            key = await admitted(journal, launch)
            await journal.prepare_process_launch(launch)
            await journal.transition_process_launch(launch, expected_revision=1, action="claim")
            await journal.record_process_birth(key, launch.key.session_id, _evidence(launch, boot))
            return await recover_process_launch(journal, launch.key, connection_generation=3,
                                                validate_authority=lambda: None)
        finally:
            await journal.aclose()
    recovered = asyncio.run(run())
    assert recover_owned_container(_evidence(launch, boot)) == result
    assert recovered.state == ("STOPPED" if result == "STOPPED" else "CONTAINER_UNCERTAIN")


def test_windows_container_stays_open_during_its_census():
    closed = []

    class Kernel:
        def CloseHandle(self, handle):
            closed.append(handle)

        def QueryInformationJobObject(self, job, *_):
            exits = threading.Thread(target=process._close_job)  # Another thread sees the exit.
            exits.start()
            exits.join(.2)
            assert not closed
            return True

    process = object.__new__(OwnedWindowsPopen)
    process._job_lock, process._job, process._kernel = threading.Lock(), 7, Kernel()
    process._child_created = False
    process.returncode = 0
    assert process.owned_tree_pids() == ([], False)


@darwin
def test_macos_harness_has_the_priority_of_a_normal_program(tmp_path):
    """The lowest priority is 4. On a busy Mac a stop then takes longer than Core waits for it."""
    process = spawn_owned_process(["/bin/sh", "-c", "exec /bin/ps -o pri= -p $$"], cwd=str(tmp_path),
                                  env=dict(os.environ), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE)
    try:
        assert int(process.stdout.read()) >= 20
    finally:
        process.kill()
        process.wait(timeout=30)
        for stream in (process.stdin, process.stdout, process.stderr):
            stream.close()
