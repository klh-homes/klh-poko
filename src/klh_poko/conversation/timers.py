"""Device-scoped countdowns. The device owns ringing, independently of Live."""

from __future__ import annotations

import asyncio
import math
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import closing
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from klh_poko.live.base import ToolDeclaration

MAX_SECONDS = 86_400
MAX_TIMERS = 16
TIMER_TOOL = ToolDeclaration(
    name="room_timer",
    description=(
        "Manage audible countdowns on the current device. Convert duration to whole seconds. "
        "Use create, list (remaining time), extend or cancel. Use a label to distinguish timers. "
        "If ambiguous, ask which timer. Announce success only on ok. Do not delegate or use HA "
        "for these countdowns. This tool does not schedule appliance actions."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["create", "list", "extend", "cancel"]},
            "seconds": {"type": "integer", "description": "Duration to add in seconds"},
            "label": {"type": "string", "description": "Optional short name such as 煮麵"},
            "timer_id": {"type": "string", "description": "ID from an earlier result"},
        },
        "required": ["action"],
    },
)


class TimerCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    action: Literal["create", "list", "extend", "cancel"]
    seconds: int | None = Field(default=None, strict=True, ge=1, le=MAX_SECONDS)
    label: str = Field(default="", max_length=64)
    timer_id: str = Field(default="", max_length=64)

    @field_validator("seconds", mode="before")
    @classmethod
    def whole_seconds(cls, value: Any) -> Any:
        # Some provider SDKs decode JSON numbers as doubles.
        return int(value) if isinstance(value, float) and value.is_integer() else value


class DeviceTimers:
    """One connection to a timer-capable device. Mutations are serialized through its ACK."""

    def __init__(
        self,
        path: Path,
        device: str,
        send: Callable[[dict[str, Any]], Awaitable[None]],
        *,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.path = path
        self.device = device
        self.send = send
        self.now = now
        self._lock = asyncio.Lock()
        self._pending: tuple[str, asyncio.Future[bool]] | None = None

    def _apply(self, command: TimerCommand) -> dict[str, Any]:
        now = self.now()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS timers("
                "device TEXT NOT NULL, id TEXT PRIMARY KEY, label TEXT NOT NULL, due REAL NOT NULL)"
            )
            db.execute("DELETE FROM timers WHERE due <= ?", (now,))

            def active() -> list[dict[str, Any]]:
                return [
                    dict(row)
                    for row in db.execute(
                        "SELECT id, label, due FROM timers WHERE device=? ORDER BY due, id",
                        (self.device,),
                    )
                ]

            timers = active()
            if command.action == "create":
                if command.seconds is None or command.timer_id or len(timers) >= MAX_TIMERS:
                    return {
                        "ok": False,
                        "error": "Supply a duration; at most 16 timers per device.",
                    }
                db.execute(
                    "INSERT INTO timers VALUES (?, ?, ?, ?)",
                    (
                        self.device,
                        uuid.uuid4().hex,
                        command.label,
                        now + command.seconds,
                    ),
                )
            elif command.action in ("extend", "cancel"):
                matches = [
                    item
                    for item in timers
                    if (not command.timer_id or command.timer_id == item["id"])
                    and (not command.label or command.label == item["label"])
                ]
                if len(matches) != 1:
                    return {
                        "ok": False,
                        "error": "Ask which timer." if matches else "No matching timer.",
                        "timers": self._summary(matches, now),
                    }
                target = matches[0]
                if command.action == "cancel":
                    db.execute("DELETE FROM timers WHERE id=?", (target["id"],))
                elif (
                    command.seconds is not None
                    and target["due"] + command.seconds <= now + MAX_SECONDS
                ):
                    db.execute(
                        "UPDATE timers SET due=due+? WHERE id=?", (command.seconds, target["id"])
                    )
                else:
                    return {"ok": False, "error": "Supply a duration within the 24-hour limit."}
            return {"ok": True, "timers": active()}

    @staticmethod
    def _summary(timers: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
        return [
            {
                "timer_id": t["id"],
                "label": t["label"],
                "remaining_seconds": max(0, math.ceil(t["due"] - now)),
            }
            for t in timers
        ]

    def snapshot(self, timers: list[dict[str, Any]], token: str) -> dict[str, Any]:
        now = self.now()
        return {
            "type": "timer_schedule",
            "token": token,
            "timers": [
                {"id": t["id"], "remaining_ms": max(0, round((t["due"] - now) * 1000))}
                for t in timers
            ],
        }

    async def restore(self) -> bool:
        try:
            self.path.parent.mkdir(exist_ok=True, parents=True)
            result = self._apply(TimerCommand(action="list"))
        except OSError, sqlite3.Error:
            return False
        await self.send(self.snapshot(result["timers"], ""))
        return True

    def acknowledge(self, token: str, armed: bool) -> None:
        if self._pending and self._pending[0] == token and not self._pending[1].done():
            self._pending[1].set_result(armed)

    def cancel_pending(self) -> None:
        if self._pending and not self._pending[1].done():
            self._pending[1].set_result(False)

    async def execute(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            command = TimerCommand.model_validate(args)
        except ValidationError:
            return {"ok": False, "error": "Invalid countdown arguments or duration."}
        async with self._lock:
            try:
                result = self._apply(command)
                if not result["ok"]:
                    return result
                timers = result["timers"]
                # Also resync on list so an uncertain acknowledgement can be recovered
                # without repeating the original create/extend operation.
                token = uuid.uuid4().hex
                acknowledged = asyncio.get_running_loop().create_future()
                self._pending = (token, acknowledged)
                async with asyncio.timeout(3):
                    await self.send(self.snapshot(timers, token))
                    if await acknowledged:
                        return {"ok": True, "timers": self._summary(timers, self.now())}
            except sqlite3.Error:
                return {"ok": False, "error": "Unable to save or read timers."}
            except TimeoutError, OSError, RuntimeError:
                pass
            finally:
                self._pending = None
            return {
                "ok": False,
                "error": "Saved schedule, but device audio is unconfirmed. "
                "Check with list; do not repeat the change.",
            }
