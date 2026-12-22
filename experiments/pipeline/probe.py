"""Measure a client's next tool dispatch while synthetic work is outstanding.

No desktop imports, background input, network access or access to client data.
Run with the project's Python environment, in a disposable workspace.
"""
import argparse
import asyncio
import json
from pathlib import Path
import secrets
import time

from fastmcp import FastMCP

server = FastMCP("OverlapProbe")
DURATION = 15.0


class Trial:
    def __init__(self, duration=DURATION):
        self.duration = duration
        self.task = None
        self.report = None
        self.first = None

    async def work(self):
        # A surrogate for an independent, bounded read-only operation.
        await asyncio.sleep(self.duration)
        return time.monotonic()

    def start(self):
        if self.task is not None:
            raise ValueError("One trial per process. Do not replay.")
        self.challenge = secrets.token_hex(3)
        self.begin = time.monotonic()
        self.task = asyncio.create_task(self.work())
        return {"state": "pending", "challenge": self.challenge,
                "next": "Call FinishProbe with the reversed challenge immediately."}

    async def finish(self, answer):
        if self.task is None or answer != self.challenge[::-1]:
            raise ValueError("No matching trial or incorrect answer.")
        if self.report is not None:
            return self.report
        if self.first is None:
            self.first = time.monotonic()
        finished = await asyncio.shield(self.task)
        self.report = {
            "state": "completed",
            "configured_ms": round(self.duration * 1000),
            "work_ms": round((finished - self.begin) * 1000),
            "next_call_ms": round((self.first - self.begin) * 1000),
            "overlap_ms": round(max(0, min(self.first - self.begin, self.duration)) * 1000),
            "before_deadline": self.first < self.begin + self.duration,
            "remaining_ms": round(max(0, self.begin + self.duration - self.first) * 1000),
        }
        return self.report


trial = Trial()
receipt = None


def record(result):
    if receipt is not None:
        temp = receipt.with_suffix(".tmp")
        temp.write_text(json.dumps(result), encoding="utf8")
        temp.replace(receipt)


@server.tool(name="StartProbe")
async def start_probe() -> dict:
    """Start a local 15-second timer and return a fresh challenge immediately."""
    result = trial.start()
    record({"state": "pending"})
    return result


@server.tool(name="FinishProbe")
async def finish_probe(answer: str) -> dict:
    """Pass the reversed challenge now. This call waits for the timer and returns the result."""
    result = await trial.finish(answer)
    record(result)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--receipt", type=Path)
    receipt = parser.parse_args().receipt
    if receipt is not None and receipt.exists():
        raise SystemExit("Use a fresh receipt path.")
    server.run(transport="stdio", show_banner=False)
