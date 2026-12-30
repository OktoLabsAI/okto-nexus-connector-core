import pytest
from pathlib import Path
from runpy import run_path

verify_import_boundaries = run_path(
    str(Path(__file__).resolve().parents[1] / "tools" / "verify_wheel.py")
)["verify_import_boundaries"]


def test_wheel_import_audit_accepts_stdlib_core_and_declared_dependencies():
    verify_import_boundaries(
        "import asyncio\nfrom nexus_connector_core.models import CoreError\n"
        "import rfc8785\nfrom jsonschema import Draft202012Validator\n"
        "import anyio\nfrom mcp.shared.session import SessionMessage\n"
        "from websockets.exceptions import WebSocketException\n"
        "from .native import registry\n", "sample.py")


@pytest.mark.parametrize("source", [
    "import okto_nexus.domain.harness",
    "from okto_nexus_connector import client",
    "from pydantic import BaseModel",
    "import fastapi",
    "import sentence_transformers",
])
def test_wheel_import_audit_rejects_application_and_undeclared_externals(source):
    with pytest.raises(RuntimeError):
        verify_import_boundaries(source, "sample.py")


@pytest.mark.parametrize("source", [
    'import importlib\nimportlib.import_module("okto_nexus.domain.harness")',
    'from importlib import import_module\nimport_module("okto_nexus.application")',
    '__import__("okto_nexus.domain.harness")',
    'from importlib import import_module\nimport_module(module_name)',
    'import sys\nsys.path.insert(0, "../okto_labs_okto_nexus/src")',
    'import importlib.util\nimportlib.util.spec_from_file_location("foreign", "sibling.py")',
])
def test_wheel_import_audit_rejects_dynamic_sibling_loading(source):
    with pytest.raises(RuntimeError):
        verify_import_boundaries(source, "sample.py")


def test_wheel_import_audit_allows_package_relative_registry_load():
    verify_import_boundaries(
        'from importlib import import_module\n'
        'import_module(spec.module, package="nexus_connector_core.native")',
        "nexus_connector_core/native/registry.py")


def test_guardian_uses_package_abi_and_passes_unchanged_import_audit():
    from runpy import run_path
    from nexus_connector_core.native.process import macos_abi

    path = (Path(__file__).resolve().parents[1] / 'src/nexus_connector_core/'
            'native/process/macos_process_guardian.py')
    verify_import_boundaries(path.read_bytes(), str(path))
    namespace = run_path(str(path))
    assert namespace['load_abi']() is macos_abi


def test_every_file_of_the_package_passes_the_import_audit():
    source = Path(__file__).resolve().parents[1] / "src"
    files = sorted(source.rglob("*.py"))
    assert len(files) > 50
    for path in files:
        verify_import_boundaries(path.read_bytes(), path.relative_to(source).as_posix())


OWN_FOLDER = "import os, sys\nsys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))\nfrom common import Inbox\n"


def test_only_a_companion_reaches_the_file_beside_it():
    companion = "nexus_connector_core/console/companions/sample.py"
    verify_import_boundaries(OWN_FOLDER, companion)
    with pytest.raises(RuntimeError, match="undeclared"):
        verify_import_boundaries("from common import Inbox", "nexus_connector_core/console/sample.py")
    with pytest.raises(RuntimeError, match="undeclared"):
        verify_import_boundaries("import other", companion)
    for source in ("import sys\nsys.path.insert(0, '/tmp')", "import os, sys\nsys.path.insert(0, os.getcwd())",
                   "import os, sys\nsys.path.append(os.path.dirname(os.path.abspath(__file__)))"):
        with pytest.raises(RuntimeError, match="import-path"):
            verify_import_boundaries(source, companion)
    with pytest.raises(RuntimeError, match="import-path"):
        verify_import_boundaries("import os, sys\n" + OWN_FOLDER.splitlines()[1], "nexus_connector_core/console/sample.py")
