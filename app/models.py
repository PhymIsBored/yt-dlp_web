from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

MediaMode = Literal["video", "audio"]
VideoContainer = Literal["best", "mp4", "mkv", "webm"]
AudioFormat = Literal["mp3", "m4a", "opus"]
TranscodePreset = Literal["none", "balanced", "compact"]
JobStatus = Literal[
    "queued",
    "starting",
    "downloading",
    "recording",
    "processing",
    "transcoding",
    "ready",
    "downloaded",
    "cancelled",
    "failed",
]


def _coerce_optional_duration(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if math.isfinite(f) and f > 0 else None
    return None


def _coerce_optional_index(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        idx = int(value)  # type: ignore[arg-type]
        return idx if idx >= 0 else None
    except (TypeError, ValueError):
        return None


class ProbeRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=4096)
    force_single: bool = False


class PlaylistEntryInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    url: str = Field(..., min_length=1, max_length=4096)
    title: str | None = Field(default=None, max_length=500)
    thumbnail: str | None = Field(default=None, max_length=2048)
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


class CreateDownloadRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=4096)
    mode: MediaMode = "video"
    resolution: str = Field(default="best", max_length=16)  # "best" or numeric height like "1080", "720"
    video_container: VideoContainer = "best"
    audio_format: AudioFormat = "opus"
    transcode_preset: TranscodePreset = "none"
    # Optional clip / partial download
    clip_start: str | None = Field(default=None, max_length=32)
    clip_end: str | None = Field(default=None, max_length=32)
    exact_cut: bool = False
    # Livestream options
    is_live: bool = False
    live_from_start: bool = False
    max_duration_seconds: int | None = Field(default=None, ge=10)
    # Playlist options
    download_playlist: bool = False
    playlist_title: str | None = Field(default=None, max_length=300)
    playlist_entries: list[PlaylistEntryInput] | None = Field(default=None, max_length=250)
    # Optional pre-probed metadata to show immediately in queue
    title: str | None = Field(default=None, max_length=500)
    thumbnail: str | None = Field(default=None, max_length=2048)
    duration: float | None = None

    @field_validator("duration", mode="before")
    @classmethod
    def _validate_duration(cls, v: object) -> float | None:
        return _coerce_optional_duration(v)


class TranscodeRequest(BaseModel):
    preset: Literal["balanced", "compact"]


class ClipJobRequest(BaseModel):
    clip_start: str | None = Field(default=None, max_length=32)
    clip_end: str | None = Field(default=None, max_length=32)
    exact_cut: bool = False
    source_variant: Literal["current", "original"] = "current"


class UpdateSettingsRequest(BaseModel):
    ytdlp_channel: Literal["stable", "nightly"]


class CookieToggleRequest(BaseModel):
    enabled: bool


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
        res = "Best" if self.resolution == "best" else f"{self.resolution}p"
        if self.transcoded_preset:
            preset_name = "HEVC Balanced" if self.transcoded_preset == "balanced" else "HEVC Compact"
            return f"Video · {preset_name}"
        container = "Auto" if self.video_container == "best" else self.video_container.upper()
        label = f"Video · {res} · {container}"
        if self.transcode_preset != "none" and self.status not in {"ready", "downloaded"}:
            p = "HEVC Balanced" if self.transcode_preset == "balanced" else "HEVC Compact"
            label += f" → {p}"
        return label

    def to_dict(self) -> dict:
        has_original = bool(
            self.original_filename
            and self.filename
            and self.original_filename != self.filename
        )
        return {
            "id": self.id,
            "url": self.url,
            "site_key": self.site_key,
            "mode": self.mode,
            "resolution": self.resolution,
            "video_container": self.video_container,
            "audio_format": self.audio_format,
            "transcode_preset": self.transcode_preset,
            "transcoded_preset": self.transcoded_preset,
            "clip_start": self.clip_start,
            "clip_end": self.clip_end,
            "exact_cut": self.exact_cut,
            "is_live": self.is_live,
            "live_from_start": self.live_from_start,
            "max_duration_seconds": self.max_duration_seconds,
            "playlist_group_id": self.playlist_group_id,
            "playlist_title": self.playlist_title,
            "playlist_index": self.playlist_index,
            "status": self.status,
            "status_detail": self.status_detail,
            "title": self.title or self.url,
            "thumbnail": self.thumbnail,
            "thumbnail_proxy": self.thumbnail_proxy,
            "duration": self.duration,
            "source_duration": self.source_duration,
            "from_live": self.from_live,
            "progress": self.progress,
            "downloaded_bytes": self.downloaded_bytes,
            "total_bytes": self.total_bytes,
            "full_video_bytes": self.full_video_bytes,
            "speed": self.speed,
            "eta": self.eta,
            "elapsed_recording": self.elapsed_recording,
            "filename": self.filename,
            "original_filename": self.original_filename,
            "has_original": has_original,
            "final_size": self.final_size,
            "original_size": self.original_size,
            "transcode_speed": self.transcode_speed,
            "format_label": self.format_label(),
            "resumable": self.resumable,
            "error": self.error,
            "error_details": self.error_details,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "completed_at": self.completed_at,
        }


@dataclass
class PlaylistGroup:
    id: str
    session_id: str
    title: str
    url: str
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "url": self.url,
            "created_at": self.created_at,
        }
