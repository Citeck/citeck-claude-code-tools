"""Tests for Spring Boot Actuator MCP tools in servers/citeck_mcp.py."""

import os
import shutil
import sys
import tempfile
from unittest.mock import patch

import pytest
from fastmcp import Client

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from lib import actuator_api, config
from servers.citeck_mcp import mcp


@pytest.fixture
async def client():
    async with Client(mcp) as c:
        yield c


@pytest.fixture
def config_dir():
    d = tempfile.mkdtemp()
    config.save_credentials(
        profile="dev",
        url="https://dev.example.com",
        username="admin",
        password="secret",
        config_dir=d,
    )
    yield d
    shutil.rmtree(d, ignore_errors=True)


EXPECTED_ACTUATOR_TOOLS = {
    "actuator_list_apps",
    "actuator_health",
    "actuator_metrics",
    "actuator_env",
    "actuator_logfile",
    "actuator_loggers",
    "actuator_set_logger",
    "actuator_threaddump",
    "actuator_inspect",
}


async def test_all_actuator_tools_registered(client: Client):
    tools = await client.list_tools()
    names = {t.name for t in tools}
    assert EXPECTED_ACTUATOR_TOOLS <= names


async def test_actuator_list_apps_success(client: Client, config_dir: str):
    payload = {"profile": "dev", "server": "https://dev.example.com", "count": 1, "applications": [{"name": "emodel"}]}
    with patch("servers.citeck_mcp._get_config_dir", return_value=config_dir), \
         patch("servers.citeck_mcp.lib_actuator_list_apps", return_value=payload) as mock_fn:
        res = await client.call_tool("actuator_list_apps", {"profile": "dev"})
    assert res.data["ok"] is True
    assert res.data["count"] == 1
    mock_fn.assert_called_once_with(config_dir=config_dir, profile="dev")


async def test_actuator_health_error_wrapped(client: Client, config_dir: str):
    with patch("servers.citeck_mcp._get_config_dir", return_value=config_dir), \
         patch("servers.citeck_mcp.lib_actuator_health", side_effect=actuator_api.ActuatorAuthError("HTTP 403")):
        res = await client.call_tool("actuator_health", {"service": "emodel", "profile": "dev"})
    assert res.data == {"ok": False, "error": "HTTP 403"}


async def test_actuator_metrics_forwards_args(client: Client, config_dir: str):
    payload = {"profile": "dev", "server": "https://dev.example.com", "mode": "snapshot", "snapshot": {}}
    with patch("servers.citeck_mcp._get_config_dir", return_value=config_dir), \
         patch("servers.citeck_mcp.lib_actuator_metrics", return_value=payload) as mock_fn:
        res = await client.call_tool("actuator_metrics", {"service": "emodel", "metric_name": "jvm.memory.used", "tag": "area:heap"})
    assert res.data["ok"] is True
    mock_fn.assert_called_once_with(
        config_dir=config_dir,
        service="emodel",
        metric_name="jvm.memory.used",
        tag="area:heap",
        search=None,
        instance_id=None,
        profile=None,
    )


async def test_actuator_env_forwards_args(client: Client, config_dir: str):
    payload = {"profile": "dev", "server": "https://dev.example.com", "source": "env", "found": True}
    with patch("servers.citeck_mcp._get_config_dir", return_value=config_dir), \
         patch("servers.citeck_mcp.lib_actuator_env", return_value=payload) as mock_fn:
        res = await client.call_tool("actuator_env", {"service": "citeck-uni", "property_name": "spring.profiles.active"})
    assert res.data["ok"] is True
    mock_fn.assert_called_once_with(
        config_dir=config_dir,
        service="citeck-uni",
        property_name="spring.profiles.active",
        search=None,
        source="env",
        max_results=150,
        instance_id=None,
        profile=None,
    )


async def test_actuator_logfile_forwards_args(client: Client, config_dir: str):
    payload = {"profile": "dev", "server": "https://dev.example.com", "content": "ERROR boom", "returned_lines": 1}
    with patch("servers.citeck_mcp._get_config_dir", return_value=config_dir), \
         patch("servers.citeck_mcp.lib_actuator_logfile", return_value=payload) as mock_fn:
        res = await client.call_tool("actuator_logfile", {"service": "emodel", "tail_kb": 128, "grep": "ERROR"})
    assert res.data["ok"] is True
    assert res.data["content"] == "ERROR boom"
    mock_fn.assert_called_once_with(
        config_dir=config_dir,
        service="emodel",
        tail_kb=128,
        grep="ERROR",
        max_lines=200,
        instance_id=None,
        profile=None,
    )


async def test_actuator_loggers_and_set_logger(client: Client, config_dir: str):
    with patch("servers.citeck_mcp._get_config_dir", return_value=config_dir), \
         patch("servers.citeck_mcp.lib_actuator_loggers", return_value={"loggers": {"ROOT": {"effectiveLevel": "INFO"}}}) as mock_get, \
         patch("servers.citeck_mcp.lib_actuator_set_logger", return_value={"updated_instances": 1, "requested_level": "DEBUG"}) as mock_set:
        r1 = await client.call_tool("actuator_loggers", {"service": "emodel", "only_configured": True})
        r2 = await client.call_tool(
            "actuator_set_logger",
            {"service": "emodel", "logger_name": "ru.citeck.ecos", "level": "DEBUG", "all_instances": True},
        )
    assert r1.data["ok"] is True
    assert r2.data["ok"] is True
    assert r2.data["requested_level"] == "DEBUG"
    mock_get.assert_called_once()
    mock_set.assert_called_once_with(
        config_dir=config_dir,
        service="emodel",
        logger_name="ru.citeck.ecos",
        level="DEBUG",
        instance_id=None,
        all_instances=True,
        profile=None,
    )


async def test_actuator_threaddump_and_inspect(client: Client, config_dir: str):
    with patch("servers.citeck_mcp._get_config_dir", return_value=config_dir), \
         patch("servers.citeck_mcp.lib_actuator_threaddump", return_value={"total_threads": 50, "blocked_count": 0}), \
         patch("servers.citeck_mcp.lib_actuator_inspect", return_value={"endpoint": "caches", "total": 2}):
        r_td = await client.call_tool("actuator_threaddump", {"service": "emodel", "state": "BLOCKED"})
        r_in = await client.call_tool("actuator_inspect", {"service": "emodel", "endpoint": "caches"})
    assert r_td.data["ok"] is True
    assert r_td.data["total_threads"] == 50
    assert r_in.data["ok"] is True
    assert r_in.data["endpoint"] == "caches"


async def test_actuator_inspect_validation_error_returns_ok_false(client: Client, config_dir: str):
    with patch("servers.citeck_mcp._get_config_dir", return_value=config_dir):
        res = await client.call_tool("actuator_inspect", {"service": "emodel", "endpoint": "shutdown"})
    assert res.data["ok"] is False
    assert "Unsupported endpoint" in res.data["error"]
