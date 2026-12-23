import asyncio
from pathlib import Path

import pytest

from myclaude.core.llm.types import LLMResponse, ToolCallBlock
from .test_p3_workflow import Script, project, chat, write


@pytest.mark.parametrize("phase", ["before_write", "after_write"])
async def test_failing_hooks_fail_task_and_report_write_status(project, phase):
    script = Script([write("a", "changed")], "done")
    cmd = 'python -c "raise SystemExit(2)"'
    sm, sid, events = await chat(project, script, **{phase:cmd})
    await sm.seed_message(sid, "edit")
    assert Path("a").exists() == (phase == "after_write")
    assert events[-1] == ("failed", "hook_failed")
    assert phase in str(script.requests[-1][2][-1])


async def test_hooks_run_in_order_only_around_writes(project):
    script = Script([write("a", "changed")], "ok", "nothing")
    sm, sid, events = await chat(project, script, before_write="echo before>>log.txt",
                                 after_write="echo after>>log.txt")
    await sm.seed_message(sid, "edit")
    await sm.seed_message(sid, "hello")
    assert [line.strip() for line in Path("log.txt").read_text().splitlines()] == ["before", "after"]


async def test_parallel_agents_overlap_order_results_and_do_not_overwrite_each_other(project):
    entered = asyncio.Event()
    release = asyncio.Event()
    outputs = []
    workers = {}

    class Team:
        async def chat(self, *, messages, step, run_id, **kwargs):
            if run_id == "parent":
                if step == 1:
                    call = ToolCallBlock("group", "parallel_agents", {
                        "tasks":[{"description":name, "prompt":name} for name in ["left","right"]]})
                    return LLMResponse("tool_use", [call])
                outputs.append(messages[-1]["content"][0]["content"])
                return LLMResponse("end_turn", text="done")
            worker = messages[0]["content"]
            if step == 1:
                if worker == "left":
                    await asyncio.wait_for(entered.wait(), 2)
                else:
                    entered.set()
                    await asyncio.wait_for(release.wait(), 2)
                return LLMResponse("tool_use", [write("shared", worker)])
            workers[worker] = messages[-1]["content"][0].get("is_error", False)
            release.set()
            return LLMResponse("end_turn", text=f"result-{worker}")

    sm, sid, events = await chat(project, Team())
    await sm.seed_message(sid, "go", run_id="parent")
    assert workers == {"left": False, "right": True}
    assert Path("shared").read_text() == "left"
    assert outputs[0].index("result-left") < outputs[0].index("result-right")
    assert "conflict" in outputs[0].lower()


async def test_background_writes_are_joined_before_automatic_verification(project):
    async def reply(*, run_id, step, **kw):
        if step == 1:
            if run_id == "main":
                return LLMResponse("tool_use", [ToolCallBlock("b","spawn_agent",{
                    "description":"change", "prompt":"change", "run_in_background": True})])
            await asyncio.sleep(.1)
            return LLMResponse("tool_use", [write("worker.txt","done")])
        return LLMResponse("end_turn", text="ok")
    from types import SimpleNamespace
    sm, sid, events = await chat(project, SimpleNamespace(chat=reply),
                                 test_command="echo verified>verified.txt")
    await sm.seed_message(sid, "go", run_id="main")
    assert Path("verified.txt").exists() and Path("worker.txt").exists()
    assert events == [("success", None)]
