from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from klh_poko.conversation.timers import DeviceTimers


async def test_timers_persist_per_device_and_require_a_matching_ack(tmp_path: Path) -> None:
    clock = [1000.0]
    path = tmp_path / "timers.sqlite3"
    snapshots: list[dict[str, Any]] = []
    armed = True

    async def send(schedule: dict[str, Any]) -> None:
        snapshots.append(schedule)
        timers.acknowledge("stale", True)
        timers.acknowledge(schedule["token"], armed)

    timers = DeviceTimers(path, "kitchen", send, now=lambda: clock[0])
    result = await timers.execute({"action": "create", "seconds": 300.0, "label": "麵"})
    assert result["ok"] and snapshots[-1]["timers"][0]["remaining_ms"] == 300_000
    first_id = result["timers"][0]["timer_id"]
    clock[0] += 30
    await timers.execute({"action": "create", "seconds": 60, "label": "茶"})
    failed = await timers.execute({"action": "cancel"})
    assert not failed["ok"] and len(failed["timers"]) == 2
    result = await timers.execute({"action": "extend", "seconds": 120, "label": "麵"})
    assert result["ok"] and result["timers"][-1]["remaining_seconds"] == 390

    other = DeviceTimers(path, "office", send, now=lambda: clock[0])
    await other.restore()
    assert not snapshots[-1]["timers"]
    timers = DeviceTimers(path, "kitchen", send, now=lambda: clock[0])
    await timers.restore()
    assert len(snapshots[-1]["timers"]) == 2
    armed = False
    result = await timers.execute({"action": "cancel", "timer_id": first_id})
    assert not result["ok"] and "unconfirmed" in result["error"]
    armed = True
    result = await timers.execute({"action": "list"})
    assert result["ok"] and [t["label"] for t in result["timers"]] == ["茶"]
    clock[0] += 60
    await timers.restore()
    assert snapshots[-1]["timers"] == []


@pytest.mark.parametrize("seconds", [True, 0, -1, 1.5, 86_401, "60"])
async def test_invalid_duration_never_arms(tmp_path: Path, seconds: Any) -> None:
    async def unexpected(_: dict[str, Any]) -> None:
        pytest.fail("invalid command reached the device")

    timers = DeviceTimers(tmp_path / "test.sqlite3", "kitchen", unexpected)
    assert not (await timers.execute({"action": "create", "seconds": seconds}))["ok"]
