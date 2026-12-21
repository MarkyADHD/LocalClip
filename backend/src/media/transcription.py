"""Transcription helpers for the video pipeline."""

from typing import Any
from typing import Dict
from typing import List
from typing import Optional
from pathlib import Path
import assemblyai as aai
from ..config import get_config
from ..utils.async_helpers import raise_if_cancelled
import httpx
import json
import re
import subprocess
import time
from functools import partial
from .common import (
    ANALYSIS_LONG_UTTERANCE_MAX_DURATION_MS,
    ANALYSIS_LONG_UTTERANCE_MAX_WORDS,
    ANALYSIS_SEGMENT_MAX_DURATION_MS,
    ANALYSIS_SEGMENT_MAX_WORDS,
    ANALYSIS_SEGMENT_MIN_WORDS,
    ANALYSIS_UTTERANCE_SPLIT_THRESHOLD_MS,
    ANALYSIS_UTTERANCE_SPLIT_THRESHOLD_WORDS,
    TRANSCRIPT_CACHE_SCHEMA_VERSION,
    _WHISPER_AVAILABLE,
    _WHISPER_MODEL_CACHE,
    _whisper,
    logger,
)
from .ffmpeg import (
    ffprobe_has_audio,
    run_ffmpeg_command,
    select_audio_stream_index,
)


def _prepare_audio_for_transcription(video_path: Path) -> Path:
    """Extract a compact audio-only file for transcription."""
    audio_path = video_path.with_name(f"{video_path.stem}.transcription.mp3")
    if audio_path.exists() and audio_path.stat().st_size > 0:
        return audio_path

    # Transcribe the same track the renderer cuts, not ffmpeg's implicit pick.
    audio_stream = select_audio_stream_index(video_path)
    command = [
        "ffmpeg",
        "-y",
        "-i",
        str(video_path),
        *(["-map", f"0:a:{audio_stream}"] if audio_stream is not None else []),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-b:a",
        "64k",
        str(audio_path),
    ]
    try:
        result = run_ffmpeg_command(command, timeout=14400)  # a 24 h VOD takes a while
    except FileNotFoundError:
        logger.warning(
            "ffmpeg is not available; falling back to source video for transcription"
        )
        return video_path

    if result.returncode != 0 or not audio_path.exists() or audio_path.stat().st_size == 0:
        logger.warning(
            "Failed to extract transcription audio with ffmpeg; falling back to source video"
        )
        return video_path

    logger.info(
        "Prepared transcription audio: %s (%.2f MB)",
        audio_path,
        audio_path.stat().st_size / (1024 * 1024),
    )
    return audio_path


def _submit_and_wait_for_assemblyai_transcript(
    transcriber,
    media_path: Path,
    config_obj,
    timeout_seconds: int,
):
    """Submit a transcript job and poll with a total timeout."""
    # Uploads are safe to retry: they do not create a paid transcript. Keep the
    # transcript POST outside this loop because a timeout may hide its success.
    for attempt in range(1, 4):
        try:
            audio_url = transcriber.upload_file(str(media_path))
            break
        except httpx.TransportError:
            if attempt == 3:
                raise
            logger.warning("AssemblyAI audio upload failed; retrying upload (%s/3)", attempt)
            time.sleep(2.0)
    submitted = transcriber.submit(audio_url, config=config_obj)
    if not submitted.id:
        raise RuntimeError("AssemblyAI did not return a transcript ID")

    logger.info("AssemblyAI transcript submitted: %s", submitted.id)
    deadline = time.monotonic() + timeout_seconds
    next_log_at = 0.0
    consecutive_timeouts = 0

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"AssemblyAI transcript {submitted.id} did not complete within {timeout_seconds}s"
            )
        # The SDK poller uses the upload timeout (often 900s) for every GET.
        # Bound each poll without changing the shared client's timeout.
        try:
            response = submitted._client.http_client.get(  # noqa: SLF001
                f"{aai.api.ENDPOINT_TRANSCRIPT}/{submitted.id}",
                timeout=min(30.0, remaining),
            )
            response.raise_for_status()
            response = aai.types.TranscriptResponse(**response.json())
            consecutive_timeouts = 0
        except httpx.TimeoutException:
            consecutive_timeouts += 1
            if consecutive_timeouts >= 3:
                raise TimeoutError("AssemblyAI status polling timed out repeatedly") from None
            logger.warning("AssemblyAI status polling timed out; retrying the existing transcript")
            time.sleep(min(2.0, max(0.0, deadline - time.monotonic())))
            continue
        transcript = aai.Transcript.from_response(
            client=submitted._client,  # noqa: SLF001
            response=response,
        )

        if transcript.status in (
            aai.TranscriptStatus.completed,
            aai.TranscriptStatus.error,
        ):
            return transcript

        now = time.monotonic()
        if now >= deadline:
            raise TimeoutError(
                f"AssemblyAI transcript {submitted.id} did not complete within {timeout_seconds}s"
            )

        if now >= next_log_at:
            logger.info(
                "AssemblyAI transcript %s still %s",
                submitted.id,
                transcript.status,
            )
            next_log_at = now + 30

        time.sleep(min(aai.settings.polling_interval, max(0.0, deadline - now)))


def _assemblyai_speech_models_value(speech_model: str) -> List[str]:
    """Map a model alias to the AssemblyAI ``speech_models`` list.

    AssemblyAI deprecated the singular ``speech_model`` parameter server-side;
    requests now require ``speech_models`` (a priority-ordered list) accepting
    only ``universal-3-pro`` and ``universal-2``. Legacy aliases are mapped
    onto those: fast/cheap mode prefers ``universal-2``; everything else uses
    ``universal-3-pro`` with ``universal-2`` as a fallback.
    """
    normalized = (speech_model or "universal").strip().lower()
    if normalized in {"nano", "universal-2"}:
        return ["universal-2"]
    # "best", "universal", "universal-3-pro", slam variants, and anything else
    # default to the highest-quality model with a cheaper fallback.
    return ["universal-3-pro", "universal-2"]


WHISPER_GPU_BATCH_SIZE = 16  # lower it if a small GPU runs out of VRAM


# faster-whisper decodes a whole file into RAM (5.5 GB for a 24 h VOD), so feed it an hour at a time.
WHISPER_CHUNK_SECONDS = 3600


def _decode_audio_chunk(audio_path: Path, offset: int):
    """One chunk of the audio as 16 kHz mono float32 samples (empty past the end)."""
    import numpy as np

    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", str(offset), "-t", str(WHISPER_CHUNK_SECONDS), "-i", str(audio_path),
         "-vn", "-f", "f32le", "-ac", "1", "-ar", "16000", "-"],
        capture_output=True,
    )
    if result.returncode != 0 and not result.stdout:
        if offset:
            return np.empty(0, np.float32)  # seeking past the end
        if not ffprobe_has_audio(audio_path):
            raise ValueError(
                "This video has no sound, so there is nothing to transcribe and no way to find clips in it. "
                "Check that the recording includes your mic and game audio."
            )
        raise RuntimeError(f"Could not decode audio for transcription: {result.stderr.decode(errors='replace')[-500:]}")
    return np.frombuffer(result.stdout, np.float32)


def _whisper_on_gpu() -> bool:
    import ctranslate2

    return ctranslate2.get_cuda_device_count() > 0


def _get_whisper_model(model_name: str = "base"):
    """Load and cache a faster-whisper model by name (fp16 on the GPU, int8 on CPU)."""
    if not _WHISPER_AVAILABLE:
        raise RuntimeError(
            "Whisper is not installed. Install it with: uv add faster-whisper"
        )
    if model_name not in _WHISPER_MODEL_CACHE:
        import ctranslate2

        cuda = ctranslate2.get_cuda_device_count() > 0
        logger.info("Loading Whisper model: %s on %s", model_name, "GPU" if cuda else "CPU")
        _WHISPER_MODEL_CACHE[model_name] = _whisper.WhisperModel(
            model_name,
            device="cuda" if cuda else "cpu",
            compute_type="float16" if cuda else "int8",
        )
    return _WHISPER_MODEL_CACHE[model_name]


def transcribe_with_whisper(
    video_path: Path, model_name: str = "base", language: Optional[str] = None
) -> Dict[str, Any]:
    """Transcribe video using local Whisper with word-level timestamps.

    ``language`` None lets Whisper detect it; AssemblyAI-style codes such as
    ``en_us`` are reduced to the ISO 639-1 base Whisper expects. Returns the
    openai-whisper result shape the rest of the pipeline reads.
    """
    audio_path = _prepare_audio_for_transcription(video_path)
    model = _get_whisper_model(model_name)
    whisper_language = language.split("_", 1)[0] if language else None
    logger.info(
        "Starting Whisper transcription with model: %s (language: %s)",
        model_name,
        whisper_language or "auto",
    )
    # VAD skips music and silence, and not conditioning on earlier text stops
    # Whisper looping made-up lines over them; both are also most of the speedup.
    options = dict(
        language=whisper_language,
        word_timestamps=True,
        condition_on_previous_text=False,
        vad_filter=True,
    )
    # Decoding many speech chunks per GPU call is ~3x faster than one at a time.
    transcribe = (
        partial(_whisper.BatchedInferencePipeline(model=model).transcribe, batch_size=WHISPER_GPU_BATCH_SIZE)
        if _whisper_on_gpu()
        else model.transcribe
    )
    result_segments: List[Dict[str, Any]] = []
    detected_language = whisper_language
    offset = 0
    # ponytail: a word spoken across an hour boundary can be garbled; overlap the chunks if it shows.
    while True:
        audio = _decode_audio_chunk(audio_path, offset)
        if not audio.size:
            break
        segments, info = transcribe(audio, **{**options, "language": detected_language})
        detected_language = detected_language or info.language  # detect once, on the first hour
        for segment in segments:  # decoded lazily, so Cancel can stop here
            raise_if_cancelled()
            result_segments.append({
                "start": segment.start + offset,
                "end": segment.end + offset,
                "text": segment.text,
                "words": [
                    {"word": w.word, "start": w.start + offset, "end": w.end + offset, "probability": w.probability}
                    for w in segment.words or []
                ],
            })
        if audio.size < WHISPER_CHUNK_SECONDS * 16000:
            break
        offset += WHISPER_CHUNK_SECONDS
        logger.info("Whisper transcribed %d h so far", offset // 3600)
    tighten_word_timings([w for segment in result_segments for w in segment["words"]])
    for segment in result_segments:
        if segment["words"]:
            segment["start"], segment["end"] = segment["words"][0]["start"], segment["words"][-1]["end"]
    return {
        "text": "".join(segment["text"] for segment in result_segments),
        "segments": result_segments,
        "language": detected_language,
    }


def tighten_word_timings(words: List[Dict[str, Any]], unit: float = 1.0) -> List[Dict[str, Any]]:
    """Whisper stretches some words over the pause beside them (a 10 s "Here's"), so the caption
    pops in long before the word is said or stays up after it. Cut each word to a speakable length,
    keeping the side next to its closer neighbour, where the speech is. ``unit`` 1000 for ms timings."""
    # ponytail: length guessed from the letters; snap to the audio's loudness if early captions still show.
    gaps = [b["start"] - a["end"] for a, b in zip(words, words[1:])]
    for i, word in enumerate(words):
        longest = (0.5 + 0.08 * len(str(word.get("word", word.get("text", ""))).strip())) * unit
        if word["end"] - word["start"] <= longest:
            continue
        before = gaps[i - 1] if i else float("inf")
        after = gaps[i] if i < len(gaps) else float("inf")
        if before > after:
            word["start"] = round(word["end"] - longest, 3)
        else:
            word["end"] = round(word["start"] + longest, 3)
    return words


def _whisper_result_to_transcript_data(whisper_result: Dict[str, Any]) -> Dict[str, Any]:
    """Convert a Whisper result dict to the standard transcript-cache format.

    Whisper reports timings in seconds; the cache (and AssemblyAI path) stores
    milliseconds, so each timestamp is multiplied by 1000 here.
    """
    words_data: List[Dict[str, Any]] = []
    utterances_data: List[Dict[str, Any]] = []

    for segment in whisper_result.get("segments") or []:
        seg_words = [
            {
                "text": w.get("word", w.get("text", "")),
                "start": int(w["start"] * 1000) if isinstance(w.get("start"), float) else int(w.get("start", 0)),
                "end": int(w["end"] * 1000) if isinstance(w.get("end"), float) else int(w.get("end", 0)),
                "confidence": w.get("probability", w.get("confidence", 1.0)),
                "speaker": None,
            }
            for w in segment.get("words") or []
        ]
        utterances_data.append(
            {
                "text": segment.get("text", ""),
                "start": int(segment["start"] * 1000) if "start" in segment else 0,
                "end": int(segment["end"] * 1000) if "end" in segment else 0,
                "speaker": None,
                "words": seg_words,
            }
        )
        words_data.extend(seg_words)

    return {
        "version": TRANSCRIPT_CACHE_SCHEMA_VERSION,
        "words": words_data,
        "utterances": utterances_data,
        "text": whisper_result.get("text", ""),
        "language_code": whisper_result.get("language"),
    }


def transcribe_with_youtube_captions(video_url: str) -> Optional[str]:
    """Extract a plain-text transcript from a YouTube video's captions via yt-dlp.

    Only valid for YouTube-sourced videos. Returns plain text without word-level
    timestamps, so subtitle generation is not supported on this path.
    """
    try:
        import yt_dlp
    except ImportError:
        logger.error("yt-dlp is required for YouTube caption extraction")
        return None

    video_id = None
    match = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})", video_url)
    if match:
        video_id = match.group(1)

    if not video_id:
        logger.error("Could not extract YouTube video ID from URL: %s", video_url)
        return None

    temp_dir = Path(get_config().temp_dir)
    temp_dir.mkdir(parents=True, exist_ok=True)
    subs_path = temp_dir / f"{video_id}.en.vtt"

    try:
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "writesubtitles": True,
            "writeautomaticsub": True,
            "subtitleslangs": ["en"],
            "subtitlesformat": "vtt",
            "skip_download": True,
            "outtmpl": str(temp_dir / video_id),
        }
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([video_url])

        if subs_path.exists():
            text = subs_path.read_text(encoding="utf-8")
            lines = []
            for line in text.splitlines():
                stripped = line.strip()
                if (
                    stripped
                    and not stripped.startswith("WEBVTT")
                    and not stripped.startswith("Kind:")
                    and not stripped.startswith("Language:")
                    and "-->" not in line
                    and not stripped.startswith("NOTE")
                    and not re.match(r"^\d+$", stripped)
                ):
                    lines.append(stripped)
            return " ".join(lines)

        logger.warning("No English captions found for video %s", video_id)
        return None

    except Exception as e:
        logger.error("Failed to extract YouTube captions: %s", e)
        return None
    finally:
        for f in temp_dir.glob(f"{video_id}.*"):
            if f.suffix in (".vtt", ".srt", ".ttml", ".json"):
                try:
                    f.unlink()
                except OSError:
                    pass


def get_video_transcript(
    video_path: Path,
    speech_model: str = "universal",
    source_url: Optional[str] = None,
) -> str:
    """Get a video transcript using the configured provider.

    Dispatches to AssemblyAI, local Whisper, or YouTube captions based on
    ``TRANSCRIPTION_PROVIDER``. ``source_url`` enables the youtube_captions
    provider, which needs the original URL rather than a local file path.
    """
    logger.info(f"Getting transcript for: {video_path}")
    runtime_config = get_config()
    provider = runtime_config.transcription_provider

    if provider == "whisper":
        return _get_transcript_with_whisper(video_path, runtime_config)
    if provider == "youtube_captions":
        if not source_url:
            raise ValueError(
                "youtube_captions provider requires a YouTube URL. "
                "Pass source_url to get_video_transcript()."
            )
        return _get_transcript_with_youtube_captions(source_url)
    return _get_transcript_with_assemblyai(video_path, speech_model, runtime_config)


def _get_transcript_with_assemblyai(
    video_path: Path, speech_model: str, runtime_config
) -> str:
    """Get transcript using AssemblyAI with word-level timing for precise subtitles."""
    aai.settings.api_key = runtime_config.assembly_ai_api_key
    aai.settings.http_timeout = runtime_config.assembly_ai_http_timeout_seconds
    transcriber = aai.Transcriber()

    # AssemblyAI now requires the plural `speech_models` list; the singular
    # `best`/`nano`/`universal` values were deprecated server-side.
    speech_models_value = _assemblyai_speech_models_value(speech_model)

    # Without a language, AssemblyAI assumes US English and garbles everything
    # else; detection also routes to the first listed model that supports it.
    language = runtime_config.transcription_language
    config_obj = aai.TranscriptionConfig(
        speaker_labels=True,
        punctuate=True,
        format_text=True,
        speech_models=speech_models_value,
        language_code=language or None,
        language_detection=None if language else True,
    )

    try:
        logger.info("Starting AssemblyAI transcription")
        transcription_media_path = _prepare_audio_for_transcription(video_path)
        # Once submitted, a polling timeout must not submit another paid job or
        # restart the full transcription budget. Retry status GETs above instead.
        transcript = _submit_and_wait_for_assemblyai_transcript(
            transcriber,
            transcription_media_path,
            config_obj,
            runtime_config.assembly_ai_http_timeout_seconds,
        )

        if transcript is None:
            raise RuntimeError("AssemblyAI transcription did not return a transcript")

        if transcript.status == aai.TranscriptStatus.error:
            logger.error(f"AssemblyAI transcription failed: {transcript.error}")
            raise Exception(f"Transcription failed: {transcript.error}")

        response = getattr(transcript, "json_response", None) or {}
        logger.info(
            "AssemblyAI transcript language: %s (confidence: %s)",
            response.get("language_code") or language or "unknown",
            response.get("language_confidence"),
        )

        formatted_lines = format_transcript_for_analysis(transcript)
        cache_transcript_data(video_path, transcript)

        result = "\n".join(formatted_lines)
        logger.info(
            f"Transcript formatted: {len(formatted_lines)} segments, {len(result)} chars"
        )
        return result

    except Exception as e:
        logger.error(f"Error in AssemblyAI transcription: {e}")
        raise


def _get_transcript_with_whisper(video_path: Path, runtime_config) -> str:
    """Get transcript using local Whisper with word-level timestamps."""
    model_name = runtime_config.whisper_model
    language = runtime_config.transcription_language or None
    # A retry after a cancel or a failed analysis reuses the finished transcript
    # instead of re-running Whisper over the whole VOD.
    whisper_key = f"{model_name}:{language or 'auto'}"
    label_voices = getattr(runtime_config, "streamer_voice", True)
    cached = load_cached_transcript_data(video_path)
    if cached and cached.get("words") and cached.get("whisper_key") == whisper_key:
        logger.info("Reusing cached Whisper transcript for %s", video_path.name)
        return _cached_whisper_transcript(video_path, cached, label_voices)

    logger.info("Starting Whisper transcription with model: %s", model_name)
    whisper_result = transcribe_with_whisper(video_path, model_name, language)

    cache_transcript_data(video_path, whisper_result, whisper_key=whisper_key)
    result = _cached_whisper_transcript(video_path, load_cached_transcript_data(video_path) or {}, label_voices)
    logger.info(
        "Whisper transcript formatted: %d segments, %d chars", result.count("\n") + 1, len(result)
    )
    return result


def _get_transcript_with_youtube_captions(source_url: str) -> str:
    """Get transcript from YouTube captions (plain text, no word timings)."""
    logger.info("Extracting YouTube captions for: %s", source_url)
    transcript = transcribe_with_youtube_captions(source_url)
    if not transcript:
        raise RuntimeError(
            "YouTube caption extraction failed or returned no captions. "
            "Falling back requires a different TRANSCRIPTION_PROVIDER."
        )
    logger.info("YouTube caption transcript: %d chars", len(transcript))
    return transcript


def cache_transcript_data(
    video_path: Path, transcript, whisper_key: Optional[str] = None
) -> None:
    """Cache transcript data for subtitle generation.

    Handles both AssemblyAI transcript objects and Whisper result dicts.
    """
    cache_path = video_path.with_suffix(".transcript_cache.json")

    if isinstance(transcript, dict):
        cache_data = _whisper_result_to_transcript_data(transcript)
        cache_data["whisper_key"] = whisper_key
        with open(cache_path, "w") as f:
            json.dump(cache_data, f)
        logger.info("Cached %d words to %s", len(cache_data["words"]), cache_path)
        return

    words_data = []
    if transcript.words:
        words_data = [_serialize_transcript_word(word) for word in transcript.words]

    utterances_data = []
    if getattr(transcript, "utterances", None):
        utterances_data = [
            {
                "text": utterance.text,
                "start": utterance.start,
                "end": utterance.end,
                "speaker": getattr(utterance, "speaker", None),
                "words": [
                    _serialize_transcript_word(word)
                    for word in getattr(utterance, "words", []) or []
                ],
            }
            for utterance in transcript.utterances
        ]

    response = getattr(transcript, "json_response", None)
    language_code = response.get("language_code") if isinstance(response, dict) else None
    if not language_code:
        language_code = getattr(getattr(transcript, "config", None), "language_code", None)

    cache_data = {
        "version": TRANSCRIPT_CACHE_SCHEMA_VERSION,
        "words": words_data,
        "utterances": utterances_data,
        "text": transcript.text,
        # Lets language-specific cleanup (e.g. default filler words) avoid
        # cutting ordinary words in other languages.
        "language_code": language_code if isinstance(language_code, str) else None,
    }

    with open(cache_path, "w") as f:
        json.dump(cache_data, f)

    logger.info(f"Cached {len(words_data)} words to {cache_path}")


def load_cached_transcript_data(video_path: Path) -> Optional[Dict]:
    """Load cached AssemblyAI transcript data."""
    cache_path = video_path.with_suffix(".transcript_cache.json")

    if not cache_path.exists():
        return None

    try:
        with open(cache_path, "r") as f:
            payload = json.load(f)
            if "version" not in payload:
                payload["version"] = TRANSCRIPT_CACHE_SCHEMA_VERSION
                payload.setdefault("utterances", [])
            if payload.get("whisper_key"):  # Whisper transcripts from before tighten_word_timings
                tighten_word_timings(payload.get("words") or [], 1000)
            return payload
    except Exception as e:
        logger.warning(f"Failed to load transcript cache: {e}")
        return None


def _serialize_transcript_word(word) -> Dict[str, Any]:
    if isinstance(word, dict):
        return {
            "text": word.get("word", word.get("text", "")),
            "start": int(word["start"] * 1000) if isinstance(word.get("start"), float) else int(word.get("start", 0)),
            "end": int(word["end"] * 1000) if isinstance(word.get("end"), float) else int(word.get("end", 0)),
            "confidence": word.get("probability", word.get("confidence", 1.0)),
            "speaker": word.get("speaker"),
        }
    return {
        "text": word.text,
        "start": word.start,
        "end": word.end,
        "confidence": word.confidence if hasattr(word, "confidence") else 1.0,
        "speaker": getattr(word, "speaker", None),
    }


def _join_transcript_tokens(tokens: List[str]) -> str:
    text = " ".join(token.strip() for token in tokens if token and token.strip())
    for before, after in (
        (" ,", ","),
        (" .", "."),
        (" !", "!"),
        (" ?", "?"),
        (" ;", ";"),
        (" :", ":"),
        (" n't", "n't"),
        (" 're", "'re"),
        (" 've", "'ve"),
        (" 'll", "'ll"),
        (" 'd", "'d"),
        (" 'm", "'m"),
        (" 's", "'s"),
    ):
        text = text.replace(before, after)
    return text.strip()


def _format_words_for_analysis(
    words: List[Any],
    speaker: Optional[str] = None,
    *,
    min_words_per_segment: int = ANALYSIS_SEGMENT_MIN_WORDS,
    max_words_per_segment: int = ANALYSIS_SEGMENT_MAX_WORDS,
    max_duration_ms: int = ANALYSIS_SEGMENT_MAX_DURATION_MS,
) -> List[str]:
    if not words:
        return []

    formatted_lines: List[str] = []
    current_words: List[Any] = []
    current_start: Optional[int] = None

    def flush_segment() -> None:
        nonlocal current_words, current_start
        if not current_words:
            return
        start_time = format_ms_to_timestamp(current_words[0].start)
        end_time = format_ms_to_timestamp(current_words[-1].end)
        text = _join_transcript_tokens([word.text for word in current_words])
        if text:
            speaker_prefix = f"Speaker {speaker}: " if speaker else ""
            formatted_lines.append(f"[{start_time} - {end_time}] {speaker_prefix}{text}")
        current_words = []
        current_start = None

    for word in words:
        if current_start is None:
            current_start = word.start

        current_words.append(word)
        duration_ms = word.end - current_start
        segment_word_count = len(current_words)
        ends_sentence = str(word.text).endswith((".", "!", "?"))

        should_flush = False
        if segment_word_count >= max_words_per_segment:
            should_flush = True
        elif (
            ends_sentence
            and segment_word_count >= min_words_per_segment
        ):
            should_flush = True
        elif (
            duration_ms >= max_duration_ms
            and segment_word_count >= min_words_per_segment
        ):
            should_flush = True

        if should_flush:
            flush_segment()

    flush_segment()
    return formatted_lines


ANALYSIS_LINE_MAX_MS = 12_000
ANALYSIS_LINE_SENTENCE_MIN_MS = 4_000
ANALYSIS_LINE_PAUSE_MS = 1_000


def _analysis_lines(start_ms: int, end_ms: int, text: str, words: list) -> List[tuple]:
    """One Whisper segment as (start_ms, end_ms, text) transcript lines for the clip picker.

    Batched Whisper returns ~30 s blocks (minutes long across silence), and a clip can only
    start and end on a line, so long blocks are split on pauses and sentence ends.
    ``words`` are (text, start_ms, end_ms).
    """
    if end_ms - start_ms <= ANALYSIS_LINE_MAX_MS or not words:
        return [(start_ms, end_ms, text.strip())]
    lines: List[tuple] = []
    current: list = []

    def flush() -> None:
        line_text = "".join(w[0] for w in current).strip()
        if line_text:
            lines.append((current[0][1], current[-1][2], line_text))
        current.clear()

    for word in words:
        if current and word[1] - current[-1][2] >= ANALYSIS_LINE_PAUSE_MS:
            flush()
        current.append(word)
        length = word[2] - current[0][1]
        if length >= ANALYSIS_LINE_MAX_MS or (
            length >= ANALYSIS_LINE_SENTENCE_MIN_MS and word[0].rstrip().endswith((".", "!", "?"))
        ):
            flush()
    if current:
        flush()
    return lines


def _format_analysis_line(line: tuple, voice: Optional[str] = None) -> str:
    start_ms, end_ms, text = line
    prefix = f"Speaker {voice}: " if voice else ""
    return f"[{format_ms_to_timestamp(start_ms)} - {format_ms_to_timestamp(end_ms)}] {prefix}{text}"


def _cached_whisper_transcript(video_path: Path, cached: Dict[str, Any], label: bool = True) -> str:
    """The cached Whisper words as the transcript the clip picker reads, each line marked
    "Speaker Streamer:" or "Speaker Other:" where the voice is clear (kept in the cache)."""
    lines = [
        line
        for u in cached.get("utterances") or []
        for line in _analysis_lines(
            u["start"], u["end"], u.get("text", ""),
            [(w["text"], w["start"], w["end"]) for w in u.get("words") or []],
        )
    ]
    voices = cached.get("line_voices")
    if label and (voices is None or len(voices) != len(lines)):
        try:
            from .streamer_voice import label_voices

            voices = label_voices(_prepare_audio_for_transcription(video_path), [line[:2] for line in lines])
            with open(video_path.with_suffix(".transcript_cache.json"), "w") as f:
                json.dump({**cached, "line_voices": voices}, f)
        except Exception as exc:  # the labels are a hint; clips are still made without them
            logger.warning("Streamer voice detection failed: %s", exc)
            voices = None
    if not label or not voices or len(voices) != len(lines):
        voices = [None] * len(lines)
    return "\n".join(_format_analysis_line(line, voice) for line, voice in zip(lines, voices))


def format_transcript_for_analysis(transcript) -> List[str]:
    """Format transcripts into readable timestamped segments for AI analysis.

    Handles both AssemblyAI transcript objects (utterances/words with ms
    timings) and Whisper result dicts (segments with second-based timings).
    """
    # Whisper result dict: treat each segment as an utterance, converting the
    # second-based timings to milliseconds to match the timestamp formatter.
    if isinstance(transcript, dict):
        formatted_lines = []
        for segment in transcript.get("segments") or []:
            formatted_lines.extend(
                _format_analysis_line(line)
                for line in _analysis_lines(
                    int(segment.get("start", 0) * 1000),
                    int(segment.get("end", 0) * 1000),
                    segment.get("text", ""),
                    [
                        (w.get("word", ""), int(w["start"] * 1000), int(w["end"] * 1000))
                        for w in segment.get("words") or []
                    ],
                )
            )
        return formatted_lines

    utterances = getattr(transcript, "utterances", None) or []
    if utterances:
        formatted_lines = []
        for utterance in utterances:
            utterance_words = list(getattr(utterance, "words", []) or [])
            utterance_duration = max(0, int(utterance.end) - int(utterance.start))
            if utterance_words and (
                utterance_duration > ANALYSIS_UTTERANCE_SPLIT_THRESHOLD_MS
                or len(utterance_words) > ANALYSIS_UTTERANCE_SPLIT_THRESHOLD_WORDS
            ):
                formatted_lines.extend(
                    _format_words_for_analysis(
                        utterance_words,
                        getattr(utterance, "speaker", None),
                        max_words_per_segment=ANALYSIS_LONG_UTTERANCE_MAX_WORDS,
                        max_duration_ms=ANALYSIS_LONG_UTTERANCE_MAX_DURATION_MS,
                    )
                )
                continue

            start_time = format_ms_to_timestamp(utterance.start)
            end_time = format_ms_to_timestamp(utterance.end)
            speaker = getattr(utterance, "speaker", None)
            speaker_prefix = f"Speaker {speaker}: " if speaker else ""
            formatted_lines.append(
                f"[{start_time} - {end_time}] {speaker_prefix}{utterance.text}"
            )
        return formatted_lines

    formatted_lines = []
    words = getattr(transcript, "words", None) or []
    if not words:
        return formatted_lines

    logger.info(f"Processing {len(words)} words with precise timing")
    return _format_words_for_analysis(words)


def format_ms_to_timestamp(ms: int) -> str:
    """Format milliseconds to MM:SS format."""
    seconds = ms // 1000
    minutes = seconds // 60
    seconds = seconds % 60
    return f"{minutes:02d}:{seconds:02d}"
