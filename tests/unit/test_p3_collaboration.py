import asyncio
from pathlib import Path

from myclaude.core.llm.types import LLMResponse, ToolCallBlock
from .test_p3_workflow import project, chat, write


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
