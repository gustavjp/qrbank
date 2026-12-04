from __future__ import annotations

import uuid

from sqlalchemy import LargeBinary, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class ClassroomScanSound(Base):
    __tablename__ = "classroom_scan_sounds"

    classroom_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    cue: Mapped[str] = mapped_column(Text, primary_key=True)
    wav_bytes: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


class ClassroomScanSoundPreset(Base):
    """An explicit built-in selection that leaves any saved upload intact."""

    __tablename__ = "classroom_scan_sound_presets"

    classroom_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    cue: Mapped[str] = mapped_column(Text, primary_key=True)
    preset: Mapped[str] = mapped_column(Text, nullable=False)
