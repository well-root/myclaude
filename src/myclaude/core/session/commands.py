"""Shared routing for interactive clients and the session manager."""
CONTROL_COMMANDS = frozenset({
    "/memory", "/remember", "/forget",
    "/cancel-plan", "/checkpoint", "/checkpoints", "/undo", "/restore", "/diff",
})


def message_method(content: str) -> str:
    # Older daemons must reject read-only workflows, never interpret them as regular chat.
    if content.strip() and content.split(maxsplit=1)[0].casefold() in {"/plan", "/approve", "/review"}:
        return "session.workflow"
    return "session.send_message"
