"""A harness that has the Nexus tools and nothing else."""

import pytest
from nexus_connector_core.console.errors import ConsoleError
from nexus_connector_core.console.harness import HARNESS_LABELS, ONLY_NEXUS, Launch, harness_arguments
from nexus_connector_core.console.machine import launch_values, read_launch


def launch(harness="claude_code", **changes):
    return Launch(**dict(agent_id="administrator", harness=harness, folder="/work", turn=True, tools=True,
                         only_nexus=True, system="Administrate.") | changes)


def value(arguments, name):
    return arguments[arguments.index(name) + 1]


def test_claude_code_leaves_out_its_tools_and_the_settings_of_the_person():
    arguments = harness_arguments(launch())
    assert value(arguments, "--tools") == value(arguments, "--setting-sources") == ""
    assert {"--strict-mcp-config", "--disable-slash-commands"} <= set(arguments)
    assert value(arguments, "--system-prompt") == "Administrate." and "--append-system-prompt" not in arguments


def test_pi_keeps_only_the_tools_of_nexus():
    arguments = harness_arguments(launch("pi"), extension="/pi_console.ts")
    assert value(arguments, "--tools") == "mcp__okto_nexus_agent__*"
    assert [arguments[n + 1] for n, item in enumerate(arguments) if item == "--extension"] == ["/pi_console.ts", "builtin:mcp"]
    assert {"--no-extensions", "--no-skills", "--no-prompt-templates", "--no-context-files"} <= set(arguments)


@pytest.mark.parametrize("changes", [dict(harness=name) for name in HARNESS_LABELS if name not in ONLY_NEXUS]
                         + [dict(tools=False), dict(turn=False)])
def test_it_refuses_a_start_that_it_cannot_keep_apart(changes):
    with pytest.raises(ConsoleError):
        launch(**changes)


def test_other_agents_start_as_before():
    normal = launch(only_nexus=False)
    arguments = harness_arguments(normal)
    assert not {"--tools", "--strict-mcp-config", "--setting-sources", "--system-prompt"} & set(arguments)
    assert "only_nexus" not in launch_values(normal) and read_launch(launch_values(normal)) == normal


def test_it_never_goes_to_another_computer():
    with pytest.raises(ConsoleError):
        launch_values(launch())
    with pytest.raises(ConsoleError):
        read_launch(launch_values(launch(only_nexus=False)) | {"only_nexus": True})
