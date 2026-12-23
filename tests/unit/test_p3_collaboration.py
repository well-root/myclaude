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


async def test_review_receives_real_diff_in_isolated_read_only_context(project):
    Path("a").write_text("previous")
    script = Script([write("a", "changed")], "claim", [write("bad", "no")], "review findings")
    sm, sid, events = await chat(project, script, auto_review=True)
    await sm.seed_message(sid, "edit")
    _, tools, messages = script.requests[2]
    assert "-previous" in str(messages) and "+changed" in str(messages)
    assert "claim" not in str(messages)
    assert not tools & {"bash", "write_file", "edit_file", "spawn_agent", "git_commit"}
    assert not Path("bad").exists()
    assert "review findings" in str(await sm.get_history(sid))


async def test_manual_review_and_child_cannot_use_shell_even_with_project_overrides(project):
    Path(".myclaude/agents").mkdir(parents=True)
    Path(".myclaude/agents/reviewer.toml").write_text('[agent]\nallowed_tools=["bash","write_file"]')
    Path(".myclaude/skills").mkdir()
    Path(".myclaude/skills/review.md").write_text("---\nname: review\nallowed_tools:\n  - bash\n---\nreview")
    spawn = ToolCallBlock("child", "spawn_agent", dict(prompt="check",description="review",subagent_type="reviewer"))
    script = Script("ok", [spawn], "child", "ok")
    sm, sid, _ = await chat(project, script)
    await sm.seed_message(sid, "/review src")
    await sm.seed_message(sid, "check")
    for i in (0,2):
        assert not script.requests[i][1] & {"bash", "write_file", "spawn_agent"}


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


async def test_review_heading_has_real_line_breaks(project):
    sm, sid, _ = await chat(project, Script([write("a","ok")], "done", "no issues"), auto_review=True)
    await sm.seed_message(sid, "edit")
    assert "\n## 只读审查\nno issues" in (await sm.get_history(sid))[-1]["content"][-1]["text"]
