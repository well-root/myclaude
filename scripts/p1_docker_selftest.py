"""Offline smoke test. Requires a running Docker engine and an existing Linux image."""
import argparse
import asyncio
import tempfile
from pathlib import Path

from myclaude.core.config import ShellConfig
from myclaude.core.tools.builtin import BashTool
from myclaude.core.workspace import Workspace


async def main(image):
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "visible.txt").write_text("example", encoding="utf8")
        (root / "private.key").write_text("fixture", encoding="utf8")
        tool = BashTool(Workspace(root), shell=ShellConfig(mode="docker", image=image))
        # Docker Desktop may report writable mode bits on a read-only 9p mount.
        # Verify the mount flags and an actual write, with /tmp as a control.
        command = """
            fail() { echo "Failed check: $1" >&2; exit 1; }
            test "$(id -u)" = 65534 || fail user
            test "$(cat visible.txt)" = example || fail visible-file
            test ! -e private.key || fail sensitive-file
            test -z "$ANTHROPIC_API_KEY" || fail credentials
            for iface in /sys/class/net/*; do
                test "$iface" = /sys/class/net/lo || fail network
            done
            work_ro=no
            while read -r source target filesystem options rest; do
                if test "$target" = /work; then
                    case ",$options," in *,ro,*) work_ro=yes ;; esac
                fi
            done < /proc/self/mounts
            test "$work_ro" = yes || fail read-only-mount
            echo check > /tmp/write-test || fail tmp-write
            if (echo check > /work/write-test) 2>/dev/null; then
                fail workspace-write
            fi
            echo isolated
        """
        result = await tool.invoke({"command":command, "timeout":20})
        if result.is_error or result.content.strip() != "isolated":
            raise SystemExit("Docker check failed: " + result.content)
        print("DOCKER SELFTEST OK")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", default=ShellConfig().image)
    asyncio.run(main(parser.parse_args().image))
