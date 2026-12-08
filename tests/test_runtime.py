from __future__ import annotations

import json

import pytest
from bridge_contracts import tools_up_to_phase
from bridge_runtime.execution import ExecRegistry
from bridge_runtime.server import RUNTIME_PHASE, build_server, machine_tools
from bridge_runtime.sysinfo import (
    current_os,
    parse_nvidia_smi,
    parse_system_profiler,
    parse_win32_videocontroller,
)
from jsonschema import Draft202012Validator
from mcp import Client

ENV_INFO_SPEC = tools_up_to_phase(0)["env_info"]
ACTION_TOOLS = ["action_create", "action_export", "action_install", "action_record", "action_get", "action_register", "action_run", "action_list", "action_search", "action_test", "memory_search", "memory_write"]
EXPECTED_TOOLS = sorted(["env_info", "apps_list", "exec_run", "exec_stop", "fs_read", "fs_write", "fs_list", "fs_move", "fs_delete", "proc_list", "proc_kill"])


@pytest.fixture
def server(tmp_path):
    return build_server(machine_tools(tmp_path, ExecRegistry()))


def test_server_refuses_tools_outside_catalog() -> None:
    with pytest.raises(ValueError, match="not_in_catalog"):
        build_server({"not_in_catalog": lambda a: {}})


def test_server_refuses_tools_from_later_phases() -> None:
    with pytest.raises(ValueError, match="agent_spawn"):
        build_server({"agent_spawn": lambda a: {}})


async def test_list_tools_exposes_catalog_schemas(server) -> None:
    catalog = tools_up_to_phase(RUNTIME_PHASE)
    async with Client(server) as client:
        tools = (await client.list_tools()).tools
    assert sorted(t.name for t in tools) == EXPECTED_TOOLS
    for t in tools:
        assert t.input_schema == catalog[t.name]["input_schema"]
        assert t.output_schema == catalog[t.name].get("output_schema")


async def test_env_info_returns_this_machine(server) -> None:
    async with Client(server) as client:
        result = await client.call_tool("env_info", {})
    assert not result.is_error, result.content
    data = result.structured_content
    Draft202012Validator(ENV_INFO_SPEC["output_schema"]).validate(data)
    assert data["os"] == current_os()
    assert data["memory_total_bytes"] > 0
    assert json.loads(result.content[0].text) == data


async def test_invalid_arguments_return_tool_error(server) -> None:
    async with Client(server) as client:
        result = await client.call_tool("env_info", {"unexpected": 1})
    assert result.is_error
    assert "unexpected" in result.content[0].text


async def test_implementation_errors_return_tool_error() -> None:
    def broken(_args):
        raise OSError("disco non leggibile")

    async with Client(build_server({"env_info": broken})) as client:
        result = await client.call_tool("env_info", {})
    assert result.is_error
    assert "disco non leggibile" in result.content[0].text


async def test_out_of_contract_output_is_reported() -> None:
    async with Client(build_server({"env_info": lambda a: {"os": "amiga"}})) as client:
        result = await client.call_tool("env_info", {})
    assert result.is_error
    assert "fuori contratto" in result.content[0].text


async def test_runtime_over_real_http(runtime_url: str) -> None:
    async with Client(runtime_url) as client:
        tools = (await client.list_tools()).tools
        result = await client.call_tool("env_info", {})
    assert sorted(t.name for t in tools) == sorted(EXPECTED_TOOLS + ACTION_TOOLS)
    assert not result.is_error
    assert result.structured_content["os"] == current_os()


# --------------------------------------------------------------------------- parser GPU


def test_parse_nvidia_smi() -> None:
    out = "NVIDIA GeForce RTX 4090, 24564, 566.36\nNVIDIA RTX A2000, [N/A], 566.36\n\n"
    assert parse_nvidia_smi(out) == [
        {"name": "NVIDIA GeForce RTX 4090", "memory_total_mb": 24564, "driver_version": "566.36", "source": "nvidia-smi"},
        {"name": "NVIDIA RTX A2000", "memory_total_mb": None, "driver_version": "566.36", "source": "nvidia-smi"},
    ]


def test_parse_win32_videocontroller_single_and_list() -> None:
    single = '{"Name":"Intel(R) UHD Graphics 770","AdapterRAM":1073741824,"DriverVersion":"31.0.101.4502"}'
    assert parse_win32_videocontroller(single) == [
        {"name": "Intel(R) UHD Graphics 770", "memory_total_mb": 1024, "driver_version": "31.0.101.4502", "source": "win32_videocontroller"},
    ]
    many = '[{"Name":"A","AdapterRAM":4293918720,"DriverVersion":null},{"Name":"B","AdapterRAM":4294967295,"DriverVersion":"1"}]'
    gpus = parse_win32_videocontroller(many)
    assert gpus[0]["memory_total_mb"] == 4095 and gpus[0]["driver_version"] is None
    assert gpus[1]["memory_total_mb"] is None
    assert parse_win32_videocontroller("") == []


def test_parse_system_profiler() -> None:
    out = '{"SPDisplaysDataType":[{"_name":"kHW_AppleM2ProItem","sppci_model":"Apple M2 Pro"}]}'
    assert parse_system_profiler(out) == [
        {"name": "Apple M2 Pro", "memory_total_mb": None, "driver_version": None, "source": "system_profiler"},
    ]


async def test_runtime_over_stdio(tmp_path) -> None:
    import sys

    from mcp import StdioServerParameters

    params = StdioServerParameters(command=sys.executable, args=["-m", "bridge_runtime", "--transport", "stdio", "--workspace", str(tmp_path / "ws"), "--data", str(tmp_path / "data")])
    async with Client(params) as client:
        result = await client.call_tool("env_info", {})
    assert not result.is_error
    assert result.structured_content["os"] == current_os()
