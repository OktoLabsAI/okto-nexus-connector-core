"""What Nexus knows about each harness: its arguments, its models and its answers.

Nothing here runs a program. The text that tells a harness about Nexus and about
the other agents belongs to the Server, and arrives in ``Launch.system``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .errors import CONFLICT, VALIDATION_ERROR, ConsoleError

MIN_COLUMNS, MAX_COLUMNS = 20, 500
MIN_ROWS, MAX_ROWS = 5, 300

HARNESS_LABELS = {"claude_code": "Claude Code", "codex": "Codex", "antigravity": "Antigravity", "pi": "Pi"}
#: They give an identity to each session themselves. A small program of Nexus runs
#: beside them, because they cannot do all of the work with arguments alone.
WITH_COMPANION = frozenset({"codex", "antigravity"})
#: They can leave out every tool of their own. A test reads what they offer to the model.
ONLY_NEXUS = frozenset({"claude_code", "codex", "pi"})
#: Versions that were used with this Nexus version. Another version also works
#: when it connects once on this machine. Until then the page shows a note.
TESTED_VERSIONS = {"claude_code": frozenset({"2.1.358"}), "codex": frozenset({"0.180.0"}),
                   "antigravity": frozenset({"1.6.5"}), "pi": frozenset({"1.12.0"})}
_MODES = ("manual", "acceptEdits", "plan", "auto")
PERMISSION_MODES = {"claude_code": _MODES, "codex": _MODES, "antigravity": _MODES, "pi": ()}

#: The harness connects to this Server under its own name, because the person may
#: have another ``okto-nexus`` entry that belongs to another agent.
MCP_SERVER = "okto-nexus-agent"
# Values of one process stay in its environment, never in its arguments.
_CLAUDE_MCP = json.dumps({"mcpServers": {MCP_SERVER: {
    "type": "http", "url": "${OKTO_CONSOLE_URL}", "headers": {"x-api-key": "${OKTO_CONSOLE_KEY}"}}}})
_CLAUDE_REPORT = {"type": "command", "command": 'cat > "$OKTO_CONSOLE_SESSION"'}
# When it works, when it waits for its person and when it ends. A permission
# that the person gives has no event, so the end of the tool also says "working".
_TELL = 'echo {} > "$OKTO_CONSOLE_SESSION.state"'
_CLAUDE_STATES = (("UserPromptSubmit", None, 'cat > "$OKTO_CONSOLE_SESSION.prompt"; ' + _TELL.format("working")),
                  ("PostToolUse", None, _TELL.format("working")),
                  ("PermissionRequest", None, _TELL.format("asks")),
                  ("PreToolUse", "AskUserQuestion|ExitPlanMode", _TELL.format("asks")),
                  *((event, None, _TELL.format("idle")) for event in ("Stop", "StopFailure", "Interrupt")))
# It waits in the background and wakes Claude Code when a message arrives. One
# message ends it, so each of these moments starts it again.
_CLAUDE_RECEIVE = {"type": "command", "command": 'exec "$OKTO_CONSOLE_PYTHON" -I -S "$OKTO_CONSOLE_RECEIVER"',
                   "asyncRewake": True, "timeout": 7 * 24 * 3600}
_CLAUDE_RECEIVE_EVENTS = ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop")

#: The identity of a conversation, in every harness.
CONVERSATION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{7,127}")
_THINKING = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,127}")


@dataclass(frozen=True)
class Launch:
    """One start of a harness for one agent."""

    agent_id: str
    harness: str
    folder: str
    #: The conversation. Without one, the harness keeps nothing.
    session: str | None = None
    #: The harness already has this conversation.
    resume: bool = False
    #: Start the conversation with the history of another one.
    copied_from: str | None = None
    #: One request without a terminal.
    turn: bool = False
    #: Connect the harness to Nexus as this agent.
    tools: bool = False
    model: str | None = None
    thinking: str | None = None
    permission_mode: str | None = None
    system: str = ""
    #: The harness reads these paths without a question. One that ends in a slash is a folder.
    readable: tuple[str, ...] = ()
    #: The project whose files came from Nexus on another computer.
    received: str | None = None
    #: The harness has the Nexus tools and nothing else: no terminal, no files, and none of
    #: the settings, instructions and connections of the person.
    only_nexus: bool = False

    def __post_init__(self) -> None:
        """A launch can arrive from another computer, and its values become arguments."""
        validate_harness(self.harness)
        validate_model(self.model)
        validate_thinking(self.thinking)
        validate_permission_mode(self.harness, self.permission_mode)
        if not self.folder.startswith("/") or not all(path.startswith("/") for path in self.readable):
            raise _invalid("A console needs full paths.")
        if not all(item is None or CONVERSATION.fullmatch(item) for item in (self.session, self.copied_from)):
            raise _invalid("The conversation is not valid.")
        if self.only_nexus and (self.harness not in ONLY_NEXUS or not self.tools or not self.turn):
            raise _invalid("This harness cannot work with the Nexus tools alone.", supported=sorted(ONLY_NEXUS))


def _invalid(message: str, **details) -> ConsoleError:
    return ConsoleError(VALIDATION_ERROR, message, details)


def validate_harness(value) -> str:
    if value not in HARNESS_LABELS:
        raise _invalid("Choose one of the supported harnesses.", supported=sorted(HARNESS_LABELS))
    return value


def validate_model(value) -> str | None:
    value = (value or "").strip()
    if not value:
        return None
    if not _MODEL.fullmatch(value):
        raise _invalid("The model name has characters that are not allowed.")
    return value


def validate_thinking(value) -> str | None:
    """The harness decides which levels exist, so a new one needs no new Nexus."""
    value = value or None
    if value is not None and not _THINKING.fullmatch(value):
        raise _invalid("That thinking level is not valid.")
    return value


def validate_permission_mode(harness: str, value) -> str | None:
    value = value or None
    if value is not None and value not in PERMISSION_MODES[harness]:
        raise _invalid("This harness does not support that permission mode.",
                       supported=list(PERMISSION_MODES[harness]))
    return value


def validate_size(columns, rows) -> tuple[int, int]:
    if type(columns) is not int or type(rows) is not int:
        raise _invalid("The terminal size must use whole numbers.")
    return (min(max(columns, MIN_COLUMNS), MAX_COLUMNS), min(max(rows, MIN_ROWS), MAX_ROWS))


def _claude_hooks(*, receive: bool) -> dict:
    hooks = {"SessionStart": [{"hooks": [_CLAUDE_REPORT]}]}
    for event, matcher, command in _CLAUDE_STATES:
        hooks.setdefault(event, []).append(({"matcher": matcher} if matcher else {})
                                           | {"hooks": [{"type": "command", "command": command}]})
    for event in _CLAUDE_RECEIVE_EVENTS if receive else ():
        hooks.setdefault(event, []).append({"hooks": [_CLAUDE_RECEIVE]})
    return {"hooks": hooks}


def _codex_settings(launch: Launch) -> dict[str, str]:
    """What the person chose, in the words of Codex."""
    mode = launch.permission_mode
    settings = {}
    if mode:
        settings["sandbox_mode"] = "read-only" if mode in ("manual", "plan") else "workspace-write"
        settings["approval_policy"] = "never" if mode == "plan" else "on-request"
        settings["approvals_reviewer"] = "auto_review" if mode == "auto" else "user"
    if launch.model:
        settings["model"] = launch.model
    if launch.thinking:
        settings["model_reasoning_effort"] = launch.thinking
    return settings


def _antigravity_options(launch: Launch) -> list[str]:
    modes = {"acceptEdits": "accept-edits", "plan": "plan", "auto": "auto"}
    return [*(["--model", launch.model] if launch.model else []),
            *(["--effort", launch.thinking] if launch.thinking else []),
            *(["--mode", modes[launch.permission_mode]] if launch.permission_mode in modes else [])]


def _companion_request(launch: Launch) -> dict:
    """What the companion program does with the harness. It never has a key."""
    if launch.harness == "codex":
        options, settings = [], _codex_settings(launch)
    else:
        options = _antigravity_options(launch)
        # Antigravity has no argument for the mode that asks before each change.
        settings = {"agentMode": "", "toolPermission": "request-review"} if launch.permission_mode == "manual" else {}
    return {"turn": launch.turn, "keep": launch.session is not None, "session": launch.session if launch.resume else None,
            "copy": launch.copied_from, "tools": launch.tools, "instructions": launch.system, "options": options,
            "settings": settings, "readable": list(launch.readable), "only": launch.only_nexus}


def harness_arguments(launch: Launch, *, extension: str | None = None) -> tuple[str, ...]:
    """Arguments after the executable. They never pass through a shell.

    ``extension`` is the file that connects Pi to Nexus. A harness with a
    companion gets one argument, which only the companion reads.
    """
    session, turn, tools = launch.session, launch.turn, launch.tools
    if launch.harness in WITH_COMPANION:
        return (json.dumps(_companion_request(launch)),)
    if launch.harness == "claude_code":
        arguments = ["--print", "--output-format", "json"] if turn else []
        if session is None:
            arguments += ["--no-session-persistence"]
        elif launch.copied_from:
            arguments += ["--resume", launch.copied_from, "--fork-session", "--session-id", session]
        else:
            arguments += ["--resume" if launch.resume else "--session-id", session]
        if session is not None:
            # Without this, a resumed or copied conversation keeps the instructions of its first message.
            arguments += ["--system-prompt-snapshot", "off"]
        settings = ({} if turn else _claude_hooks(receive=tools)) | ({"alwaysThinkingEnabled": False} if launch.thinking == "off" else {})
        if launch.readable:  # A path of the whole machine starts with two slashes here.
            settings["permissions"] = {"allow": [f"Read(/{path}{'**' if path.endswith('/') else ''})" for path in launch.readable]}
        if settings:
            arguments += ["--settings", json.dumps(settings)]
        if launch.thinking and launch.thinking != "off":
            arguments += ["--effort", launch.thinking]
        if tools:
            arguments += ["--mcp-config", _CLAUDE_MCP, "--allowedTools", f"mcp__{MCP_SERVER}__*"]
        if launch.only_nexus:
            arguments += ["--tools", "", "--strict-mcp-config", "--setting-sources", "", "--disable-slash-commands"]
    elif launch.harness == "pi":
        arguments = ["--print"] if turn else []
        # Pi opens the session with this identity, or creates it.
        arguments += ["--fork", launch.copied_from] if launch.copied_from else []
        arguments += ["--no-session"] if session is None else ["--session-id", session]
        if extension and (tools or not turn):
            arguments += ["--extension", extension]
        if launch.thinking:
            arguments += ["--thinking", launch.thinking]
        if launch.only_nexus:  # The extension of Nexus still works, because it is named above.
            arguments += ["--tools", f"mcp__{MCP_SERVER.replace('-', '_')}__*", "--extension", "builtin:mcp",
                          "--no-extensions", "--no-skills", "--no-prompt-templates", "--no-context-files"]
    else:
        raise _invalid("Choose one of the supported harnesses.", supported=sorted(HARNESS_LABELS))
    if launch.model:
        arguments += ["--model", launch.model]
    if launch.permission_mode:
        arguments += ["--permission-mode", launch.permission_mode]
    if launch.system:
        arguments += ["--system-prompt" if launch.only_nexus else "--append-system-prompt", launch.system]
    return tuple(arguments)


#: Questions about the installation. They start no conversation and no model.
_MODEL_QUESTIONS = {
    "claude_code": (("--print", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                     "--no-session-persistence", "--strict-mcp-config", "--settings", '{"disableAllHooks": true}'),
                    ({"type": "control_request", "request_id": "models", "request": {"subtype": "initialize"}},)),
    "pi": (("--mode", "rpc", "--no-session", "--no-extensions"),
           ({"id": "models", "type": "get_available_models"}, {"id": "state", "type": "get_state"})),
    "codex": (("app-server",),
              ({"id": "start", "method": "initialize",
                "params": {"clientInfo": {"name": "okto_nexus", "title": "Okto Nexus", "version": "1"}}},
               {"method": "initialized"}, {"id": "models", "method": "model/list", "params": {}})),
    "antigravity": (("models",), ()),
}
_PI_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")


def model_questions(harness: str) -> tuple[tuple[str, ...], tuple[dict, ...]]:
    """Arguments and requests that make a harness list its models. Without a request it only prints them."""
    return _MODEL_QUESTIONS[harness]


def _pi_levels(model: dict) -> list[str]:
    if not model.get("reasoning"):
        return []
    named = model.get("thinkingLevelMap") or {}
    # Pi offers the two highest levels only when the model names them.
    return [level for level in _PI_LEVELS
            if (named.get(level) if level in ("xhigh", "max") else named.get(level, level)) is not None]


#: Antigravity lists each level of a model as a model of its own: "gemini-4-neon-high<TAB>Gemini Neon (High)".
_WITH_LEVEL = re.compile(r"(.+)-(none|low|medium|high|xhigh|max)")
_LEVEL_NAME = re.compile(r"\s*\([A-Za-z]+\)$")


def antigravity_model(identity: str) -> tuple[str, str | None]:
    """``(model, thinking level)`` from the name that Antigravity uses."""
    found = _WITH_LEVEL.fullmatch(identity)
    return (found[1], found[2]) if found else (identity, None)


def _antigravity_models(text: str) -> tuple[list, list[str]]:
    models: dict[str, tuple[dict, list[str]]] = {}
    for line in text.splitlines():
        identity, tab, label = line.partition("\t")
        if not tab:
            continue
        model, level = antigravity_model(identity.strip()) if _LEVEL_NAME.search(label) else (identity.strip(), None)
        name = _LEVEL_NAME.sub("", label).strip() if level else label.strip()
        levels = models.setdefault(model, ({"id": model, "name": name or model, "description": None, "group": None}, []))[1]
        if level:
            levels.append(level)
    if not models:
        raise KeyError("models")
    order = ("none", "low", "medium", "high", "xhigh", "max")
    rows = [(model, sorted(levels, key=order.index)) for model, levels in models.values()]
    with_levels = [set(levels) for _, levels in rows if levels]
    # It does not say which model is the default, so only what all of them accept is certain.
    return rows, [level for level in order if with_levels and all(level in levels for levels in with_levels)]


def harness_models(harness: str, answers: dict[str, dict]) -> dict:
    """The models that a person can choose, and the levels of the default one."""
    if harness == "claude_code":
        rows = [({"id": row["value"], "name": row.get("displayName") or row["value"],
                  "description": row.get("description"), "group": "Other versions" if row.get("overflow") else None},
                 (["off"] if row.get("supportsThinkingOff") else []) + list(row.get("supportedEffortLevels") or []))
                for row in answers["models"]["response"]["response"]["models"]]
        default = next((levels for model, levels in rows if model["id"] == "default"), [])
        rows = [row for row in rows if row[0]["id"] != "default"]
    elif harness == "codex":
        offered = [row for row in answers["models"]["result"]["data"] if not row.get("hidden")]
        rows = [({"id": row["model"], "name": row.get("displayName") or row["model"],
                  "description": row.get("description") or None, "group": None},
                 [level["reasoningEffort"] for level in row.get("supportedReasoningEfforts") or []]) for row in offered]
        default = next((levels for row, (_, levels) in zip(offered, rows, strict=True) if row.get("isDefault")), [])
    elif harness == "antigravity":
        rows, default = _antigravity_models(answers["output"]["text"])
    else:
        rows = [({"id": f"{row['provider']}/{row['id']}", "name": row.get("name") or row["id"],
                  "description": None, "group": row["provider"]}, _pi_levels(row))
                for row in answers["models"]["data"]["models"]]
        default = _pi_levels(answers["state"]["data"].get("model") or {})
    return {"default_thinking": default,
            "models": [model | {"thinking": levels} for model, levels in rows if _MODEL.fullmatch(model["id"])]}


def _printed(text: str) -> dict | None:
    try:
        result = json.loads(text)
    except ValueError:
        return None
    return result if isinstance(result, dict) else None


def turn_session(harness: str, output: str) -> str | None:
    """The identity that the harness gave to the conversation of this answer."""
    identity = (_printed(output) or {}).get("session_id") if harness in WITH_COMPANION else None
    return identity if isinstance(identity, str) and identity else None


def turn_answer(harness: str, output: str, exit_code: int | None) -> str:
    """The final answer that the harness printed. Raises when the turn failed."""
    text, failed = output.strip(), exit_code != 0
    if harness != "pi":  # The companions print the same object as Claude Code.
        result = _printed(text)
        if result is not None:
            text, failed = str(result.get("result") or "").strip(), failed or bool(result.get("is_error"))
        else:
            failed = True
    if failed or not text:
        raise ConsoleError(CONFLICT, "The harness did not complete the answer.",
                             {"reason": text[:500]} if text else {})
    return text
