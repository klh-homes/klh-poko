"""Validated room-arbitration settings and their state-volume overrides."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from klh_poko.audio.protocol import FRAME_DURATION_MS


class ArbitrationSettings(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", allow_inf_nan=False)

    window_ms: int = Field(default=180, ge=0, le=1000)
    # Keep at least half of the 32 frames in each comparison.
    max_lag_ms: int = Field(default=160, ge=0, le=320, multiple_of=FRAME_DURATION_MS)
    min_correlation: float = Field(default=0.94, ge=0.5, le=1)
    required_bands: int = Field(default=3, ge=1, le=4)
    min_variation_db: float = Field(default=3, ge=0.1, le=32)


class CalibrationStore:
    def __init__(self, state_dir: Path, window_ms: int) -> None:
        self.path = state_dir / "room-arbitration.json"
        self.defaults = ArbitrationSettings(window_ms=window_ms)

    def load(self) -> ArbitrationSettings:
        try:
            saved = ArbitrationSettings.model_validate_json(self.path.read_bytes())
        except FileNotFoundError:
            return self.defaults
        except ValidationError:
            logging.getLogger(__name__).warning(
                "Invalid room arbitration overrides; using defaults"
            )
            return self.defaults
        return ArbitrationSettings(
            **(self.defaults.model_dump() | saved.model_dump(exclude_unset=True))
        )

    def save(self, settings: ArbitrationSettings) -> None:
        overrides = {
            key
            for key, value in settings.model_dump().items()
            if getattr(self.defaults, key) != value
        }
        if not overrides:
            self.path.unlink(missing_ok=True)
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        pending = NamedTemporaryFile(dir=self.path.parent, delete=False)
        temp_path = Path(pending.name)
        try:
            with pending:
                pending.write(settings.model_dump_json(include=overrides).encode())
                pending.flush()
                os.fsync(pending.fileno())
            temp_path.replace(self.path)
        finally:
            temp_path.unlink(missing_ok=True)
