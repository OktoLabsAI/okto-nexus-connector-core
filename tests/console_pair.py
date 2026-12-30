"""Two ends of a connection in one process, which a test can cut or silence."""

import asyncio
import json
import sys

from nexus_connector_core.console.link import LinkLost

HARNESS = r'''#!{python}
import json, os, pathlib, sys, threading, time
args = sys.argv[1:]
root = pathlib.Path(os.environ["CLAUDE_CONFIG_DIR"], "projects", "demo")
if args == ["--version"]:
    print("2.1.358 (Claude Code)"); sys.exit(0)
def said(text): return json.dumps(dict(type="user", cwd=os.getcwd(), message=dict(role="user", content=text))) + "\n"
if args[0] == "--print":
    prompt = sys.stdin.read()
    with open(root.parent.parent / "runs", "a") as runs: runs.write(prompt + "\n")
    if "slow" in prompt: time.sleep(1.2)
    if "endless" in prompt: time.sleep(60)
    print(json.dumps(dict(type="result", is_error="break" in prompt, result="Answer to " + prompt))); sys.exit(0)
session = args[args.index("--session-id") + 1] if "--session-id" in args else args[args.index("--resume") + 1]
pathlib.Path(os.environ["OKTO_CONSOLE_SESSION"]).write_text(json.dumps(dict(session_id=session, cwd=os.getcwd())))
print("READY " + json.dumps(dict(args=args, url=os.environ.get("OKTO_CONSOLE_URL"), key=os.environ.get("OKTO_CONSOLE_KEY"))), flush=True)
def receive():
    import subprocess
    while "OKTO_CONSOLE_RECEIVER" in os.environ:
        done = subprocess.run([os.environ["OKTO_CONSOLE_PYTHON"], "-I", "-S", os.environ["OKTO_CONSOLE_RECEIVER"]], capture_output=True, text=True)
        if done.returncode != 2: break
        print("WOKEN " + done.stderr.strip(), flush=True)
threading.Thread(target=receive, daemon=True).start()
for line in sys.stdin:
    line = line.strip()
    if line == "exit": os._exit(3)
    if line == "size": print("SIZE %dx%d" % os.get_terminal_size(0), flush=True)
    elif line.startswith("count"):
        for number in range(int(line.split()[1])): print("n%05d" % number, flush=True); time.sleep(0.001)
    else:
        root.mkdir(parents=True, exist_ok=True)
        with (root / (session + ".jsonl")).open("a") as stream: stream.write(said(line))
        print("SAID " + line, flush=True)
'''


def install_harness(monkeypatch, home):
    program = home / "bin" / "claude"
    program.parent.mkdir(parents=True)
    program.write_text(HARNESS.replace("{python}", sys.executable))
    program.chmod(0o755)
    (home / "claude").mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / "claude"))
    monkeypatch.setenv("PATH", f"{program.parent}:/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(home))


class _End:
    def __init__(self, cable):
        self.cable, self.inbox, self.other = cable, asyncio.Queue(), None

    async def send(self, text):
        if self.cable.cut:
            raise LinkLost
        self.cable.passed.append(json.loads(text))
        if not self.cable.silent:
            self.other.inbox.put_nowait(text)

    async def receive(self, silence=None):
        async with asyncio.timeout(silence):
            text = await self.inbox.get()
        if text is None:
            self.inbox.put_nowait(None)
            raise LinkLost
        return text

    def abort(self):
        self.cable.end()


class Cable:
    def __init__(self):
        self.cut = self.silent = False
        self.passed = []
        self.left, self.right = _End(self), _End(self)
        self.left.other, self.right.other = self.right, self.left

    def end(self):
        if not self.cut:
            self.cut = True
            for side in (self.left, self.right):
                side.inbox.put_nowait(None)


class Pair:
    """Connects two objects that have ``peer`` and ``run``."""

    def __init__(self, nexus, machine):
        self.nexus, self.machine, self.cable, self.running = nexus, machine, None, []

    async def join(self):
        self.cable = Cable()
        self.running = [asyncio.create_task(self.nexus.run(self.cable.left, self.machine.peer.boot)),
                        asyncio.create_task(self.machine.run(self.cable.right, self.nexus.peer.boot))]
        async with asyncio.timeout(5):
            await self.nexus.peer.connected.wait()
            await self.machine.peer.connected.wait()

    async def cut(self):
        self.cable.end()
        async with asyncio.timeout(5):
            await asyncio.gather(*self.running)
