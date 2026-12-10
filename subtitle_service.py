"""
subtitle_service.py - Local, CPU-only speech-to-text subtitle (SRT) generation.

Uses faster-whisper (CTranslate2 backend) running entirely on CPU — no GPU,
no external transcription API. By default this produces:
  - An SRT in the video's original spoken language (auto-detected).
  - An English SRT (Whisper's built-in translate-to-English task).

Any additional target language is opt-in and uses argos-translate (a local,
offline neural MT engine) to translate the English transcript — this is
slower, so it only runs when explicitly requested.
"""
import asyncio
import logging
from pathlib import Path
from typing import Optional

from config import settings

logger = logging.getLogger("zeeflix.subtitles")

FFMPEG_BIN = "ffmpeg"

_whisper_model = None
_whisper_lock = asyncio.Lock()


class SubtitleError(Exception):
    pass


def _format_timestamp(seconds: float) -> str:
    ms_total = int(round(seconds * 1000))
    hours, rem = divmod(ms_total, 3600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def segments_to_srt(segments) -> str:
    lines = []
    for i, seg in enumerate(segments, start=1):
        start = _format_timestamp(seg.start)
        end = _format_timestamp(seg.end)
        text = seg.text.strip()
        lines.append(f"{i}\n{start} --> {end}\n{text}\n")
    return "\n".join(lines)


async def _get_model():
    """Lazily load the faster-whisper model once per process (CPU, int8)."""
    global _whisper_model
    async with _whisper_lock:
        if _whisper_model is None:
            from faster_whisper import WhisperModel  # imported lazily
            logger.info(
                "Loading faster-whisper model '%s' (CPU, %s)...",
                settings.WHISPER_MODEL_SIZE, settings.WHISPER_COMPUTE_TYPE,
            )
            _whisper_model = WhisperModel(
                settings.WHISPER_MODEL_SIZE,
                device="cpu",
                compute_type=settings.WHISPER_COMPUTE_TYPE,
            )
        return _whisper_model


async def extract_audio(input_path: Path, out_wav: Path) -> Path:
    cmd = [
        FFMPEG_BIN, "-y", "-i", str(input_path),
        "-vn", "-ac", "1", "-ar", "16000",
        "-f", "wav", str(out_wav),
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0 or not out_wav.exists():
        raise SubtitleError(f"Audio extraction failed: {stderr.decode(errors='replace')[-500:]}")
    return out_wav


async def transcribe(audio_path: Path, task: str = "transcribe", language: Optional[str] = None):
    """
    Runs faster-whisper in a background thread (it's CPU-bound, blocking).
    task: "transcribe" (original language) or "translate" (-> English).
    Returns (segments_list_materialized, detected_language).
    """
    model = await _get_model()

    def _run():
        segments_gen, info = model.transcribe(
            str(audio_path),
            task=task,
            language=language,
            vad_filter=True,
        )
        # Materialize the generator inside the thread (it does the real work here).
        return list(segments_gen), info.language

    segments, detected_language = await asyncio.to_thread(_run)
    return segments, detected_language


async def generate_default_subtitles(input_path: Path, work_dir: Path) -> dict:
    """
    Produces the always-on pair: original-language SRT + English SRT.
    Returns {"original": {"language": "bn", "path": Path}, "en": {"path": Path}}
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    wav_path = work_dir / "audio.wav"
    await extract_audio(input_path, wav_path)

    result = {}
    try:
        orig_segments, detected_lang = await transcribe(wav_path, task="transcribe")
        orig_srt = segments_to_srt(orig_segments)
        orig_path = work_dir / f"subtitles_{detected_lang}.srt"
        orig_path.write_text(orig_srt, encoding="utf-8")
        result["original"] = {"language": detected_lang, "path": orig_path, "text": orig_srt}

        if detected_lang == "en":
            # Original IS English — no need to run translate pass again.
            en_path = work_dir / "subtitles_en.srt"
            en_path.write_text(orig_srt, encoding="utf-8")
            result["en"] = {"language": "en", "path": en_path, "text": orig_srt}
        else:
            en_segments, _ = await transcribe(wav_path, task="translate")
            en_srt = segments_to_srt(en_segments)
            en_path = work_dir / "subtitles_en.srt"
            en_path.write_text(en_srt, encoding="utf-8")
            result["en"] = {"language": "en", "path": en_path, "text": en_srt}
    finally:
        wav_path.unlink(missing_ok=True)

    return result


# ---------------------------------------------------------------------------
# Opt-in extra-language translation (argos-translate, local/offline, CPU).
# ---------------------------------------------------------------------------
_argos_ready = False
_argos_lock = asyncio.Lock()


async def _ensure_argos_language(target_lang: str):
    """
    Installs the en->target_lang argos-translate package on first use if not
    already present. Requires outbound network on first call per language
    (one-time download); after that it's fully offline.
    """
    global _argos_ready

    def _install():
        import argostranslate.package as package
        import argostranslate.translate as translate

        installed = {(l.code) for l in translate.get_installed_languages()}
        if target_lang in installed:
            return
        package.update_package_index()
        available = package.get_available_packages()
        match = next(
            (p for p in available if p.from_code == "en" and p.to_code == target_lang), None
        )
        if match is None:
            raise SubtitleError(f"No translation package available for language '{target_lang}'")
        download_path = match.download()
        package.install_from_path(download_path)

    async with _argos_lock:
        await asyncio.to_thread(_install)


async def translate_srt_to_language(en_srt_text: str, target_lang: str, work_dir: Path) -> Path:
    if target_lang not in settings.SUBTITLE_EXTRA_LANGUAGES_SUPPORTED:
        raise SubtitleError(f"Language '{target_lang}' is not in the supported extra-language list")

    await _ensure_argos_language(target_lang)

    def _translate():
        import argostranslate.translate as translate
        installed_langs = translate.get_installed_languages()
        en_lang = next(l for l in installed_langs if l.code == "en")
        target_lang_obj = next(l for l in installed_langs if l.code == target_lang)
        translation = en_lang.get_translation(target_lang_obj)

        out_lines = []
        for block in en_srt_text.split("\n\n"):
            if not block.strip():
                continue
            lines = block.split("\n")
            if len(lines) < 3:
                out_lines.append(block)
                continue
            index, timing, *text_lines = lines
            text = " ".join(text_lines)
            translated = translation.translate(text)
            out_lines.append(f"{index}\n{timing}\n{translated}\n")
        return "\n".join(out_lines)

    translated_text = await asyncio.to_thread(_translate)
    out_path = work_dir / f"subtitles_{target_lang}.srt"
    out_path.write_text(translated_text, encoding="utf-8")
    return out_path
