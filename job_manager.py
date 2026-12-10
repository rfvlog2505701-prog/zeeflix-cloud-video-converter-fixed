"""
job_manager.py - Asynchronous background job system for video conversion.

Responsibilities:
- Accept a job and return immediately with a job ID (client doesn't block).
- Run conversions with bounded concurrency so one user can't exhaust resources.
- Generate a multi-resolution ladder (360p..1080p, capped to source) and
  make each rendition's link available the moment THAT rendition finishes
  uploading — never waiting for the rest of the ladder.
- Generate subtitles (original language + English by default, extra
  languages opt-in) via local CPU speech-to-text, each appearing as soon
  as it's ready.
- Track real progress/stage per job and expose it via polling + SSE.
- Support cancellation (terminates the underlying FFmpeg process safely).
- Clean up temporary files and expire old jobs.
"""
import asyncio
import logging
import secrets
import shutil
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional

import ffmpeg_service
import droplink_service
import subtitle_service
from config import settings

logger = logging.getLogger("zeeflix.jobs")


class JobStatus(str, Enum):
    QUEUED = "queued"
    VALIDATING = "validating"
    PROCESSING = "processing"
    PACKAGING = "packaging"
    UPLOADING = "uploading"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class Job:
    job_id: str
    input_path: Path
    original_filename: str
    quality_profile: str
    video_codec: str
    audio_codec: str
    watermark_enabled: bool = True
    watermark_position: str = "bottom_right"
    multi_resolution_enabled: bool = True
    subtitles_enabled: bool = True
    subtitle_extra_languages: list = field(default_factory=list)

    status: JobStatus = JobStatus.QUEUED
    stage: str = "queued"
    progress: float = 0.0
    message: str = "Job queued"
    error: Optional[str] = None

    # Grow progressively as each piece finishes — clients should read these
    # at any time, not just once the job reaches "completed".
    renditions: list = field(default_factory=list)   # [{resolution,type,url,...}]
    subtitles: list = field(default_factory=list)     # [{language,url,...}]

    # Private token -> local file metadata for temporary Space-hosted downloads.
    # Tokens are not returned separately; they are embedded in the download URL.
    local_downloads: dict = field(default_factory=dict, repr=False)

    result: Optional[dict] = None  # final summary, set once fully completed

    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    subscribers: list = field(default_factory=list)  # asyncio.Queue list for SSE

    def public_dict(self) -> dict:
        return {
            "success": True,
            "job_id": self.job_id,
            "status": self.status.value,
            "stage": self.stage,
            "progress": round(self.progress, 1),
            "message": self.message,
            "renditions": list(self.renditions),
            "subtitles": list(self.subtitles),
        }

    def touch(self):
        self.updated_at = time.time()

    async def notify(self):
        payload = self.public_dict()
        for q in list(self.subscribers):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass


class JobManager:
    def __init__(self):
        self.jobs: dict[str, Job] = {}
        self._semaphore = asyncio.Semaphore(settings.MAX_CONCURRENT_JOBS)
        self._queue_count = 0
        self._lock = asyncio.Lock()

    async def create_job(self, input_path: Path, original_filename: str,
                          quality_profile: str, video_codec: str, audio_codec: str,
                          watermark_enabled: bool = True,
                          watermark_position: str = "bottom_right",
                          multi_resolution_enabled: bool = True,
                          subtitles_enabled: bool = True,
                          subtitle_extra_languages: Optional[list] = None) -> Job:
        async with self._lock:
            if self._queue_count >= settings.JOB_QUEUE_MAX:
                raise RuntimeError("Job queue is full, please try again shortly")
            self._queue_count += 1

        from security import generate_job_id
        job = Job(
            job_id=generate_job_id(),
            input_path=input_path,
            original_filename=original_filename,
            quality_profile=quality_profile,
            video_codec=video_codec,
            audio_codec=audio_codec,
            watermark_enabled=watermark_enabled,
            watermark_position=watermark_position,
            multi_resolution_enabled=multi_resolution_enabled,
            subtitles_enabled=subtitles_enabled,
            subtitle_extra_languages=subtitle_extra_languages or [],
        )
        self.jobs[job.job_id] = job
        asyncio.create_task(self._run_job(job))
        return job

    def get_job(self, job_id: str) -> Optional[Job]:
        return self.jobs.get(job_id)

    def cancel_job(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if job is None:
            return False
        if job.status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED):
            return False
        job.cancel_event.set()
        return True

    def subscribe(self, job_id: str) -> Optional[asyncio.Queue]:
        job = self.jobs.get(job_id)
        if job is None:
            return None
        q = asyncio.Queue(maxsize=50)
        job.subscribers.append(q)
        return q

    def unsubscribe(self, job_id: str, q: asyncio.Queue):
        job = self.jobs.get(job_id)
        if job and q in job.subscribers:
            job.subscribers.remove(q)

    async def _set(self, job: Job, status: Optional[JobStatus] = None,
                    stage: Optional[str] = None, progress: Optional[float] = None,
                    message: Optional[str] = None):
        if status is not None:
            job.status = status
        if stage is not None:
            job.stage = stage
        if progress is not None:
            job.progress = progress
        if message is not None:
            job.message = message
        job.touch()
        await job.notify()

    async def _add_rendition(self, job: Job, rendition: dict):
        job.renditions.append(rendition)
        job.touch()
        await job.notify()

    async def _add_subtitle(self, job: Job, subtitle: dict):
        job.subtitles.append(subtitle)
        job.touch()
        await job.notify()

    def _register_local_download(
        self,
        job: Job,
        path: Path,
        download_name: str,
        media_type: str,
    ) -> str:
        """Register a temporary Space file and return its unguessable URL."""
        file_path = Path(path).resolve()
        temp_root = Path(settings.TEMP_DIR).resolve()

        if not file_path.is_file():
            raise RuntimeError(
                f"Cannot create temporary download: file is missing ({file_path.name})."
            )

        # Only files created inside this converter's temporary directory may
        # be exposed through the download endpoint.
        if not file_path.is_relative_to(temp_root):
            raise RuntimeError(
                "Refusing to expose a file outside the converter temporary directory."
            )

        token = secrets.token_urlsafe(32)
        safe_name = Path(download_name).name or f"zeeflix_{job.job_id}.bin"

        job.local_downloads[token] = {
            "path": str(file_path),
            "filename": safe_name,
            "media_type": media_type,
            "expires_at": int(time.time() + settings.JOB_TTL_SECONDS),
        }
        job.touch()

        return f"/api/v1/downloads/{job.job_id}/{token}"

    async def _upload_or_space_fallback(
        self,
        job: Job,
        path: Path,
        download_name: str,
        media_type: str,
    ) -> tuple[str, str]:
        """Try DropLink first; retain and serve the local file if it fails."""
        try:
            url = await droplink_service.upload_file(path)
            return url, "droplink"
        except Exception as exc:  # DropLink is an optional delivery target.
            logger.warning(
                "DropLink upload failed for job %s (%s, %s). "
                "Falling back to temporary Space storage.",
                job.job_id,
                Path(path).name,
                type(exc).__name__,
            )
            local_url = self._register_local_download(
                job, path, download_name, media_type
            )
            return local_url, "space_temp"

    @staticmethod
    def _directory_has_retained_download(job: Job, directory: Path) -> bool:
        """Return True when a local download still depends on this directory."""
        try:
            base = directory.resolve()
        except OSError:
            return False

        for record in job.local_downloads.values():
            try:
                retained_path = Path(record["path"]).resolve()
                if retained_path.is_relative_to(base):
                    return True
            except (KeyError, OSError, ValueError):
                continue
        return False

    async def _run_job(self, job: Job):
        job_dir = Path(settings.TEMP_DIR) / "outputs" / job.job_id
        seg_dir = Path(settings.TEMP_DIR) / "segments" / job.job_id
        sub_dir = Path(settings.TEMP_DIR) / "subtitles" / job.job_id
        try:
            async with self._semaphore:
                await self._set(job, JobStatus.VALIDATING, "validating", 1, "Analyzing input video...")
                if job.cancel_event.is_set():
                    raise ffmpeg_service.ConversionError("Job was cancelled")

                info = await ffmpeg_service.probe_file(job.input_path)
                if not info.has_video and not info.has_audio:
                    raise ffmpeg_service.ProbeError("No usable streams found in file")

                job_dir.mkdir(parents=True, exist_ok=True)

                # Kick off subtitle generation concurrently with video
                # renditions — it's CPU-bound on a thread, independent of
                # FFmpeg encoding, and should surface links as soon as ready
                # rather than waiting for all video renditions.
                subtitle_task = None
                if job.subtitles_enabled and info.has_audio:
                    subtitle_task = asyncio.create_task(self._run_subtitles(job, sub_dir))

                # ---- Build the resolution ladder ----
                if job.multi_resolution_enabled:
                    ladder = ffmpeg_service.select_resolution_ladder(info.height)
                else:
                    ladder = [{"label": "source", "height": info.height, "preset": None, "crf_offset": 0}]

                total_renditions = len(ladder)
                await self._set(job, JobStatus.PROCESSING, "preparing", 3,
                                 f"Preparing {total_renditions} rendition(s)...")

                for idx, rung in enumerate(ladder):
                    if job.cancel_event.is_set():
                        raise ffmpeg_service.ConversionError("Job was cancelled")

                    label = rung["label"]
                    output_path = job_dir / f"output_{label}.mp4"

                    band_start = 3 + (idx / total_renditions) * 80
                    band_end = 3 + ((idx + 1) / total_renditions) * 80

                    def on_progress(pct: float, stage: str, _band_start=band_start, _band_end=band_end, _label=label):
                        overall = _band_start + (pct / 100.0) * (_band_end - _band_start)
                        asyncio.create_task(self._set(
                            job, JobStatus.PROCESSING, "video_encoding", overall,
                            f"Encoding {_label}... {pct:.0f}%"
                        ))

                    await ffmpeg_service.convert_video(
                        job.input_path, output_path, info,
                        quality_profile=job.quality_profile,
                        video_codec=job.video_codec,
                        audio_codec=job.audio_codec,
                        watermark_enabled=job.watermark_enabled,
                        watermark_position=job.watermark_position,
                        target_height=rung["height"] if job.multi_resolution_enabled else None,
                        preset_override=rung.get("preset"),
                        crf_offset=rung.get("crf_offset", 0),
                        on_progress=on_progress,
                        cancel_event=job.cancel_event,
                    )

                    if job.cancel_event.is_set():
                        raise ffmpeg_service.ConversionError("Job was cancelled")

                    output_size_mb = output_path.stat().st_size / (1024 * 1024)
                    rung_probe = await ffmpeg_service.probe_file(output_path)

                    await self._set(job, JobStatus.UPLOADING, "uploading", band_end,
                                     f"Uploading {label}...")

                    output_size_bytes = output_path.stat().st_size
                    download_name = f"ZeeFlix_{label}_{job.job_id[:8]}.mp4"
                    keep_local_output = False

                    if output_size_mb <= settings.OUTPUT_TARGET_SIZE_MB:
                        output_url, storage = await self._upload_or_space_fallback(
                            job,
                            output_path,
                            download_name,
                            "video/mp4",
                        )
                        keep_local_output = storage == "space_temp"
                        rendition = {
                            "resolution": label,
                            "type": "mp4",
                            "url": output_url,
                            "storage": storage,
                            "temporary": keep_local_output,
                            "expires_in_seconds": settings.JOB_TTL_SECONDS if keep_local_output else None,
                            "video_codec": job.video_codec,
                            "audio_codec": job.audio_codec,
                            "size_bytes": output_size_bytes,
                            "duration_seconds": round(rung_probe.duration_seconds, 2),
                            "width": rung_probe.width,
                            "height": rung_probe.height,
                        }
                    else:
                        rung_seg_dir = seg_dir / label
                        files = await ffmpeg_service.build_hls_segments(
                            output_path, rung_seg_dir, settings.OUTPUT_TARGET_SIZE_MB
                        )
                        playlist_path = rung_seg_dir / "playlist.m3u8"
                        segment_paths = [p for p in files if p.suffix == ".ts"]

                        try:
                            playlist_url = await droplink_service.upload_hls_package(
                                segment_paths, playlist_path
                            )
                            rendition = {
                                "resolution": label,
                                "type": "hls",
                                "url": playlist_url,
                                "storage": "droplink",
                                "temporary": False,
                                "video_codec": job.video_codec,
                                "audio_codec": job.audio_codec,
                                "size_bytes": output_size_bytes,
                                "duration_seconds": round(rung_probe.duration_seconds, 2),
                                "width": rung_probe.width,
                                "height": rung_probe.height,
                                "segment_count": len(segment_paths),
                            }
                        except Exception as exc:  # DropLink delivery failed; use the original MP4.
                            logger.warning(
                                "DropLink HLS upload failed for job %s (%s, %s). "
                                "Falling back to the original MP4 on Space storage.",
                                job.job_id,
                                label,
                                type(exc).__name__,
                            )
                            local_url = self._register_local_download(
                                job,
                                output_path,
                                download_name,
                                "video/mp4",
                            )
                            keep_local_output = True
                            rendition = {
                                "resolution": label,
                                "type": "mp4",
                                "url": local_url,
                                "storage": "space_temp",
                                "temporary": True,
                                "fallback_from": "hls",
                                "expires_in_seconds": settings.JOB_TTL_SECONDS,
                                "video_codec": job.video_codec,
                                "audio_codec": job.audio_codec,
                                "size_bytes": output_size_bytes,
                                "duration_seconds": round(rung_probe.duration_seconds, 2),
                                "width": rung_probe.width,
                                "height": rung_probe.height,
                                "message": "DropLink was unavailable; serving the original MP4 from temporary Space storage.",
                            }
                        finally:
                            # HLS segments are only needed for DropLink. The
                            # fallback uses the original MP4, so segments can go.
                            shutil.rmtree(rung_seg_dir, ignore_errors=True)

                    # Publish each rendition as soon as its delivery URL exists.
                    await self._add_rendition(job, rendition)
                    if not keep_local_output:
                        output_path.unlink(missing_ok=True)

                if subtitle_task is not None:
                    await subtitle_task

                if not job.renditions:
                    raise ffmpeg_service.ConversionError("No renditions were produced")

                job.result = {
                    "renditions": job.renditions,
                    "subtitles": job.subtitles,
                    "primary": job.renditions[-1],  # highest resolution produced
                }
                await self._set(job, JobStatus.COMPLETED, "completed", 100, "Conversion complete")

        except ffmpeg_service.ConversionError as exc:
            if job.cancel_event.is_set():
                await self._set(job, JobStatus.CANCELLED, "cancelled", job.progress, "Job cancelled")
            else:
                job.error = str(exc)
                await self._set(job, JobStatus.FAILED, "failed", job.progress, "Conversion failed")
        except (ffmpeg_service.ProbeError, droplink_service.DropLinkError,
                subtitle_service.SubtitleError) as exc:
            job.error = str(exc)
            await self._set(job, JobStatus.FAILED, "failed", job.progress, str(exc))
        except Exception:  # noqa: BLE001 - top-level job safety net
            logger.exception("Unhandled job error")
            job.error = "Internal server error during conversion"
            await self._set(job, JobStatus.FAILED, "failed", job.progress, "Internal server error")
        finally:
            async with self._lock:
                self._queue_count = max(0, self._queue_count - 1)
            self._cleanup_job_files(job, job_dir, seg_dir, sub_dir)

    async def _run_subtitles(self, job: Job, sub_dir: Path):
        """
        Generates original + English SRT (always-on default), uploads each
        as soon as it's ready, then any opted-in extra languages.
        """
        try:
            default_subs = await subtitle_service.generate_default_subtitles(job.input_path, sub_dir)

            orig = default_subs.get("original")
            if orig:
                filename = f"ZeeFlix_subtitle_original_{job.job_id[:8]}.srt"
                url, storage = await self._upload_or_space_fallback(
                    job, orig["path"], filename, "application/x-subrip"
                )
                await self._add_subtitle(job, {
                    "language": orig["language"],
                    "type": "original",
                    "url": url,
                    "storage": storage,
                    "temporary": storage == "space_temp",
                    "expires_in_seconds": settings.JOB_TTL_SECONDS if storage == "space_temp" else None,
                })

            en = default_subs.get("en")
            en_text = None
            if en:
                en_text = en["text"]
                filename = f"ZeeFlix_subtitle_en_{job.job_id[:8]}.srt"
                url, storage = await self._upload_or_space_fallback(
                    job, en["path"], filename, "application/x-subrip"
                )
                await self._add_subtitle(job, {
                    "language": "en",
                    "type": "translation",
                    "url": url,
                    "storage": storage,
                    "temporary": storage == "space_temp",
                    "expires_in_seconds": settings.JOB_TTL_SECONDS if storage == "space_temp" else None,
                })

            for lang in job.subtitle_extra_languages:
                if job.cancel_event.is_set():
                    break
                try:
                    out_path = await subtitle_service.translate_srt_to_language(en_text or "", lang, sub_dir)
                    filename = f"ZeeFlix_subtitle_{lang}_{job.job_id[:8]}.srt"
                    url, storage = await self._upload_or_space_fallback(
                        job, out_path, filename, "application/x-subrip"
                    )
                    await self._add_subtitle(job, {
                        "language": lang,
                        "type": "translation",
                        "url": url,
                        "storage": storage,
                        "temporary": storage == "space_temp",
                        "expires_in_seconds": settings.JOB_TTL_SECONDS if storage == "space_temp" else None,
                    })
                except subtitle_service.SubtitleError as exc:
                    logger.warning("Subtitle translation to '%s' failed: %s", lang, exc)
                    await self._add_subtitle(job, {"language": lang, "type": "translation", "error": str(exc)})
        except subtitle_service.SubtitleError as exc:
            logger.warning("Subtitle generation failed for job %s: %s", job.job_id, exc)
            await self._add_subtitle(job, {"language": "original", "type": "original", "error": str(exc)})
        except Exception:
            logger.exception("Unhandled subtitle error for job %s", job.job_id)

    def _cleanup_job_files(self, job: Job, job_dir: Path, seg_dir: Path, sub_dir: Path):
        try:
            if job.input_path.exists():
                job.input_path.unlink()
        except OSError:
            logger.warning("Failed to remove input file for job %s", job.job_id)
        # Keep only directories that contain a registered fallback download.
        # Everything else is intermediate data and can be deleted immediately.
        for directory in (seg_dir, sub_dir, job_dir):
            try:
                if directory.exists() and not self._directory_has_retained_download(job, directory):
                    shutil.rmtree(directory, ignore_errors=True)
            except OSError:
                logger.warning(
                    "Failed to clean temporary directory for job %s: %s",
                    job.job_id,
                    directory.name,
                )

    async def sweep_expired(self):
        """Background task: remove jobs (and any leftover files) past TTL."""
        now = time.time()
        terminal_states = (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED)
        expired = [
            jid for jid, job in self.jobs.items()
            if job.status in terminal_states
            and now - job.updated_at > settings.JOB_TTL_SECONDS
        ]
        for jid in expired:
            job = self.jobs.pop(jid, None)
            if job:
                for sub in ("outputs", "segments", "subtitles"):
                    shutil.rmtree(Path(settings.TEMP_DIR) / sub / jid, ignore_errors=True)
                try:
                    if job.input_path.exists():
                        job.input_path.unlink()
                except OSError:
                    pass

    def stats(self) -> dict:
        active = sum(1 for j in self.jobs.values() if j.status in
                     (JobStatus.VALIDATING, JobStatus.PROCESSING, JobStatus.PACKAGING, JobStatus.UPLOADING))
        queued = sum(1 for j in self.jobs.values() if j.status == JobStatus.QUEUED)
        return {"active_jobs": active, "queued_jobs": queued, "total_jobs_tracked": len(self.jobs)}


job_manager = JobManager()


async def periodic_sweeper():
    while True:
        await asyncio.sleep(300)
        try:
            await job_manager.sweep_expired()
        except Exception:
            logger.exception("Error during job sweep")
