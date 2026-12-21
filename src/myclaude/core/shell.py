"""Local and Docker execution for the built-in bash tool."""
from __future__ import annotations

import asyncio
import os
import shutil
import signal
import tempfile
import uuid
from pathlib import Path

from myclaude.core.config import ShellConfig
from myclaude.core.workspace import Workspace

_MAX_OUTPUT = 65536
_LOCAL_ENV = {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
              "HOME", "USERPROFILE", "LANG", "LC_ALL", "VIRTUAL_ENV", "PYTHONIOENCODING"}


def copy_snapshot(workspace: Workspace, out: Path, max_mb: int = 128) -> None:
    """Only copy regular files. Never bind the real project, home or Docker socket."""
    remaining = max_mb * 1024 * 1024
    count = 0
    for parent, dirs, files in os.walk(workspace.root):
        root = Path(parent)
        def allowed(name: str) -> bool:
            path = root / name
            return (not name.startswith(".") and path != out and not path.is_symlink()
                    and not path.is_junction() and workspace.can_access(path.relative_to(workspace.root)))
        dirs[:] = [n for n in dirs if n not in {"node_modules", "__pycache__", "venv"} and allowed(n)]
        dest = out / root.relative_to(workspace.root)
        dest.mkdir(parents=True, exist_ok=True)
        count += len(dirs) + len(files)
        if count > 20000:
            raise ValueError("Too many workspace entries for Docker snapshot")
        for name in files:
            if not allowed(name):
                continue
            path = workspace.resolve_path((root / name).relative_to(workspace.root))
            remaining -= path.stat().st_size
            if remaining < 0:
                raise ValueError("Docker snapshot size limit exceeded")
            shutil.copyfile(path, dest / name)


def docker_args(executable: str, config: ShellConfig, snapshot: Path, name: str, command: str):
    if "," in str(snapshot):
        raise ValueError("Unsupported comma in snapshot location")
    return [executable, "run", "--rm", "--pull=never", "--name", name, "--network=none",
            "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--user=65534:65534", f"--cpus={config.cpus}", f"--memory={config.memory_mb}m",
            f"--pids-limit={config.pids}", "--tmpfs=/tmp:rw,nosuid,nodev,size=32m",
            "--mount", f"type=bind,src={snapshot},dst=/work,readonly", "--workdir=/work",
            "--entrypoint=/bin/sh", config.image, "-c", command]


async def _terminate(proc: asyncio.subprocess.Process) -> None:
    if os.name == "nt":
        if proc.returncode is None:
            try:
                kill = await asyncio.create_subprocess_exec(
                    str(Path(os.environ["SystemRoot"])/"System32/taskkill.exe"),
                    "/PID", str(proc.pid), "/T", "/F", stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL)
                await asyncio.wait_for(kill.wait(), 4)
            except (OSError, TimeoutError):
                pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    await proc.communicate()


async def _execute(command, cwd, env, timeout):
    options = dict(cwd=cwd, env=env, stdin=asyncio.subprocess.DEVNULL,
                   stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                   start_new_session=os.name != "nt")
    if isinstance(command, str):
        proc = await asyncio.create_subprocess_shell(command, **options)
    else:
        proc = await asyncio.create_subprocess_exec(*command, **options)
    data = bytearray()
    truncated = False
    try:
        async with asyncio.timeout(timeout):
            while chunk := await proc.stdout.read(16384):
                capacity = _MAX_OUTPUT - len(data)
                data.extend(chunk[:capacity])
                truncated |= len(chunk) > capacity
            code = await proc.wait()
    except (TimeoutError, asyncio.CancelledError):
        await _terminate(proc)
        raise
    return code, data.decode("utf-8", errors="replace") + ("\n[truncated]" if truncated else "")


async def execute_shell(workspace: Workspace, cfg: ShellConfig, command: str, timeout: int):
    env = {k:v for k,v in os.environ.items() if k.upper() in _LOCAL_ENV}
    if cfg.mode == "local":
        return await _execute(command, workspace.root, env, timeout)
    docker = shutil.which("docker")
    if not docker:
        raise FileNotFoundError("Docker CLI unavailable. Local fallback is disabled.")
    name = "myclaude-" + uuid.uuid4().hex
    with tempfile.TemporaryDirectory(prefix="myclaude-shell-") as temp:
        snapshot = Path(temp).resolve() / "work"
        snapshot.mkdir(mode=0o755)
        copy = asyncio.create_task(asyncio.to_thread(copy_snapshot, workspace, snapshot, cfg.snapshot_mb))
        try:
            await asyncio.shield(copy)
        except asyncio.CancelledError:
            await copy
            raise
        args = docker_args(docker, cfg, snapshot, name, command)
        try:
            return await _execute(args, snapshot, env, timeout)
        except (TimeoutError, asyncio.CancelledError):
            try:
                await _execute([docker, "rm", "-f", name], snapshot, env, 6)
            except (TimeoutError, OSError):
                pass
            raise
