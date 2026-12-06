#!/usr/bin/env python3
"""Deterministic fake ACP child process speaking newline-delimited JSON-RPC 2.0.

Used by L2 contract tests to verify real subprocess stdio framing, dynamic
``configOptions`` updates (model change altering effort choices), ``session/cancel``,
unattended ``session/request_permission`` auto-deny, noisy stderr, >64 KiB stdout lines,
strict option readback failures, and unexpected process exit.
"""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\n")
    sys.stdout.flush()


class FakeAcpAgent:
    def __init__(self, effort_id: str = "thought_level", behavior: str = "normal") -> None:
        self.effort_id = effort_id
        self.behavior = behavior
        self.model = "gemini-4-neon"
        self.effort = "high"
        self.mcp_servers: list[dict[str, Any]] = []
        self.cancelled = False
        self._perm_futures: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._next_req_id = 9000

    def config_options(self) -> list[dict[str, Any]]:
        if self.behavior == "no_options":
            return []
        effort_choices = (
            ["low", "medium", "high", "xhigh"]
            if self.model == "gemini-4-hydrogen"
            else ["low", "medium", "high"]
        )
        return [
            {
                "id": "model",
                "category": "model",
                "currentValue": self.model,
                "options": [
                    {"value": "gemini-4-neon"},
                    {"value": "gemini-4-hydrogen"},
                    {"value": "gpt-6.2-astra"},
                ],
            },
            {
                "id": self.effort_id,
                "category": self.effort_id,
                "currentValue": self.effort,
                "options": [{"value": v} for v in effort_choices],
            },
        ]

    async def handle_line(self, msg: dict[str, Any]) -> None:
        if "id" in msg and "method" not in msg:
            fut = self._perm_futures.pop(int(msg["id"]), None)
            if fut is not None and not fut.done():
                fut.set_result(msg.get("result") or {})
            return

        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        if method == "initialize":
            _emit(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": 1,
                        "agentCapabilities": {},
                        "agentInfo": {"name": "fake-acp", "version": "0.1.0"},
                    },
                }
            )
            return

        if method == "session/new":
            self.mcp_servers = list(params.get("mcpServers") or [])
            _emit(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "sessionId": "sess-fake-1",
                        "configOptions": self.config_options(),
                    },
                }
            )
            return

        if method == "session/set_config_option":
            cfg_id = params.get("configId")
            val = str(params.get("value", ""))
            if self.behavior == "ignore_set":
                # Deliberately do not update currentValue to test readback verification.
                _emit(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"configOptions": self.config_options()},
                    }
                )
                return
            if cfg_id == "model":
                self.model = val
            elif cfg_id == self.effort_id:
                self.effort = val
            _emit(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"configOptions": self.config_options()},
                }
            )
            return

        if method == "session/cancel":
            self.cancelled = True
            return

        if method == "session/prompt":
            task = asyncio.create_task(self._run_prompt(req_id, params))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            return

    async def _run_prompt(self, req_id: Any, params: dict[str, Any]) -> None:
        blocks = params.get("prompt") or []
        text = "".join(str(b.get("text", "")) for b in blocks if isinstance(b, dict))

        if "MODE:MESSAGES" in text:
            self._emit_chunk("I will check. ", message_id="progress")
            self._emit_chunk("Try ", message_id="answer")
            self._emit_chunk("26 degrees.", message_id="answer")
            _emit({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
            return

        if "MODE:CRASH" in text:
            sys.exit(42)

        if "MODE:NOISY_STDERR" in text:
            # Exceed standard OS pipe buffer (~64 KiB) to verify stderr draining.
            for i in range(400):
                sys.stderr.write(f"debug-line-{i:04d} " + ("x" * 700) + "\n")
            sys.stderr.flush()
            self._emit_chunk("survived-noisy-stderr")
            _emit({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
            return

        if "MODE:LARGE_STDOUT" in text:
            # Exceed asyncio's default 64 KiB StreamReader line limit.
            payload = "A" * 131_072
            self._emit_chunk(payload)
            _emit({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
            return

        if "MODE:PERMISSION" in text:
            perm_id = self._next_req_id
            self._next_req_id += 1
            fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
            self._perm_futures[perm_id] = fut
            _emit(
                {
                    "jsonrpc": "2.0",
                    "id": perm_id,
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": "sess-fake-1",
                        "toolCall": {"title": "dangerous_shell_command"},
                        "options": [
                            {"optionId": "allow-1", "kind": "allow_once"},
                            {"optionId": "reject-1", "kind": "reject_once"},
                        ],
                    },
                }
            )
            perm_result = await fut
            outcome = perm_result.get("outcome", {})
            self._emit_chunk(
                f"permission_outcome={outcome.get('outcome')}:{outcome.get('optionId')}"
            )
            _emit({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
            return

        if "MODE:SLOW" in text:
            for step in range(25):
                if self.cancelled:
                    _emit({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "cancelled"}})
                    return
                if step == 0:
                    self._emit_chunk("working...")
                await asyncio.sleep(0.02)
            self._emit_chunk("done")
            _emit({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
            return

        self._emit_chunk(
            f"model={self.model} effort={self.effort} mcp={len(self.mcp_servers)} echo={text}"
        )
        _emit({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})

    @staticmethod
    def _emit_chunk(text: str, *, message_id: str | None = None) -> None:
        _emit(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "sess-fake-1",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        **({"messageId": message_id} if message_id else {}),
                        "content": {"type": "text", "text": text},
                    },
                },
            }
        )


async def main() -> None:
    effort_id = sys.argv[1] if len(sys.argv) > 1 else "thought_level"
    behavior = sys.argv[2] if len(sys.argv) > 2 else "normal"
    agent = FakeAcpAgent(effort_id=effort_id, behavior=behavior)
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    await loop.connect_read_pipe(lambda: protocol, sys.stdin)

    while True:
        raw = await reader.readline()
        if not raw:
            break
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        await agent.handle_line(json.loads(line))


if __name__ == "__main__":
    asyncio.run(main())
