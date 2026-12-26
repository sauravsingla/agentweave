import asyncio
from types import SimpleNamespace

import pytest

from agentweave import (
    AgentWeaveApplication,
    AgentWeaveRuntime,
    ComponentRegistry,
    CompositeToolCatalog,
    KeyPrefixExecutor,
    PluginManager,
    RunContext,
    StaticToolCatalog,
    ToolResult,
    ToolSpec,
)
from agentweave.integrations.mcp import MCPConnection, MCPExecutor, MCPToolCatalog
from agentweave_byom import ToolRoutingResult
from agentweave_security.authorization import AuthorizationDecision


class FirstRouter:
    version = "test-first"

    async def aroute(self, text, tools, *, max_tools=8):
        return ToolRoutingResult(
            selected=list(tools[:max_tools]),
            filtered=list(tools[max_tools:]),
            provenance={"router": self.version},
            confidence=1.0,
            abstained=False,
        )


class ToolCallingModel:
    def __init__(self, name, arguments):
        self.name = name
        self.arguments = arguments

    async def complete(self, messages, *, tools=None, **kwargs):
        if messages and messages[-1].get("role") == "tool":
            return {"choices": [{"message": {"content": "done", "tool_calls": []}}]}
        return {
            "choices": [
                {
                    "message": {
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call-1",
                                "type": "function",
                                "function": {
                                    "name": self.name,
                                    "arguments": self.arguments,
                                },
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        }


class CountingExecutor:
    def __init__(self):
        self.calls = []

    async def execute(self, call, context):
        self.calls.append(call)
        return ToolResult(
            call.id,
            call.name,
            True,
            content="ok",
            model_name=call.model_name,
            tool_key=call.tool_key,
        )


@pytest.mark.asyncio
async def test_duplicate_runtime_ids_are_not_silently_collapsed_and_aliases_disambiguate():
    tools = [
        ToolSpec(id="mcp:a:search", name="search", model_name="a_search", provider="mcp", source="a"),
        ToolSpec(id="mcp:b:search", name="search", model_name="b_search", provider="mcp", source="b"),
    ]
    runtime = AgentWeaveRuntime(
        model=ToolCallingModel("a_search", "{}"),
        catalog=StaticToolCatalog(tools),
        executor=CountingExecutor(),
        router=FirstRouter(),
        max_tools=2,
    )
    preview = await runtime.preview_route("search")
    assert {tool.key for tool in preview.selected} == {"mcp:a:search", "mcp:b:search"}


@pytest.mark.asyncio
async def test_duplicate_model_names_fail_loudly_instead_of_collapsing():
    runtime = AgentWeaveRuntime(
        model=ToolCallingModel("search", "{}"),
        catalog=StaticToolCatalog(
            [
                ToolSpec(id="a", name="search", provider="mcp", source="a"),
                ToolSpec(id="b", name="search", provider="mcp", source="b"),
            ]
        ),
        executor=CountingExecutor(),
        router=FirstRouter(),
        max_tools=2,
    )
    with pytest.raises(ValueError, match="duplicate model-visible tool name"):
        await runtime.preview_route("search")


@pytest.mark.asyncio
async def test_invalid_arguments_fail_before_authorization_or_execution():
    executor = CountingExecutor()
    runtime = AgentWeaveRuntime(
        model=ToolCallingModel("pay", '{"amount":"not-a-number"}'),
        catalog=StaticToolCatalog(
            [
                ToolSpec(
                    name="pay",
                    input_schema={
                        "type": "object",
                        "properties": {"amount": {"type": "number"}},
                        "required": ["amount"],
                        "additionalProperties": False,
                    },
                )
            ]
        ),
        executor=executor,
        router=FirstRouter(),
        max_recovery_attempts=0,
    )
    result = await runtime.run("pay")
    assert result.status == "needs-review"
    assert executor.calls == []
    assert result.tool_results[0].error.startswith("invalid-tool-arguments:schema-validation")


@pytest.mark.asyncio
async def test_argument_aware_authorization_receives_resolved_tool_and_arguments():
    class AmountPolicy:
        def authorize_tool(self, *, call, tool, context):
            assert tool.key == "payments:prod:transfer"
            assert context["tool_arguments"] == {"amount": 250}
            if call.arguments["amount"] > 100:
                return AuthorizationDecision(False, "amount-limit")
            return AuthorizationDecision(True, "allowed")

    executor = CountingExecutor()
    runtime = AgentWeaveRuntime(
        model=ToolCallingModel("transfer", '{"amount":250}'),
        catalog=StaticToolCatalog(
            [
                ToolSpec(
                    id="payments:prod:transfer",
                    name="transfer",
                    provider="payments",
                    source="prod",
                    input_schema={
                        "type": "object",
                        "properties": {"amount": {"type": "number"}},
                        "required": ["amount"],
                    },
                )
            ]
        ),
        executor=executor,
        router=FirstRouter(),
        authorization_policy=AmountPolicy(),
        max_recovery_attempts=0,
    )
    result = await runtime.run("transfer 250")
    assert executor.calls == []
    assert result.tool_results[0].error == "authorization-denied:amount-limit"


@pytest.mark.asyncio
async def test_runtime_reports_stage_telemetry():
    runtime = AgentWeaveRuntime(
        model=ToolCallingModel("read", "{}"),
        catalog=StaticToolCatalog([ToolSpec(name="read")]),
        executor=CountingExecutor(),
        router=FirstRouter(),
    )
    result = await runtime.run("read")
    stages = [event["stage"] for event in result.telemetry["events"]]
    assert "catalog" in stages
    assert "scope_route" in stages
    assert "model" in stages
    assert "schema_validation" in stages
    assert "authorization" in stages
    assert "execution" in stages


class FakeMCPClient:
    async def list_tools(self, cursor=None):
        return SimpleNamespace(
            tools=[
                SimpleNamespace(
                    name="read",
                    description="read",
                    input_schema={"type": "object", "properties": {}},
                    output_schema=None,
                    annotations=SimpleNamespace(destructiveHint=False),
                    meta={"agentweave": {"permissions": ["read"]}},
                    title="Read",
                )
            ],
            next_cursor=None,
        )

    async def call_tool(self, name, arguments):
        return SimpleNamespace(
            is_error=False,
            content=[{"type": "text", "text": "ok"}],
            structured_content={"ok": True},
            meta={},
        )


class CountingCM:
    def __init__(self, client, counters):
        self.client = client
        self.counters = counters

    async def __aenter__(self):
        self.counters["enter"] += 1
        return self.client

    async def __aexit__(self, exc_type, exc, tb):
        self.counters["exit"] += 1
        return False


@pytest.mark.asyncio
async def test_shared_mcp_connection_is_reused_and_policy_metadata_is_restrictive():
    client = FakeMCPClient()
    counters = {"enter": 0, "exit": 0}
    connection = MCPConnection(
        object(),
        client_factory=lambda target: CountingCM(client, counters),
    )
    catalog = MCPToolCatalog(connection=connection, source="unit")
    executor = MCPExecutor(connection=connection)

    await connection.start()
    tools = await catalog.list_tools(RunContext(permissions=frozenset({"read"})))
    result = await executor.execute(
        SimpleNamespace(id="c1", name="read", arguments={}, model_name="read", tool_key=tools[0].key),
        RunContext(),
    )
    await connection.stop()

    assert counters == {"enter": 1, "exit": 1}
    assert tools[0].permissions == frozenset({"read"})
    assert result.success is True


class FinalModel:
    async def complete(self, messages, *, tools=None, **kwargs):
        return {"choices": [{"message": {"content": "ok", "tool_calls": []}}]}


class LifecyclePlugin:
    name = "life"
    api_version = "1"

    def __init__(self):
        self.events = []

    def configure(self, registry: ComponentRegistry):
        self.events.append("configure")

    async def start(self, runtime):
        self.events.append("start")

    async def stop(self):
        self.events.append("stop")


@pytest.mark.asyncio
async def test_application_owns_plugin_and_runtime_lifecycle():
    plugin = LifecyclePlugin()
    manager = PluginManager()
    manager.register("life", plugin)
    runtime = AgentWeaveRuntime(
        model=FinalModel(),
        catalog=StaticToolCatalog([]),
        executor=CountingExecutor(),
        router=FirstRouter(),
    )
    app = AgentWeaveApplication(runtime, plugin_manager=manager)
    result = await app.run("hello")
    assert result.status == "completed"
    assert plugin.events == ["configure", "start", "stop"]
    assert runtime._started is False


class StartStopProbe:
    def __init__(self, name, events, *, fail=False, stop_error=None):
        self.name = name
        self.events = events
        self.fail = fail
        self.stop_error = stop_error

    async def start(self):
        self.events.append(f"start:{self.name}")
        if self.fail:
            raise RuntimeError(f"start-failed:{self.name}")

    async def stop(self):
        self.events.append(f"stop:{self.name}")
        if self.stop_error is not None:
            raise self.stop_error


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [OSError("catalog"), asyncio.CancelledError()])
async def test_runtime_stops_each_component_once_in_reverse_start_order(error):
    events = []
    shared = StartStopProbe("shared", events)
    catalog = StartStopProbe("catalog", events, stop_error=error)
    runtime = AgentWeaveRuntime(
        model=shared,
        catalog=catalog,
        executor=StartStopProbe("executor", events),
        search_provider=shared,
        router=FirstRouter(),
    )
    await runtime.start()
    await runtime.start()
    with pytest.raises(type(error)) as caught:
        await runtime.stop()
    assert caught.value is error
    await runtime.stop()
    cycle = [
        "start:shared", "start:catalog", "start:executor",
        "stop:executor", "stop:catalog", "stop:shared",
    ]
    assert events == cycle

    catalog.stop_error = None
    with pytest.raises(ValueError, match="body"):
        async with runtime:
            raise ValueError("body")
    assert events == cycle * 2


@pytest.mark.asyncio
async def test_runtime_groups_sync_and_async_stop_errors_in_shutdown_order():
    events = []
    search_error = ValueError("search")
    executor_error = RuntimeError("executor")

    class SyncSearch:
        def start(self):
            events.append("start:search")

        def stop(self):
            events.append("stop:search")
            raise search_error

    runtime = AgentWeaveRuntime(
        model=StartStopProbe("model", events),
        catalog=StaticToolCatalog([]),
        executor=StartStopProbe("executor", events, stop_error=executor_error),
        search_provider=SyncSearch(),
        router=FirstRouter(),
    )
    with pytest.raises(ExceptionGroup) as caught:
        async with runtime:
            pass
    assert caught.value.exceptions == (search_error, executor_error)
    assert events == [
        "start:model", "start:executor", "start:search",
        "stop:search", "stop:executor", "stop:model",
    ]


@pytest.mark.asyncio
async def test_runtime_context_preserves_body_and_cleanup_errors():
    body_error = ValueError("body")
    cleanup_error = OSError("cleanup")

    class StopOnly:
        def stop(self):
            raise cleanup_error

    runtime = AgentWeaveRuntime(
        model=StopOnly(),
        catalog=StaticToolCatalog([]),
        executor=CountingExecutor(),
        router=FirstRouter(),
    )
    with pytest.raises(ExceptionGroup) as caught:
        async with runtime:
            raise body_error
    assert caught.value.exceptions == (body_error, cleanup_error)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_error", [None, OSError("rollback")])
async def test_runtime_start_rolls_back_partial_startup(stop_error):
    events = []
    runtime = AgentWeaveRuntime(
        model=StartStopProbe("model", events, stop_error=stop_error),
        catalog=StartStopProbe("catalog", events, fail=True),
        executor=StartStopProbe("executor", events),
        router=FirstRouter(),
    )
    with pytest.raises(RuntimeError, match="start-failed:catalog"):
        await runtime.start()
    assert events == ["start:model", "start:catalog", "stop:model"]
    assert runtime._started is False


@pytest.mark.asyncio
async def test_composite_catalog_start_rolls_back_partial_startup():
    events = []
    catalog = CompositeToolCatalog(
        [StartStopProbe("one", events), StartStopProbe("two", events, fail=True)]
    )
    with pytest.raises(RuntimeError, match="start-failed:two"):
        await catalog.start()
    assert events == ["start:one", "start:two", "stop:one"]


@pytest.mark.asyncio
async def test_key_prefix_executor_start_rolls_back_unique_executors():
    events = []
    first = StartStopProbe("one", events)
    second = StartStopProbe("two", events, fail=True)
    executor = KeyPrefixExecutor({"a:": first, "alias:": first, "b:": second})
    with pytest.raises(RuntimeError, match="start-failed:two"):
        await executor.start()
    assert events == ["start:one", "start:two", "stop:one"]


def test_mcp_implicit_source_redacts_query_and_fragment_but_explicit_source_wins():
    target = "https://Example.COM:8443/mcp?token=top-secret#fragment"
    implicit = MCPToolCatalog(connection=MCPConnection(target, client_factory=lambda _: None))
    explicit = MCPToolCatalog(
        connection=MCPConnection(target, client_factory=lambda _: None), source="logical-source"
    )
    assert implicit.source == "https://example.com:8443/mcp"
    assert "top-secret" not in implicit.source
    assert explicit.source == "logical-source"
