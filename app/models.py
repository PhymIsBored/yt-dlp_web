from __future__ import annotations

import math
import time
from dataclasses import dataclass, field, fields
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

MediaMode = Literal["video", "audio"]
VideoContainer = Literal["best", "mp4", "mkv", "webm"]
AudioFormat = Literal["mp3", "m4a", "opus"]
TranscodePreset = Literal["none", "balanced", "compact"]
JobStatus = Literal[
    "queued", "starting", "downloading", "recording", "processing",
    "transcoding", "ready", "downloaded", "cancelled", "failed",
]
ACTIVE_JOB_STATUSES = frozenset("queued starting downloading recording processing transcoding".split())
DONE_JOB_STATUSES = frozenset({"ready", "downloaded"})
_PRESET_LABELS = {"balanced": "HEVC Balanced", "compact": "HEVC Compact"}
_INTERNAL_JOB_FIELDS = frozenset({
    "session_id", "parent_job_id", "transcode_requested_post", "pre_transcode_status", "active_transfers",
})
_UrlStr = Annotated[str, Field(min_length=1, max_length=4096)]
_Opt32 = Annotated[str, Field(max_length=32)] | None


def _coerce_optional_duration(value: object) -> float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if math.isfinite(f) and f > 0 else None


def _coerce_optional_index(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        idx = int(value)  # type: ignore[arg-type]
        return idx if idx >= 0 else None
    except (TypeError, ValueError):
        return None


class ProbeRequest(BaseModel):
    url: _UrlStr
    force_single: bool = False


class PlaylistEntryInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    url: _UrlStr
    title: Annotated[str, Field(max_length=500)] | None = None
    thumbnail: Annotated[str, Field(max_length=2048)] | None = None
    duration: float | None = None
    index: int | None = None

    @field_validator("duration", mode="before")
    @classmethod
    def _validate_duration(cls, v: object) -> float | None:
        return _coerce_optional_duration(v)

    @field_validator("index", mode="before")
    @classmethod
    def _validate_index(cls, v: object) -> int | None:
        return _coerce_optional_index(v)


class TranscodeRequest(BaseModel):
    preset: Literal["balanced", "compact"]


class UpdateSettingsRequest(BaseModel):
    ytdlp_channel: Literal["stable", "nightly"]


class CookieToggleRequest(BaseModel):
    enabled: bool


class ClipJobRequest(BaseModel):
    clip_start: _Opt32 = None
    clip_end: _Opt32 = None
    exact_cut: bool = False
    source_variant: Literal["current", "original"] = "current"


class CreateDownloadRequest(BaseModel):
    url: _UrlStr
    mode: MediaMode = "video"
    resolution: Annotated[str, Field(max_length=16)] = "best"
    video_container: VideoContainer = "best"
    audio_format: AudioFormat = "opus"
    transcode_preset: TranscodePreset = "none"
    clip_start: _Opt32 = None
    clip_end: _Opt32 = None
    exact_cut: bool = False
    is_live: bool = False
    live_from_start: bool = False
    max_duration_seconds: Annotated[int, Field(ge=10)] | None = None
    download_playlist: bool = False
    playlist_title: Annotated[str, Field(max_length=300)] | None = None
    playlist_entries: Annotated[list[PlaylistEntryInput], Field(max_length=250)] | None = None
    title: Annotated[str, Field(max_length=500)] | None = None
    thumbnail: Annotated[str, Field(max_length=2048)] | None = None
    duration: float | None = None

    @field_validator("duration", mode="before")
    @classmethod
    def _validate_duration(cls, v: object) -> float | None:
        return _coerce_optional_duration(v)


@dataclass
class DownloadJob:
    id: str
    session_id: str
    url: str
    site_key: str
    mode: MediaMode = "video"
    resolution: str = "best"
    video_container: VideoContainer = "best"
    audio_format: AudioFormat = "opus"
    transcode_preset: TranscodePreset = "none"
    clip_start: float | None = None
    clip_end: float | None = None
    exact_cut: bool = False
    is_live: bool = False
    live_from_start: bool = False
    max_duration_seconds: int | None = None
    playlist_group_id: str | None = None
    playlist_title: str | None = None
    playlist_index: int | None = None
    status: JobStatus = "queued"
    status_detail: str | None = None
    title: str | None = None
    thumbnail: str | None = None
    thumbnail_proxy: str | None = None
    duration: float | None = None
    source_duration: float | None = None
    from_live: bool = False
    parent_job_id: str | None = None
    progress: float | None = None
    downloaded_bytes: int = 0
    total_bytes: int | None = None
    full_video_bytes: int | None = None
    speed: float | None = None
    eta: float | None = None
    elapsed_recording: float | None = None
    filename: str | None = None
    original_filename: str | None = None
    final_size: int | None = None
    original_size: int | None = None
    transcoded_preset: str | None = None
    transcode_speed: str | None = None
    transcode_requested_post: bool = False
    pre_transcode_status: JobStatus = "ready"
    resumable: bool = False
    error: str | None = None
    error_details: str | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    completed_at: float | None = None
    active_transfers: int = 0

    def format_label(self) -> str:
        if self.mode == "audio":
            return f"Audio · {self.audio_format.upper()}"
        if self.transcoded_preset:
            return f"Video · {_PRESET_LABELS.get(self.transcoded_preset, 'HEVC Compact')}"
        res = "Best" if self.resolution == "best" else f"{self.resolution}p"
        fmt = "Auto" if self.video_container == "best" else self.video_container.upper()
        pending = self.transcode_preset != "none" and self.status not in DONE_JOB_STATUSES
        suffix = f" → {_PRESET_LABELS.get(self.transcode_preset, 'HEVC Compact')}" if pending else ""
        return f"Video · {res} · {fmt}{suffix}"

    def to_dict(self) -> dict:
        data = {f.name: getattr(self, f.name) for f in fields(self) if f.name not in _INTERNAL_JOB_FIELDS}
        has_orig = bool(self.original_filename and self.filename and self.original_filename != self.filename)
        return {**data, "title": self.title or self.url, "has_original": has_orig, "format_label": self.format_label()}


@dataclass
class PlaylistGroup:
    id: str
    session_id: str
    title: str
    url: str
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {"id": self.id, "title": self.title, "url": self.url, "created_at": self.created_at}
