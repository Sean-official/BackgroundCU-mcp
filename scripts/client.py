"""Small SDK client for local protocol/image inspection; never a GUI driver."""

import argparse
import asyncio
import base64
import json
from pathlib import Path
import sys
import uuid

from mcp import Client
from mcp.client.stdio import StdioServerParameters


async def interact(directory: Path, mode: str, native: bool, catalog: Path | None, execution_lock: Path | None):
    directory = directory.resolve()
    images = directory / "client-images" / uuid.uuid4().hex
    images.mkdir(parents=True, exist_ok=True)
    args = ["-X", "utf8", "-m", "background_cu_mcp", "--win32" if native else "--simulate", "--state-dir", str(directory)]
    if native:
        args += ["--catalog", str(catalog.resolve()), "--execution-lock", str(execution_lock.resolve())]
    params = StdioServerParameters(command=sys.executable, args=args)
    async with Client(params, mode=mode, read_timeout_seconds=10) as client:
        print(json.dumps({"ready": True, "execution_kind": "background_win32" if native else "simulated", "tools": [tool.name for tool in (await client.list_tools()).tools]}), flush=True)
        count = 0
        while True:
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line:
                break
            request = json.loads(line)
            result = await client.call_tool(request["tool"], request.get("arguments", {}))
            count += 1
            paths = []
            for block in result.content:
                if block.type == "image":
                    path = images / f"{count:04d}.png"
                    path.write_bytes(base64.b64decode(block.data, validate=True))
                    paths.append(str(path))
            print(json.dumps({"is_error": result.is_error, "metadata": result.structured_content, "image_files": paths}, ensure_ascii=False), flush=True)


def main():
    parser = argparse.ArgumentParser(description="Inspect the simulator over real MCP STDIO. Accepts tool requests as JSON lines on stdin.")
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--mode", choices=["auto", "legacy"], default="auto")
    parser.add_argument("--win32", action="store_true")
    parser.add_argument("--catalog", type=Path)
    parser.add_argument("--execution-lock", type=Path)
    args = parser.parse_args()
    if args.win32 and (not args.catalog or not args.execution_lock):
        parser.error("--win32 requires --catalog and --execution-lock")
    asyncio.run(interact(args.state_dir, args.mode, args.win32, args.catalog, args.execution_lock))


if __name__ == "__main__":
    main()
