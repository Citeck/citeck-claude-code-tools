"""Validate both clients' package entry points, locked wheels and a relocated stdio server."""

import json
import re
import shutil
import sys
import tomllib
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.client.transports import StdioTransport


PLUGIN = Path(__file__).resolve().parents[1]
REPO = PLUGIN.parents[1]
sys.path.insert(0, str(PLUGIN))
from lib import config as credentials_config


def test_manifests_and_marketplaces():
    manifests = [json.loads((PLUGIN / folder / "plugin.json").read_text())
                 for folder in (".claude-plugin", ".codex-plugin")]
    assert {item["name"] for item in manifests} == {"citeck"}
    assert len({item["version"] for item in manifests}) == 1
    for manifest in manifests:
        for key in ("skills", "mcpServers"):
            value = manifest[key]
            assert value.startswith("./") and ".." not in Path(value).parts
            assert (PLUGIN / value).exists()
        skills = list((PLUGIN / manifest["skills"]).glob("*/SKILL.md"))
        assert len(skills) == 7
        servers = json.loads((PLUGIN / manifest["mcpServers"]).read_text())["mcpServers"]
        assert set(servers) == {"citeck"}
    for folder in (".claude-plugin", ".agents/plugins"):
        catalog = json.loads((REPO / folder / "marketplace.json").read_text())
        entry, = catalog["plugins"]
        source = entry["source"]
        path = source if isinstance(source, str) else source["path"]
        assert (REPO / path).resolve() == PLUGIN


def wheel_supports(filename, minor):
    """Whether a wheel installs on the standard (GIL) CPython 3.<minor> build."""
    pythons, abi = filename.removesuffix(".whl").split("-")[-3:-1]
    pythons = pythons.split(".")
    if abi == "none":
        return "py3" in pythons or f"cp3{minor}" in pythons
    if abi == "abi3":
        return any(tag.startswith("cp3") and int(tag[3:]) <= minor for tag in pythons)
    return abi == f"cp3{minor}"


def test_locked_wheels_cover_supported_pythons():
    # uv may start the server on any CPython in requires-python, and a native package
    # without a matching wheel breaks the start (issue #4: pywin32 had no cp315 wheel).
    requires = tomllib.loads((PLUGIN / "pyproject.toml").read_text())["project"]["requires-python"]
    bounds = re.fullmatch(r">=3\.(\d+)\s*,\s*<3\.(\d+)", requires)
    assert bounds, f"requires-python must be a bounded range: {requires}"
    low, high = map(int, bounds.groups())
    lock = tomllib.loads((PLUGIN / "uv.lock").read_text())
    missing = [f"{package['name']} {package['version']}: cp3{minor}"
               for package in lock["package"] if package.get("wheels")
               for minor in range(low, high)
               if not any(wheel_supports(wheel["url"].rsplit("/", 1)[-1], minor)
                          for wheel in package["wheels"])]
    assert missing == []


@pytest.mark.asyncio
@pytest.mark.parametrize("use_config_override", [False, True])
async def test_relocated_server_and_resources(tmp_path, use_config_override):
    installed = tmp_path / "installed plugin with spaces"
    shutil.copytree(PLUGIN, installed, ignore=shutil.ignore_patterns(
        ".venv", "__pycache__", ".pytest_cache"))
    config = json.loads((installed / ".mcp.codex.json").read_text())["mcpServers"]["citeck"]
    assert (installed / config["cwd"]).resolve() == installed
    server_path = installed / config["args"][-1]
    assert server_path.is_file()
    assert (installed / "skills/citeck-changes-to-task/../_shared/task-description-guide.md").is_file()
    default_dir = tmp_path / "default-credentials"
    selected_dir = tmp_path / "override-credentials" if use_config_override else default_dir
    if use_config_override:
        credentials_config.save_credentials(
            "decoy", "http://decoy.invalid", auth_method="basic", config_dir=str(default_dir))
    launcher = (f"import sys, runpy; sys.path.insert(0, {str(installed)!r}); "
                f"from lib import config; config.DEFAULT_CONFIG_DIR = {str(default_dir)!r}; "
                f"runpy.run_path({str(server_path)!r}, run_name='__main__')")
    transport = StdioTransport(
        command=sys.executable, args=["-c", launcher], cwd=str(tmp_path),
        env={"CITECK_CONFIG_DIR": str(selected_dir) if use_config_override else ""},
    )
    async with Client(transport) as client:
        names = {tool.name for tool in await client.list_tools()}
        assert {"ping", "search_docs", "preview_issue", "create_issue", "reauthenticate",
                "bpmn_validate", "bpmn_layout", "deploy_app",
                "actuator_list_apps", "actuator_health", "actuator_metrics",
                "actuator_env", "actuator_logfile", "actuator_loggers",
                "actuator_set_logger", "actuator_threaddump", "actuator_inspect"} <= names
        assert (await client.call_tool("ping", {})).data == {"ok": True}
        profiles = (await client.call_tool("list_profiles", {})).data
        assert profiles["ok"] is True
        assert profiles["profiles"] == []

        credentials_config.save_credentials(
            "fixture", "http://fixture.invalid", username="test", password="test",
            auth_method="basic", config_dir=str(selected_dir))
        refreshed = (await client.call_tool("list_profiles", {})).data
        assert refreshed["active"] == "fixture"
        assert refreshed["profiles"][0]["url"] == "http://fixture.invalid"
        assert "password" not in refreshed["profiles"][0]
        assert ((selected_dir / "credentials.json").stat().st_mode & 0o777) == 0o600
        assert (selected_dir.stat().st_mode & 0o777) == 0o700
