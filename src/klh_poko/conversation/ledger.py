"""Background ACP task ledger with reconnect reconciliation and played-offset tracking."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

CallerRole = Literal["owner", "guest"]
TaskExecStatus = Literal["queued", "running", "completed", "failed", "cancelled"]
DeliveryStatus = Literal[
    "pending",
    "speaking",
    "spoken",
    "partially_played",
    "retained_in_console",
    "suppressed",
]


def report_intros_for(label: str) -> tuple[str, str]:
    return f"小蝸任務 {label} 回報", f"Task {label} report"


@dataclass(slots=True)
class TaskRecord:
    conversation_id: str
    task_id: str
    description: str
    provider_call_id: str | None = None
    adapter: str = "agy"
    model: str | None = None
    effort: str | None = None
    exec_status: TaskExecStatus = "queued"
    delivery_status: DeliveryStatus = "pending"
    result_text: str | None = None
    error_text: str | None = None
    side_effect_note: str | None = None
    needs_fresh_context_delivery: bool = False
    report_retried: bool = False
    report_start_sample: int | None = None
    report_end_sample: int | None = None
    played_samples: int = 0
    created_at: float = 0.0
    updated_at: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    tool_name: Literal["delegate_task", "consult_snail"] = "delegate_task"
    caller_role: CallerRole = "owner"
    waiting_hint_sent: bool = False
    consult_deferred: bool = False

    announce_on_wake: bool = False
    inline_answer: bool = False
    timing_turn: int | None = None

    @property
    def report_intros(self) -> tuple[str, str]:
        return report_intros_for(self.task_id.removeprefix("t-"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "task_id": self.task_id,
            "tool": self.tool_name,
            "consult_deferred": self.consult_deferred,
            "description": self.description,
            "provider_call_id": self.provider_call_id,
            "adapter": self.adapter,
            "model": self.model,
            "effort": self.effort,
            "exec_status": self.exec_status,
            "delivery_status": self.delivery_status,
            "result_text": self.result_text,
            "error_text": self.error_text,
            "side_effect_note": self.side_effect_note,
            "needs_fresh_context_delivery": self.needs_fresh_context_delivery,
            "played_samples": self.played_samples,
        }


class TaskLedger:
    """Tracks background jobs keyed by ``(conversation_id, task_id)``."""

    def __init__(self) -> None:
        self._tasks: dict[tuple[str, str], TaskRecord] = {}
        self._by_call_id: dict[tuple[str, str], tuple[str, str]] = {}

    def register(self, record: TaskRecord) -> TaskRecord:
        key = (record.conversation_id, record.task_id)
        self._tasks[key] = record
        if record.provider_call_id is not None:
            self._by_call_id[(record.conversation_id, record.provider_call_id)] = key
        return record

    def get(self, conversation_id: str, task_id: str) -> TaskRecord | None:
        return self._tasks.get((conversation_id, task_id))

    def get_by_call_id(self, conversation_id: str, provider_call_id: str) -> TaskRecord | None:
        key = self._by_call_id.get((conversation_id, provider_call_id))
        return self._tasks.get(key) if key is not None else None

    def list_for_conversation(self, conversation_id: str) -> list[TaskRecord]:
        return [r for (cid, _), r in self._tasks.items() if cid == conversation_id]

    def mark_running(self, conversation_id: str, task_id: str, now: float) -> TaskRecord:
        record = self._require(conversation_id, task_id)
        record.exec_status = "running"
        record.updated_at = now
        return record

    def mark_completed(
        self,
        conversation_id: str,
        task_id: str,
        result_text: str,
        now: float,
    ) -> TaskRecord:
        record = self._require(conversation_id, task_id)
        if record.exec_status == "cancelled":
            # Suppress late results from a cancelled task.
            record.delivery_status = "suppressed"
            record.updated_at = now
            return record
        record.exec_status = "completed"
        record.result_text = result_text
        record.updated_at = now
        return record

    def mark_failed(
        self,
        conversation_id: str,
        task_id: str,
        error_text: str,
        now: float,
    ) -> TaskRecord:
        record = self._require(conversation_id, task_id)
        if record.exec_status == "cancelled":
            record.delivery_status = "suppressed"
            record.updated_at = now
            return record
        record.exec_status = "failed"
        record.error_text = error_text
        record.updated_at = now
        return record

    def mark_cancelled(
        self,
        conversation_id: str,
        task_id: str,
        now: float,
        *,
        side_effect_note: str | None = None,
    ) -> TaskRecord:
        record = self._require(conversation_id, task_id)
        record.exec_status = "cancelled"
        record.delivery_status = "suppressed"
        if side_effect_note:
            record.side_effect_note = side_effect_note
        record.updated_at = now
        return record

    def pending_deliveries(self, conversation_id: str) -> list[TaskRecord]:
        return [
            r
            for r in self.list_for_conversation(conversation_id)
            if r.exec_status in ("completed", "failed") and r.delivery_status == "pending"
        ]

    def retained_deliveries(self, conversation_id: str) -> list[TaskRecord]:
        return [
            r
            for r in self.list_for_conversation(conversation_id)
            if r.exec_status in ("completed", "failed")
            and r.delivery_status == "retained_in_console"
        ]

    def detach_call_id(self, conversation_id: str, task_id: str, now: float) -> None:
        """Detach a consumed provider_call_id so retries use fresh context."""
        record = self.get(conversation_id, task_id)
        if record is None or record.provider_call_id is None:
            return
        self._by_call_id.pop((conversation_id, record.provider_call_id), None)
        record.provider_call_id = None
        record.needs_fresh_context_delivery = True
        record.updated_at = now

    def reconcile_reconnect(
        self,
        conversation_id: str,
        surviving_call_ids: set[str],
        now: float,
    ) -> list[TaskRecord]:
        """Reconcile ledger entries after a Live provider reconnect.

        Any non-cancelled task whose ``provider_call_id`` is no longer recognized by
        the resumed Live session is marked for fresh-context delivery instead of
        re-sending an orphaned ``FunctionResponse`` or re-dispatching the job.
        """
        reconciled: list[TaskRecord] = []
        for record in self.list_for_conversation(conversation_id):
            if record.exec_status == "cancelled" or record.delivery_status in (
                "spoken",
                "suppressed",
            ):
                continue
            if (
                record.provider_call_id is not None
                and record.provider_call_id not in surviving_call_ids
            ):
                self._by_call_id.pop((conversation_id, record.provider_call_id), None)
                record.needs_fresh_context_delivery = True
                record.provider_call_id = None
                record.updated_at = now
                reconciled.append(record)
        return reconciled

    def _require(self, conversation_id: str, task_id: str) -> TaskRecord:
        record = self.get(conversation_id, task_id)
        if record is None:
            raise KeyError(f"Unknown task ({conversation_id}, {task_id})")
        return record
