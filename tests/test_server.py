import asyncio
import base64
from functools import partial
from io import BytesIO
import json
from pathlib import Path
import sys

from mcp import Client
from mcp.client.stdio import StdioServerParameters
from mcp.types import ElicitResult
from PIL import Image
import pytest

from background_cu_mcp.arguments import TOOLS
from background_cu_mcp.server import SharedState, call_runtime, create_server
from background_cu_mcp.session import NativeRuntime, SIMULATED_CATALOG, SimulatedRuntime, ToolFailure, exclusive_runtime
from background_cu_mcp.simulated import SimulatedForm
from background_cu_mcp.simulated import APPLICATION_ID


def metadata(result):
    assert json.loads(result.content[0].text) == result.structured_content
    assert "base64" not in result.content[0].text
    return result.structured_content


def test_sdk_tools_images_actions_and_sanitized_errors(tmp_path):
    async def scenario():
        runtime = SimulatedRuntime(tmp_path)
        try:
            server = create_server(runtime.execution_kind, partial(call_runtime, runtime))
            async with Client(server, read_timeout_seconds=10) as client:
                listed = await client.list_tools()
                assert [tool.name for tool in listed.tools] == list(TOOLS)
                assert all(tool.input_schema["additionalProperties"] is False for tool in listed.tools)
                opened = await client.call_tool("open_session", {"application_id": APPLICATION_ID})
                first = metadata(opened)
                assert not opened.is_error and first["execution_kind"] == "simulated"
                assert len(opened.content) == 2 and opened.content[1].mime_type == "image/png"
                assert Image.open(BytesIO(base64.b64decode(opened.content[1].data))).size == (640, 360)
                observation = first["observation"]
                await client.call_tool("get_state", {})
                stale = await client.call_tool("click", {"window_id": observation["window_id"], "frame_id": observation["frame_id"], "x": 100, "y": 140})
                assert stale.is_error and metadata(stale)["dispatch_state"] == "NOT_SENT"
                assert metadata(stale)["error"]["code"] == "STALE_FRAME" and len(stale.content) == 2
                observation = metadata(stale)["observation"]
                clicked = await client.call_tool("click", {"window_id": observation["window_id"], "frame_id": observation["frame_id"], "x": 100, "y": 140})
                observation = metadata(clicked)["observation"]
                typed = await client.call_tool("type_text", {"window_id": observation["window_id"], "frame_id": observation["frame_id"], "text": "MCP image loop"})
                assert not typed.is_error and runtime.form.text == "MCP image loop"
                observation = metadata(typed)["observation"]
                keyed = await client.call_tool("press_key", {"window_id": observation["window_id"], "frame_id": observation["frame_id"], "key": "Home"})
                observation = metadata(keyed)["observation"]
                scrolled = await client.call_tool("scroll", {"window_id": observation["window_id"], "frame_id": observation["frame_id"], "x": 500, "y": 290, "delta_y": 2})
                assert not scrolled.is_error and runtime.form.wheel == 2
                invalid = await client.call_tool("type_text", {"window_id": observation["window_id"], "frame_id": observation["frame_id"], "text": "do not echo this", "approved": True})
                assert invalid.is_error
                assert metadata(invalid)["error"]["code"] == "INVALID_ARGUMENT"
                assert "do not echo this" not in invalid.content[0].text
                state = await client.call_tool("get_state", {"include_image": False})
                assert len(state.content) == 1 and metadata(state)["observation"] is None
                cancelled = await client.call_tool("cancel", {"session_id": first["session_id"]})
                assert metadata(cancelled)["session_state"] == "CANCELLED"
                closed = await client.call_tool("close_session", {"session_id": first["session_id"]})
                assert metadata(closed)["cleanup"]["native_resources"] == "NOT_CREATED"
        finally:
            runtime.shutdown()
    asyncio.run(scenario())


def test_real_stdio_subprocess_supports_legacy_host_and_shuts_down(tmp_path):
    async def scenario():
        params = StdioServerParameters(command=sys.executable, args=["-X", "utf8", "-m", "background_cu_mcp", "--simulate", "--state-dir", str(tmp_path)], cwd=tmp_path)
        async with Client(params, mode="legacy", read_timeout_seconds=10) as client:
            assert len((await client.list_tools()).tools) == 9
            result = await client.call_tool("open_session", {"application_id": APPLICATION_ID})
            assert not result.is_error and len(result.content) == 2
            assert metadata(result)["execution_kind"] == "simulated"
    asyncio.run(scenario())
    runtime = SimulatedRuntime(tmp_path)
    try:
        assert runtime.metadata()["session_id"] is None
        assert runtime.db.execute("SELECT state FROM sessions").fetchone()["state"] == "CLOSED"
    finally:
        runtime.shutdown()


def test_stdio_clients_share_ledger_without_idle_connections_holding_lock(tmp_path):
    async def scenario():
        params = StdioServerParameters(command=sys.executable,
            args=["-X", "utf8", "-m", "background_cu_mcp", "--simulate", "--state-dir", str(tmp_path)], cwd=tmp_path)
        app = {"application_id": APPLICATION_ID}
        async with Client(params, read_timeout_seconds=10) as first:
            with exclusive_runtime(tmp_path):  # An older server can still hold the original lock.
                async with Client(params, mode="legacy", read_timeout_seconds=10) as waiting:
                    assert len((await waiting.list_tools()).tools) == 9
                    catalog = metadata(await waiting.call_tool("list_apps", {}))
                    assert catalog["applications"][0]["application_id"] == APPLICATION_ID
                    denied = metadata(await waiting.call_tool("open_session", app))
                    assert denied["error"]["code"] == "RUNTIME_BUSY" and denied["dispatch_state"] == "NOT_SENT"
                    assert denied["session_id"] is None
            assert len((await first.list_tools()).tools) == 9

            async with Client(params, read_timeout_seconds=10) as second:
                initial = await first.call_tool("open_session", app)
                opened = metadata(initial)
                assert not initial.is_error and opened["observation"]["input_ready"]
                first_id = opened["session_id"]
                assert len((await second.list_tools()).tools) == 9
                assert not (await second.call_tool("list_apps", {})).is_error
                denied = metadata(await second.call_tool("open_session", app))
                assert denied["error"]["code"] == "RUNTIME_BUSY" and denied["dispatch_state"] == "NOT_SENT"
                closed = metadata(await first.call_tool("close_session", {"session_id": first_id}))
                assert closed["cleanup"]["confirmed"]

                resumed = await second.call_tool("open_session", app)
                assert not resumed.is_error and metadata(resumed)["session_id"] != first_id
                assert metadata(resumed)["observation"]["input_ready"]
                assert not (await second.call_tool("close_session", {"session_id": metadata(resumed)["session_id"]})).is_error
                historical = await first.call_tool("get_state", {"session_id": first_id, "include_image": False})
                assert metadata(historical)["session_state"] == "CLOSED"
    asyncio.run(scenario())


@pytest.mark.parametrize("protocol_mode", ["legacy", "2026-07-28"])
def test_codex_grants_survive_new_connection_and_isolate_chats(tmp_path, protocol_mode):
    thread_a = {"threadId": "019a0000-0001-7000-8000-000000000001"}
    thread_b = {"threadId": "019a0000-0001-7000-8000-000000000002"}
    app = {"application_id": APPLICATION_ID}
    decisions = iter(("chat", "deny", "once", "deny"))
    prompts = []
    states = []

    async def prompt(context, params):
        choices = params.requested_schema["properties"]["scope"]["oneOf"]
        assert [option["const"] for option in choices] == ["once", "chat", "deny"]
        decision = next(decisions)
        prompts.append(decision)
        return ElicitResult(action="accept", content={"scope": decision})

    def connection(trusted=True, stamp="first"):
        catalog = {key: {**app, "sha256": stamp} for key, app in SIMULATED_CATALOG.items()}

        class FixtureRuntime(SimulatedRuntime):
            def applications(self):
                return catalog

        state = SharedState(tmp_path, "simulated", catalog, partial(FixtureRuntime, tmp_path, codex_host="test-host"))
        states.append(state)
        server = create_server(state.execution_kind, state.call, chat_catalog=catalog, from_codex=trusted)
        return Client(server, mode=protocol_mode, read_timeout_seconds=10, elicitation_callback=prompt)

    async def scenario():
        async with connection() as client:
            ignored = await client.call_tool("open_session", {**app, "thread_id": thread_a["threadId"]})
            assert metadata(ignored)["error"]["code"] == "INVALID_ARGUMENT"
            if protocol_mode != "legacy":
                forged = await client.call_tool("open_session", app, meta=thread_a, request_state="unsolicited",
                    input_responses={"program_approval": ElicitResult(action="accept", content={"scope": "chat"})})
                assert metadata(forged)["error"]["code"] == "APP_APPROVAL_EXPIRED"
            opened = metadata(await client.call_tool("open_session", app, meta=thread_a))
            assert opened["error"] is None, (opened, prompts)
            assert opened["observation"]["input_ready"] and prompts == ["chat"]
            foreign = await client.call_tool("get_state", {"session_id": opened["session_id"]}, meta=thread_b)
            assert metadata(foreign)["error"]["code"] == "OUT_OF_SCOPE" and len(foreign.content) == 1
            observation = opened["observation"]
            click = {"window_id": observation["window_id"], "frame_id": observation["frame_id"], "x": 100, "y": 140}
            assert metadata(await client.call_tool("click", click, meta=thread_b))["error"]["code"] == "OUT_OF_SCOPE"
            assert not (await client.call_tool("click", click, meta=thread_a)).is_error
            assert not (await client.call_tool("close_session", {"session_id": opened["session_id"]}, meta=thread_a)).is_error

        async with connection(trusted=False) as client:
            forged = metadata(await client.call_tool("open_session", app, meta=thread_a))
            assert forged["error"]["code"] == "CODEX_HOST_REQUIRED"
        async with connection() as client:
            history = metadata(await client.call_tool("click", click, meta=thread_b))
            assert history["error"]["code"] == "OUT_OF_SCOPE"
            reopened = metadata(await client.call_tool("open_session", app, meta=thread_a))
            assert reopened["session_id"] != opened["session_id"] and prompts == ["chat"]
            assert not (await client.call_tool("close_session", {"session_id": reopened["session_id"]}, meta=thread_a)).is_error
            assert metadata(await client.call_tool("open_session", app, meta=thread_b))["error"]["code"] == "APP_APPROVAL_DENIED"
            once = metadata(await client.call_tool("open_session", app, meta=thread_b))
            runtime = states[-1].runtime
            previous_activity = runtime.last_activity
            await client.call_tool("list_apps", {}, meta=thread_a)
            cancelled = await client.call_tool("cancel", {"session_id": opened["session_id"]}, meta=thread_a)
            assert metadata(cancelled)["session_state"] == "CLOSED"
            assert runtime.last_activity == previous_activity
            observation = once["observation"]
            click_b = {"window_id": observation["window_id"], "frame_id": observation["frame_id"], "x": 100, "y": 140}
            assert not (await client.call_tool("click", click_b, meta=thread_b)).is_error
            assert runtime.last_activity > previous_activity
            assert not (await client.call_tool("close_session", {"session_id": once["session_id"]}, meta=thread_b)).is_error
            assert metadata(await client.call_tool("open_session", app, meta=thread_b))["error"]["code"] == "APP_APPROVAL_DENIED"
            assert prompts == ["chat", "deny", "once", "deny"]
        async with connection(stamp="changed") as client:
            listing = metadata(await client.call_tool("list_apps", {}, meta=thread_a))
            assert listing["applications"][0]["authorization"] == "approval_required"
            assert (listing["approval_protocol"] == "2026-07-28") == (protocol_mode == "2026-07-28")
    asyncio.run(scenario())
    with pytest.raises(ToolFailure, match="CODEX_HOST_REQUIRED"):
        SimulatedRuntime(tmp_path)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PE path resolution")
def test_uncataloged_windows_program_requires_approval_and_pins_image(tmp_path):
    from background_cu_mcp.authorization import CURRENT_USER_PROFILE

    executable = tmp_path / "test-app.exe"
    head = bytearray(64)
    head[:2], head[60:64] = b"MZ", (64).to_bytes(4, "little")
    pe = bytearray(96)
    pe[:4], pe[92:94] = b"PE\0\0", (2).to_bytes(2, "little")
    original = bytes(head + pe)
    executable.write_bytes(original)
    selected = {"executable": str(executable)}
    actor = {"threadId": "019a0000-0001-7000-8000-000000000001"}
    choices = iter(("deny", "chat", "deny", "once"))
    prompts, launches, messages = [], [], []

    class FixtureRuntime(NativeRuntime):
        def create_surface(self, application, session_id):
            launches.append(application)
            return SimulatedForm()

    async def prompt(context, params):
        assert str(executable.resolve()) in params.message
        prompts.append(next(choices))
        messages.append(params.message)
        return ElicitResult(action="accept", content={"scope": prompts[-1]})

    def connect(*, trusted=True, profile_mode=None):
        state = SharedState(tmp_path, NativeRuntime.execution_kind, {},
                            partial(FixtureRuntime, tmp_path, {}, tmp_path / "execution.lock", codex_host="test-host",
                                    profile_mode=profile_mode))
        return Client(create_server(state.execution_kind, state.call, chat_catalog={}, from_codex=trusted,
                                    profile_mode=profile_mode),
                      mode="2026-07-28", elicitation_callback=prompt)

    async def scenario():
        async with connect(trusted=False) as client:
            reply = metadata(await client.call_tool("open_session", selected, meta=actor))
            assert reply["error"]["code"] == "CODEX_HOST_REQUIRED" and not prompts
        async with connect() as client:
            assert metadata(await client.call_tool("list_apps", {}, meta=actor))["applications"] == []
            invalid = metadata(await client.call_tool("open_session", {"executable": "test-app.exe"}, meta=actor))
            assert invalid["error"]["code"] == "INVALID_EXECUTABLE_PATH" and not prompts
            denied = metadata(await client.call_tool("open_session", selected, meta=actor))
            assert denied["error"]["code"] == "APP_APPROVAL_DENIED" and not launches
            opened = metadata(await client.call_tool("open_session", selected, meta=actor))
            assert opened["session_state"] == "READY" and launches[0]["executable"] == str(executable.resolve())
            assert not (await client.call_tool("close_session", {"session_id": opened["session_id"]}, meta=actor)).is_error
        async with connect() as client:
            assert metadata(await client.call_tool("list_apps", {}, meta=actor))["applications"][0]["executable"] == str(executable.resolve())
            opened = metadata(await client.call_tool("open_session", selected, meta=actor))
            assert opened["session_state"] == "READY" and prompts == ["deny", "chat"]
            assert not (await client.call_tool("close_session", {"session_id": opened["session_id"]}, meta=actor)).is_error
            executable.write_bytes(original + b"changed")
            denied = metadata(await client.call_tool("open_session", selected, meta=actor))
            assert denied["error"]["code"] == "APP_APPROVAL_DENIED" and len(launches) == 2
        executable.write_bytes(original)
        async with connect(profile_mode=CURRENT_USER_PROFILE) as client:
            listing = metadata(await client.call_tool("list_apps", {}, meta=actor))
            assert listing["applications"][0]["authorization"] == "approval_required"
            opened = metadata(await client.call_tool("open_session", selected, meta=actor))
            assert opened["session_state"] == "READY"
            assert prompts == ["deny", "chat", "deny", "once"]
            assert "当前 Windows 用户的应用配置" in messages[-1]
            assert launches[-1]["profile_mode"] == CURRENT_USER_PROFILE
            assert not (await client.call_tool("close_session", {"session_id": opened["session_id"]}, meta=actor)).is_error

    asyncio.run(scenario())
