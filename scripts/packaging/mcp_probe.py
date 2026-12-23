"""Exercise the installed servers with the tool environment's MCP SDK."""

import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def check_tlc(root):
    sys.path.insert(0, str(root / "src"))
    from specular import tlc_tasks

    work = Path.cwd()
    owner = work / "agent.log"
    resources = work / "reservations"
    # The MCP client only forwards the configured variables. A stray python3
    # on PATH must never take over the worker's resource guard.
    shadow = work / "shadow"
    shadow.mkdir()
    (shadow / "python3").write_text("#!/bin/sh\nexit 97\n")
    (shadow / "python3").chmod(0o755)
    env = dict(
        os.environ,
        PATH=str(shadow) + os.pathsep + os.environ["PATH"],
        SPECULAR_WORK_DIR=str(work),
        SPECULAR_TLC_RESOURCE_DIR=str(resources),
        SPECULAR_TLC_MEMORY_LIMIT="2G",
        SPECULAR_TLC_WORKER_LIMIT="1",
    )
    tlc_tasks.prepare_environment(env, owner)
    try:
        config = json.loads(Path(env["SPECULAR_TLC_TOOL_CONFIG"]).read_text())
        params = StdioServerParameters(**config["mcpServers"]["specular_tlc"])
        async with stdio_client(params) as streams, ClientSession(*streams) as session:
            await session.initialize()
            assert {"start_tlc", "wait_tlc"} <= {t.name for t in (await session.list_tools()).tools}
            started = await session.call_tool(
                "start_tlc",
                {
                    "work_dir": str(work),
                    "spec_file": "Tiny.tla",
                    "config_file": "Tiny.cfg",
                    "options": ["-m", "512M", "-M", "256M", "-w", "1", "-t", "1"],
                },
            )
            assert not started.isError, started.content
            task_id = json.loads(started.content[0].text)["task_id"]
            waited = await session.call_tool("wait_tlc", {"task_ids": [task_id], "timeout_seconds": 30})
            assert not waited.isError, waited.content
            task = json.loads(waited.content[0].text)["tasks"][0]
            assert task["exit_code"] == 0, Path(task["launcher_log_path"]).read_text()
            assert "2 distinct states" in Path(task["log_path"]).read_text()
        assert not tlc_tasks.live_owned_tasks(work, owner)
        (ledger,) = resources.glob("*/ledger.json")
        assert not json.loads(ledger.read_text())["reservations"]
    finally:
        tlc_tasks.stop_owned_tasks(work, owner)


async def main():
    if sys.argv[1] == "--tlc":
        return await check_tlc(Path(os.environ["SPECULAR_ROOT"]))
    server = StdioServerParameters(
        command=sys.executable, args=[sys.argv[1]], env={"SPECULAR_ROOT": os.environ["SPECULAR_ROOT"]}
    )
    async with stdio_client(server) as streams, ClientSession(*streams) as session:
        await session.initialize()
        assert (await session.list_tools()).tools


if __name__ == "__main__":
    asyncio.run(main())
