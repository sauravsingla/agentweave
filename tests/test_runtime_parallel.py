import asyncio

import pytest

from agentweave import (
    AgentWeaveRuntime,
    CallableExecutor,
    ModelResponse,
    StaticToolCatalog,
    ToolCall,
    ToolResult,
    ToolSpec,
)


class OneTurn:
    def __init__(self, calls):
        self.calls = tuple(calls)
        self.replies = []

    async def complete(self, messages, **kwargs):
        self.replies = [m["tool_call_id"] for m in messages if m["role"] == "tool"]
        if self.replies:
            self.contents = [m["content"] for m in messages if m["role"] == "tool"]
            return ModelResponse(text="done")
        return ModelResponse(tool_calls=self.calls)


def runtime(model, executor, *tools, **options):
    return AgentWeaveRuntime(
        model=model,
        catalog=StaticToolCatalog(tools or [ToolSpec(name="lookup")]),
        executor=executor,
        **options,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options, limit", [({}, 1), ({"parallel_tool_calls": True, "max_parallel_tool_calls": 2}, 2)]
)
async def test_parallelism_is_opt_in_bounded_and_preserves_both_result_orders(options, limit):
    model = OneTurn(ToolCall(name="lookup", id=str(i), arguments={"i": i}) for i in range(4))
    started = asyncio.Queue()
    release = [asyncio.Event() for _ in range(4)]
    active = peak = 0

    async def lookup(i):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        started.put_nowait(i)
        await release[i].wait()
        active -= 1
        return i

    runner = runtime(model, CallableExecutor({"lookup": lookup}), **options)
    async with asyncio.timeout(5):
        task = asyncio.create_task(runner.run("lookup"))
        for i in range(limit):
            assert await started.get() == i
        # Finish the second call first while the first is still waiting.
        for i in range(limit - 1, 4):
            release[i].set()
            if i < 3:
                assert await started.get() == i + 1
        release[0].set()
        result = await task

    assert peak == limit
    assert [r.content for r in result.tool_results] == [0, 1, 2, 3]
    assert model.replies == ["0", "1", "2", "3"]


@pytest.mark.asyncio
async def test_only_valid_authorized_calls_execute_and_a_raised_error_is_isolated():
    model = OneTurn(
        [
            ToolCall(name="lookup", id="bad", arguments={"input": -1}),
            ToolCall(name="not_visible", id="absent"),
            ToolCall(name="restricted", id="denied"),
            ToolCall(name="lookup", id="failed"),
            ToolCall(name="lookup", id="ok"),
        ]
    )
    executed = []

    class Executor:
        async def execute(self, call, context):
            executed.append(call.id)
            if call.id == "failed":
                raise ValueError("offline")
            return ToolResult(call.id, call.name, True, content=42)

    runner = runtime(
        model,
        Executor(),
        ToolSpec(name="lookup", input_schema={"properties": {"input": {"minimum": 0}}}),
        ToolSpec(name="restricted", risk_level="high"),
        parallel_tool_calls=True,
    )
    result = await runner.run("lookup restricted")

    assert executed == ["failed", "ok"]
    assert result.tool_results[0].error.startswith("invalid-tool-arguments:")
    assert result.tool_results[2].error == "authorization-denied:human-approval-required"
    assert [r.success for r in result.tool_results] == [False, False, False, False, True]
    assert model.replies == ["bad", "absent", "denied", "failed", "ok"]
    assert result.tool_results[-1].content == 42
    assert result.recovery_attempts == 1


@pytest.mark.asyncio
async def test_parallel_calls_with_the_same_replay_key_execute_once():
    calls = 0

    async def lookup():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        return calls

    model = OneTurn(ToolCall(name="lookup", id=i) for i in ("one", "two"))
    runner = runtime(
        model,
        CallableExecutor({"lookup": lookup}),
        ToolSpec(name="lookup", idempotency="arguments"),
        parallel_tool_calls=True,
    )
    result = await runner.run("lookup")

    assert calls == 1
    assert model.replies == ["one", "two"]
    assert result.provenance["replays"][0]["source_tool_call_id"] == "one"


@pytest.mark.asyncio
async def test_cancelling_the_run_stops_active_and_queued_calls():
    active = set()
    started = []
    ready = asyncio.Event()
    cleaning = asyncio.Event()
    release = asyncio.Event()

    async def lookup(i):
        active.add(i)
        started.append(i)
        if len(active) == 2:
            ready.set()
        try:
            if i < 2:
                await asyncio.Event().wait()
        except asyncio.CancelledError:
            if i == 1:
                cleaning.set()
                await release.wait()
                return "cleaned up"
            raise
        finally:
            active.remove(i)

    model = OneTurn(ToolCall(name="lookup", id=str(i), arguments={"i": i}) for i in range(4))
    runner = runtime(
        model,
        CallableExecutor({"lookup": lookup}),
        parallel_tool_calls=True,
        max_parallel_tool_calls=2,
    )
    async with asyncio.timeout(5):
        task = asyncio.create_task(runner.run("lookup"))
        await ready.wait()
        task.cancel()
        await cleaning.wait()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert started == [0, 1]
    assert not active


@pytest.mark.parametrize(
    "options", [{"parallel_tool_calls": "false"}, {"max_parallel_tool_calls": 0}]
)
def test_invalid_parallel_options_are_rejected(options):
    with pytest.raises(ValueError, match="parallel_tool_calls"):
        runtime(OneTurn([]), CallableExecutor({}), **options)


@pytest.mark.asyncio
async def test_cancelled_dependency_is_a_failed_call_not_a_cancelled_run():
    async def lookup(i):
        if i == 0:
            future = asyncio.get_running_loop().create_future()
            future.cancel()
            await future
        return i

    model = OneTurn(ToolCall(name="lookup", id=str(i), arguments={"i": i}) for i in range(2))
    runner = runtime(model, CallableExecutor({"lookup": lookup}), parallel_tool_calls=True)
    result = await runner.run("lookup")
    assert not result.tool_results[0].success
    assert result.tool_results[1].content == 1
    assert model.replies == ["0", "1"]


@pytest.mark.asyncio
async def test_sequential_replies_capture_each_result_before_the_next_call():
    state = {}

    def lookup(i):
        state["version"] = i
        return state

    model = OneTurn(ToolCall(name="lookup", id=str(i), arguments={"i": i}) for i in range(2))
    await runtime(model, CallableExecutor({"lookup": lookup})).run("lookup")
    assert model.contents == ['{"version":0}', '{"version":1}']
