"""Two threads that see the same exit keep the proof of the stop."""
import os
import subprocess
import threading
import time

import pytest

from nexus_connector_core.native.process.linux_process import OwnedLinuxPopen

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Uses POSIX pipes.")


class Owned(OwnedLinuxPopen):
    """The real observation. A shell writes the proof of the guardian."""

    def __init__(self):
        self.tree_stopped, self._owns_slot, self._cancel_fd = False, False, None
        self._ownership_lock = RestAfterProof(self)
        self._proof_fd, proof = os.pipe()
        os.set_blocking(self._proof_fd, False)
        subprocess.Popen.__init__(self, ["/bin/sh", "-c", f"printf D >&{proof}"], pass_fds=(proof,))
        os.close(proof)


class RestAfterProof:
    """The thread that read the proof rests when it gives the lock back."""

    def __init__(self, process):
        self.lock, self.process, self.rested = threading.Lock(), process, False

    def __enter__(self):
        self.lock.acquire()

    def __exit__(self, *_):
        self.lock.release()
        if self.process.tree_stopped and not self.rested:
            self.rested = True
            time.sleep(.2)


def test_two_observers_of_one_exit_keep_the_proof():
    process = Owned()
    observers = [threading.Thread(target=process.wait, args=(5,)) for _ in range(2)]
    for observer in observers:
        observer.start()
    for observer in observers:
        observer.join()
    assert process.returncode == 0 and process.tree_stopped
