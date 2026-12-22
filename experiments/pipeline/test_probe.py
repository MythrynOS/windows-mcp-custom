"""Run from the project root: python -m pytest experiments/pipeline"""
import asyncio
from pathlib import Path

import pytest
from fastmcp import Client

from .probe import Trial


@pytest.mark.asyncio
async def test_guard_and_idempotent_join():
    job = Trial(.05)
    with pytest.raises(ValueError):
        await job.finish("guess")
    ack = job.start()
    with pytest.raises(ValueError):
        job.start()
    with pytest.raises(ValueError):
        await job.finish("wrong")
    answer = ack["challenge"][::-1]
    first = await job.finish(answer)
    assert first == await job.finish(answer)
    assert first["before_deadline"]
    assert first["work_ms"] >= 45


@pytest.mark.asyncio
async def test_late_join():
    job = Trial(.01)
    ack = job.start()
    await job.task
    report = await job.finish(ack["challenge"][::-1])
    assert not report["before_deadline"]
    assert report["remaining_ms"] == 0


@pytest.mark.asyncio
async def test_stdio():
    import sys

    path = Path(__file__).with_name("probe.py")
    cfg = {"mcpServers": {"probe": {"command": sys.executable, "args": [str(path)]}}}
    async with Client(cfg, timeout=35) as client:
        ack = (await client.call_tool("StartProbe", {})).data
        assert ack["state"] == "pending"
        await asyncio.sleep(1)
        report = (await client.call_tool("FinishProbe", {"answer": ack["challenge"][::-1]})).data
        print(report)
        assert report["before_deadline"] and report["work_ms"] >= 14990
