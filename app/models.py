from __future__ import annotations

import time
from dataclasses import dataclass, field, fields
from typing import Literal

from pydantic import BaseModel, Field

MediaMode = Literal["video", "audio"]
VideoContainer = Literal["best", "mp4", "mkv", "webm"]
AudioFormat = Literal["mp3", "m4a", "opus"]
TranscodePreset = Literal["none", "balanced", "compact"]
JobStatus = Literal[
    "queued", "starting", "downloading", "recording", "processing",
    "transcoding", "ready", "downloaded", "cancelled", "failed",
]

ACTIVE_JOB_STATUSES = frozenset({"queued", "starting", "downloading", "recording", "processing", "transcoding"})
DONE_JOB_STATUSES = frozenset({"ready", "downloaded"})
_PRESET_LABELS = {"balanced": "HEVC Balanced", "compact": "HEVC Compact"}
_INTERNAL_JOB_FIELDS = frozenset({
    "session_id", "parent_job_id", "transcode_requested_post", "pre_transcode_status", "active_transfers",
})


class ProbeRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=4096)
    force_single: bool = False


class CreateDownloadRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=4096)
    mode: MediaMode = "video"
    resolution: str = Field(default="best", max_length=16)  # "best" or numeric height like "1080", "720"
    video_container: VideoContainer = "best"
    audio_format: AudioFormat = "opus"
    transcode_preset: TranscodePreset = "none"
    clip_start: str | None = Field(default=None, max_length=32)
    clip_end: str | None = Field(default=None, max_length=32)
    exact_cut: bool = False
    is_live: bool = False
    live_from_start: bool = False
    max_duration_seconds: int | None = Field(default=None, ge=10)
    download_playlist: bool = False
    playlist_title: str | None = Field(default=None, max_length=300)
    playlist_entries: list[dict] | None = Field(default=None, max_length=250)
    title: str | None = Field(default=None, max_length=500)
    thumbnail: str | None = Field(default=None, max_length=2048)
    duration: float | None = None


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
        container = "Auto" if self.video_container == "best" else self.video_container.upper()
        suffix = (
            f" → {_PRESET_LABELS.get(self.transcode_preset, 'HEVC Compact')}"
            if self.transcode_preset != "none" and self.status not in DONE_JOB_STATUSES else ""
        )
        return f"Video · {res} · {container}{suffix}"

    def to_dict(self) -> dict:
        data = {f.name: getattr(self, f.name) for f in fields(self) if f.name not in _INTERNAL_JOB_FIELDS}
        has_original = bool(self.original_filename and self.filename and self.original_filename != self.filename)
        data.update(title=self.title or self.url, has_original=has_original, format_label=self.format_label())
        return data


@dataclass
class PlaylistGroup:
    id: str
    session_id: str
    title: str
    url: str
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {"id": self.id, "title": self.title, "url": self.url, "created_at": self.created_at}
