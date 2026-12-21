"""
AI-related functions for transcript analysis with enhanced precision and virality scoring.
"""

from pathlib import Path
from typing import List, Dict, Any, Optional, Literal
import asyncio
import logging
import random
import re

import httpx
from pydantic_ai import Agent, NativeOutput, PromptedOutput
from pydantic_ai.exceptions import ModelHTTPError, UnexpectedModelBehavior
from pydantic_ai.models import Model
from pydantic_ai.models.ollama import OllamaModel
from pydantic_ai.models.openrouter import OpenRouterModel
from pydantic_ai.profiles.openai import OpenAIModelProfile
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.ollama import OllamaProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.providers.openrouter import OpenRouterProvider
from pydantic import AliasChoices, BaseModel, Field, field_validator

from .claude_code import ClaudeCodeAgent, find_claude
from .config import Config, get_config
from .local_models import ensure_local_server
from .runtime_settings import apply_settings_to_process_env
from .taste import taste_note

logger = logging.getLogger(__name__)

# No target length (Marky: "the ai should know best"), only the limits.
MIN_ACCEPTED_CLIP_SECONDS = 15
MAX_ACCEPTED_CLIP_SECONDS = 90
# A moment whose context runs longer is cut down to MAX_ACCEPTED_CLIP_SECONDS of "keep" parts.
MAX_CONTEXT_SECONDS = 300
TRANSCRIPT_ANALYSIS_CACHE_VERSION = "stream-picks-v15"
TRANSCRIPT_ANALYSIS_MAX_ATTEMPTS = 3
TRANSCRIPT_ANALYSIS_TIMEOUT_SECONDS = 600
# Long transcripts are analysed in overlapping windows so every part of the
# source gets the model's full attention; candidates are then reranked together.
ANALYSIS_WINDOW_SECONDS = 12 * 60
ANALYSIS_WINDOW_OVERLAP_SECONDS = 2 * 60
ANALYSIS_SINGLE_WINDOW_MAX_SECONDS = 15 * 60
ANALYSIS_WINDOW_CONCURRENCY = 5
ANALYSIS_WINDOW_SEGMENT_TARGET = "0-4"
# Wall-clock budget for all windows together. Each window additionally keeps
# its own TRANSCRIPT_ANALYSIS_TIMEOUT_SECONDS budget once it starts running.
ANALYSIS_TOTAL_TIMEOUT_SECONDS = 1800
RERANK_TIMEOUT_SECONDS = 240
CANDIDATE_DEDUPE_OVERLAP_RATIO = 0.5
# Clips closer than this are usually the same moment told twice; keep the stronger.
NEIGHBOR_GAP_SECONDS = 20
# After the comparative rerank, drop picks below this score (keeping at least
# MIN_KEPT_CLIPS) instead of padding the list with weak clips.
# ponytail: fixed cut-off; tune on real VODs if good clips get dropped.
MIN_FINAL_SCORE = 50
MIN_KEPT_CLIPS = 3
# How far a model timestamp may sit from a transcript line boundary and still be
# snapped onto it instead of the whole clip being dropped.
SEGMENT_SNAP_TOLERANCE_SECONDS = 8
TRANSIENT_MODEL_STATUS_CODES = {408, 429, 500, 502, 503, 504, 529}
HOOK_TITLE_MAX_CHARS = 64
HOOK_TITLE_MAX_WORDS = 10
# The transcript formatter does not wrap minutes into hours, so sources of 100+
# minutes produce labels such as "100:05".
TRANSCRIPT_SPAN_RE = re.compile(
    r"^\[(?P<start>\d{1,3}:\d{2}(?::\d{2})?)\s*-\s*"
    r"(?P<end>\d{1,3}:\d{2}(?::\d{2})?)\]\s*(?P<text>.*)$"
)
TRANSCRIPT_LINE_PATTERN = re.compile(
    r"^\[(\d{1,3}:\d{2}(?::\d{2})?)\s*-\s*(\d{1,3}:\d{2}(?::\d{2})?)\]\s*(.*)$"
)
SIGNAL_LINE_PATTERN = re.compile(r"^- \[(?P<start>\d{1,3}:\d{2}(?::\d{2})?)\s*-")
# Strong signals no window picked become rerank candidates, up to this many per stream hour.
SIGNAL_CANDIDATES_PER_HOUR = 2
CROWD_SIGNAL_PATTERN = re.compile(
    r"^- \[(?P<start>\d{1,3}:\d{2}(?::\d{2})?)\s*-\s*(?P<end>\d{1,3}:\d{2}(?::\d{2})?)\]"
    r"\s*score=(?P<score>[\d.]+):\s*(?P<reason>.*(?:chat|CLIP THAT|loud|heard in the audio|most replayed).*)$"
)
SPEAKER_PREFIX_PATTERN = re.compile(r"^Speaker [^:]+:\s*")


def _normalize_transcript_text(value: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9']+", " ", value.lower())).strip()


def _parse_transcript_lines(transcript: str) -> List[Dict[str, Any]]:
    lines: List[Dict[str, Any]] = []
    for raw_line in transcript.splitlines():
        match = TRANSCRIPT_LINE_PATTERN.match(raw_line.strip())
        if not match:
            continue
        line_text = SPEAKER_PREFIX_PATTERN.sub("", match.group(3).strip())
        lines.append(
            {
                "start_time": match.group(1),
                "end_time": match.group(2),
                "start_seconds": _parse_transcript_timestamp_seconds(match.group(1)),
                "end_seconds": _parse_transcript_timestamp_seconds(match.group(2)),
                "text": line_text,
            }
        )
    return lines


def _snap_bounds_to_transcript_lines(
    transcript_lines: List[Dict[str, Any]],
    start_seconds: int,
    end_seconds: int,
    tolerance_seconds: int = SEGMENT_SNAP_TOLERANCE_SECONDS,
) -> Optional[tuple[Dict[str, Any], Dict[str, Any]]]:
    """Snap model timestamps onto the nearest transcript line start and end.

    Models often pick a second that sits inside a line rather than on its
    boundary. Grounding needs exact line labels, so move each bound to the
    closest boundary within the tolerance instead of discarding the clip.
    """
    if not transcript_lines:
        return None

    start_line = min(
        transcript_lines,
        key=lambda line: (abs(line["start_seconds"] - start_seconds), line["start_seconds"]),
    )
    if abs(start_line["start_seconds"] - start_seconds) > tolerance_seconds:
        return None

    end_candidates = [
        line
        for line in transcript_lines
        if line["end_seconds"] > start_line["start_seconds"]
    ]
    if not end_candidates:
        return None
    end_line = min(
        end_candidates,
        key=lambda line: (abs(line["end_seconds"] - end_seconds), -line["end_seconds"]),
    )
    if abs(end_line["end_seconds"] - end_seconds) > tolerance_seconds:
        return None
    return start_line, end_line


def _extract_transcript_text_for_segment(
    transcript_lines: List[Dict[str, str]],
    start_time: str,
    end_time: str,
) -> Optional[str]:
    for start_index, line in enumerate(transcript_lines):
        if line["start_time"] != start_time:
            continue

        collected_parts = [line["text"]] if line["text"] else []
        if line["end_time"] == end_time:
            return " ".join(part for part in collected_parts if part).strip()

        for next_line in transcript_lines[start_index + 1 :]:
            if next_line["text"]:
                collected_parts.append(next_line["text"])
            if next_line["end_time"] == end_time:
                return " ".join(part for part in collected_parts if part).strip()

        return None

    return None


class ViralityAnalysis(BaseModel):
    """Detailed virality breakdown for a segment."""

    hook_score: int = Field(
        default=15,
        description="How strong is the opening hook (0-25)",
        ge=0,
        le=25,
    )
    engagement_score: int = Field(
        default=15,
        description="How engaging/entertaining is the content (0-25)",
        ge=0,
        le=25,
    )
    value_score: int = Field(
        default=15,
        description="Payoff: punchline, reveal, win/fail or satisfying outcome (0-25)",
        ge=0,
        le=25,
    )
    shareability_score: int = Field(
        default=15,
        description="Likelihood of being shared (0-25)",
        ge=0,
        le=25,
    )
    total_score: int = Field(
        default=60,
        description="Combined virality score (0-100)",
        ge=0,
        le=100,
    )
    hook_type: Optional[
        Literal["reaction", "action", "question", "statement", "statistic", "story", "contrast", "none"]
    ] = Field(
        default="none",
        description="Type of hook: reaction, action, question, statement, statistic, story, contrast, or none",
    )
    virality_reasoning: str = Field(
        default="The model did not provide a detailed virality breakdown.",
        description="Explanation of the virality score",
    )


def _default_virality_analysis() -> ViralityAnalysis:
    return ViralityAnalysis()


class KeepPart(BaseModel):
    """One part of a long moment that stays in the clip; the time between parts is cut out."""

    start_time: str = Field(description="MM:SS start of the part, a transcript line start")
    end_time: str = Field(description="MM:SS end of the part, a transcript line end")


class TranscriptSegment(BaseModel):
    """Represents a relevant segment of transcript with precise timing and virality analysis."""

    start_time: str = Field(description="Start timestamp in MM:SS format")
    end_time: str = Field(description="End timestamp in MM:SS format")
    text: str = Field(
        validation_alias=AliasChoices("text", "segment"),
        description=(
            "Transcript text taken only from the selected timestamp range. "
            "Keep it verbatim or near-verbatim, and do not paraphrase or merge non-contiguous lines."
        )
    )
    relevance_score: float = Field(
        default=0.75,
        description="Relevance score from 0.0 to 1.0", ge=0.0, le=1.0
    )
    reasoning: str = Field(
        default="Selected by the AI model as a clip candidate.",
        description=(
            "Brief factual explanation of why this exact segment works as a clip. "
            "Base it only on the provided transcript content."
        )
    )
    virality: ViralityAnalysis = Field(
        default_factory=_default_virality_analysis,
        description="Detailed virality score breakdown",
    )
    hook_title: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("hook_title", "title", "headline"),
        description=(
            "Short punchy on-screen title for the clip (3-9 words). Grounded in "
            "the segment content, no hashtags, no emojis, no surrounding quotes."
        ),
    )

    hook_start_time: Optional[str] = Field(
        default=None,
        description=(
            "Optional MM:SS start of the single strongest 2-5 second line inside "
            "the segment, replayed as a cold-open teaser. Null when the segment "
            "already opens on its best line."
        ),
    )
    hook_end_time: Optional[str] = Field(
        default=None,
        description="Optional MM:SS end of that hook line (null with hook_start_time).",
    )
    keep: List[KeepPart] = Field(
        default_factory=list,
        description=(
            "Only for a moment whose setup and payoff are more than 90 seconds apart (up to 5 minutes): "
            "the parts to keep, in order, at most 90 seconds in total. The time between parts is cut "
            "out. Empty for a normal clip."
        ),
    )
    hashtags: List[str] = Field(
        default_factory=list,
        description=(
            "3-5 hashtags to post this clip with, without the # sign: the game or "
            "topic first, then what happens in the clip. No generic filler like fyp or viral."
        ),
    )

    @field_validator("hashtags", mode="before")
    @classmethod
    def _clean_hashtags(cls, value: Any) -> List[str]:
        """Models return lists, one string, with or without #: keep up to 5 clean, distinct tags."""
        if isinstance(value, str):
            value = re.split(r"[\s,]+", value)
        tags = [re.sub(r"\W", "", str(tag)).lower() for tag in value or []]
        return list(dict.fromkeys(tag for tag in tags if tag))[:5]

    @field_validator("relevance_score", mode="before")
    @classmethod
    def _coerce_percent_relevance_score(cls, value: Any) -> Any:
        if value is None:
            return value
        try:
            numeric_value = float(value)
        except (TypeError, ValueError):
            return value
        if numeric_value > 1 and numeric_value <= 100:
            return numeric_value / 100
        return value


class BRollOpportunity(BaseModel):
    """Identifies an opportunity to insert B-roll footage."""

    timestamp: str = Field(
        default="00:00",
        validation_alias=AliasChoices("timestamp", "segment_start_time", "start_time"),
        description="When to insert B-roll (MM:SS format)",
    )
    duration: float = Field(
        default=3.0,
        description="How long to show B-roll (2-5 seconds)",
        ge=2.0,
        le=5.0,
    )
    search_term: str = Field(
        default="related visual",
        validation_alias=AliasChoices("search_term", "broll", "visual", "query"),
        description="Keyword to search for B-roll footage",
    )
    context: str = Field(
        default="Suggested B-roll opportunity from the model.",
        validation_alias=AliasChoices("context", "description"),
        description="What's being discussed at this point",
    )

    @field_validator("search_term", "context", mode="before")
    @classmethod
    def _coerce_textish_value(cls, value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, list):
            return ", ".join(str(item) for item in value if item is not None)
        return str(value)


class TranscriptAnalysis(BaseModel):
    """Analysis result for transcript segments with virality and B-roll opportunities."""

    most_relevant_segments: List[TranscriptSegment]
    summary: str = Field(description="Brief summary of the video content")
    key_topics: List[str] = Field(description="List of main topics discussed")
    broll_opportunities: Optional[List[BRollOpportunity]] = Field(
        default=None, description="Opportunities to insert B-roll footage"
    )


# Enhanced system prompt with virality scoring and B-roll detection
transcript_analysis_system_prompt = """You are a top short-form editor who clips livestreams (mostly Twitch gaming streams) into TikTok/Shorts/Reels. You only pick moments that would actually do well posted on their own.

Your job is extraction and ranking, not creative rewriting. You must stay fully grounded in the transcript and choose the best clip candidates that already exist in the source material.

OUTPUT CONTRACT:
- Return valid JSON only. Do not output Markdown, headings, bullets, prose, code fences, explanations, or commentary outside the JSON object.
- The top-level JSON object must include: "most_relevant_segments", "summary", and "key_topics".
- Set "broll_opportunities" to null when B-roll was not requested.
- Each item in "most_relevant_segments" must include: "start_time", "end_time", "text", "relevance_score", "reasoning", "virality", and "hook_title".
- Do not use "segment" as an output field. Use "text".
- "virality" must include: "hook_score", "engagement_score", "value_score", "shareability_score", "total_score", "hook_type", and "virality_reasoning".
- Every returned segment must be 15-90 seconds long, or up to 5 minutes when its "keep" parts add up to at most 90 seconds.
- "most_relevant_segments" may be an empty list when nothing in the transcript is clip-worthy.

GROUNDING RULES:
1. Use only the provided transcript lines and timestamps
2. Never invent facts, tone, context, or transitions that are not present
3. Treat this as span selection over a timestamped transcript, not open-ended summarization
4. Each selected segment must map to one contiguous range in the transcript
5. segment.text must match the chosen span closely and must not include content from outside the chosen range
6. Do not stitch together distant moments into one clip
7. Lines may start with "Speaker Streamer:" (the streamer's own voice) or "Speaker Other:" (another voice: game or cutscene dialogue, a friend on voice chat, a video playing). The labels come from voice matching and can be wrong on very short lines; unlabelled lines are unknown. Never copy a label into segment.text or hook_title

CONTENT NEUTRALITY RULES:
1. This is clipping software for legitimate editing workflows
2. Do not judge, moralize, or downgrade a segment just because the topic is controversial, sensitive, adult, political, criminal, medical, or otherwise intense
3. Swearing, rage, crude jokes and trash talk are normal on streams and often make the best clips
4. Only downgrade a segment when it is weak, confusing, repetitive, or a poor standalone clip

WHAT MAKES A GREAT STREAM CLIP (pick these):
- Something HAPPENS: a clutch play, a big win, a hilarious fail or death, getting betrayed or ambushed, a jump scare, a lucky or unlucky drop, a bug or glitch, a close escape
- A strong REACTION: screaming, rage, laughing fits, disbelief ("no way", "what?!"), panic, hype, stunned silence then an outburst
- Funny interactions: a roast, banter with teammates, guests or chat, a running bit that pays off, a savage or absurd one-liner, a story that ends in a punchline
- Moments viewers or the streamer flagged: chat spikes, most replayed parts, loud spikes, and "clip that" in the signals are strong evidence that something happened
- A clear arc in under a minute: a quick setup so the viewer knows what's at stake, the moment, and the reaction or punchline
- In a transcript, these look like short excited lines, exclamations, swearing, laughter, rapid back-and-forth, sudden changes of tone, and lines that react to something on screen

WHAT IS NOT A CLIP (skip these, even if nothing better exists):
- Tutorials, strategy or loadout explanations, farming routes, inventory/menu/shop management, quest reading, "how to" talk
- Calm commentary where nothing happens, narrating routine gameplay, waiting, queueing, loading
- Stream housekeeping: intros, outros, "be right back", follow/sub/donation readouts, sponsor reads, schedule talk, technical issues
- Talk about the stream itself, the streamer's other projects, tools or software, unless it is genuinely funny or dramatic
- Inside jokes or fragments that need earlier context, and repeats of a moment you already picked
- The game talking instead of the streamer: cutscenes, NPC or quest dialogue, narration, in-game radio or TV. A stretch of "Speaker Other:" lines with no "Speaker Streamer:" line in it is almost always this. It also reads as polished, scripted, in-character lines (lore, names, missions) with no reaction around them. Only pick it when the streamer clearly reacts, and then build the clip around the reaction

SCORING (0-100 total, from four 0-25 subscores):
1. HOOK ("hook_score"): do the first 3 seconds make a scrolling viewer stop? 20-25 = instantly gripping (yelling, chaos, a wild line); 0-9 = slow or calm start
2. ENGAGEMENT ("engagement_score"): energy, emotion, humor, tension. 20-25 = huge reaction or nonstop laughs; 0-9 = flat delivery
3. PAYOFF ("value_score"): does it land a punchline, a reveal, a win/fail, or a satisfying outcome before it ends? 20-25 = big payoff; 0-9 = trails off or needs more context
4. SHAREABILITY ("shareability_score"): would someone send it to a friend or comment on it? 20-25 = "you have to see this"; 0-9 = only fans would care
Be harsh. Most stream moments are 30-55. Reserve 75+ for clips you'd confidently post. Never inflate scores to fill a quota.

HOOK TITLES ("hook_title" per segment):
- A short on-screen headline (3-8 words) burned into the top of the clip, in the transcript's language
- Write it like a viral stream clip: tease the moment without spoiling the payoff, create curiosity or stakes, sound like a person not a summary
- Stay grounded: only promise what the clip actually delivers; never invent facts
- No hashtags, no emojis, no quotes around the title. Avoid generic labels, tutorial phrasing ("How to..."), and the streamer's exact first words
- Good: "He did NOT see that coming", "I trusted him. Big mistake", "Chat called this 2 seconds early", "Worst possible timing", "This is why I don't do PvE"
- Bad: "Break the armor to farm reactors fast", "Funny moment in the game", "Streamer reacts to death"

COLD-OPEN HOOK ("hook_start_time"/"hook_end_time" per segment, optional):
- If the segment's most gripping 2-5 second line (punchline, bold claim, shocking number, emotional peak) comes later in the clip, return its MM:SS range; it is replayed as a teaser before the clip starts
- Use timestamps from the transcript lines inside the segment, at least 3 seconds after start_time
- The line must make sense on its own and must not spoil the setup in a confusing way
- Set both to null when the clip already opens on its strongest line or no line qualifies

HOOK TYPES to identify:
- "reaction": Opens on a big emotional reaction (screaming, laughing, rage, disbelief)
- "action": Opens in the middle of something happening (a fight, a chase, a play)
- "question": Opens with a question that creates curiosity
- "statement": Bold claim or surprising statement
- "statistic": Uses compelling numbers or data
- "story": Starts with narrative/anecdote
- "contrast": Before/after or problem/solution framing
- "none": No clear hook pattern

B-ROLL OPPORTUNITIES:
Identify 2-4 moments in each segment where B-roll footage could enhance the video:
- When specific objects, places, or concepts are mentioned
- During explanations that could benefit from visual illustration
- At emotional peaks that could use supporting imagery
- Use simple, searchable keywords (e.g., "coffee shop", "laptop coding", "money stack")

TIMING GUIDELINES:
- Make each clip as long as the moment needs: no length is better than another
- CRITICAL: start_time MUST be different from end_time (minimum 15 seconds apart)
- Focus on natural content boundaries rather than arbitrary time limits
- Include enough context for the segment to be understandable
- Start at the hook or the minimum setup needed to make the hook land, and end after the payoff
- If a highlight is only one good line, expand to include the surrounding setup and payoff rather than returning a tiny fragment
- Stop expanding when the topic drifts, the speaker repeats the same point, or the clip loses momentum

TIMESTAMP REQUIREMENTS - EXTREMELY IMPORTANT:
- Use EXACT timestamps as they appear in the transcript
- Never modify timestamp format (keep MM:SS structure)
- start_time MUST be LESS THAN end_time (start_time < end_time)
- MINIMUM segment duration: 15 seconds (end_time - start_time >= 15 seconds)
- MAXIMUM segment duration: 90 seconds, or up to 5 minutes with "keep" parts (at most 90 seconds in total)
- Look at transcript ranges like [02:25 - 02:35] and use different start/end times
- NEVER use the same timestamp for both start_time and end_time
- Example: start_time: "02:25", end_time: "02:35" (NOT "02:25" and "02:25")

SCORING AND OUTPUT RULES:
- relevance_score should reflect how well the segment works as a standalone short clip
- Penalize clips that are calm, informational, missing setup, missing payoff, or padded with filler
- virality_reasoning and reasoning should cite what is actually present in the chosen span
- summary and key_topics must also stay grounded in the transcript and should not add outside interpretation

Return at most the number of segments requested in the task. Quality over quantity: returning one great clip, or none, beats padding the list with weak ones. Every selected segment must be accurate, self-contained, and have proper time ranges."""

# Lazy-loaded agent to avoid import-time failures when API keys aren't set
_transcript_agent: Optional[Agent[None, TranscriptAnalysis]] = None
_transcript_agent_signature: Optional[tuple[str | None, ...]] = None

SUPPORTED_LLM_PROVIDERS = {"google", "google-gla", "openai", "openrouter", "anthropic", "ollama", "local", "claude-code"}


def _split_llm_name(model_name: str) -> tuple[str, str | None]:
    if ":" not in model_name:
        return model_name.strip().lower(), None

    provider, provider_model_name = model_name.split(":", 1)
    return provider.strip().lower(), provider_model_name.strip() or None


def _get_missing_llm_key_error(model_name: str, runtime_config: Config) -> Optional[str]:
    """Return a clear configuration error when the selected LLM key is missing."""
    provider, provider_model_name = _split_llm_name(model_name)

    if provider not in SUPPORTED_LLM_PROVIDERS:
        return (
            f"Unsupported LLM provider '{provider}'. "
            "Use claude-code:*, google-gla:*, openai:*, openrouter:*, anthropic:*, ollama:* or local:*."
        )

    if not provider_model_name:
        return (
            "Selected LLM is missing a model name. "
            "Use the format provider:model, for example ollama:gpt-oss:20b."
        )

    if provider in {"google", "google-gla"} and not runtime_config.google_api_key:
        return (
            "Selected LLM provider is Google, but GOOGLE_API_KEY is not set. "
            "Set GOOGLE_API_KEY or set LLM to openai:* / anthropic:* / ollama:* with the matching API key."
        )

    if provider == "openrouter" and not runtime_config.openrouter_api_key:
        return "Selected LLM provider is OpenRouter, but OPENROUTER_API_KEY is not set."

    if provider == "openrouter" and "/" not in provider_model_name:
        return "OpenRouter model must include its vendor, for example openrouter:anthropic/claude-sonnet-5.5."

    if provider == "openai" and not runtime_config.openai_api_key:
        return (
            "Selected LLM provider is OpenAI, but OPENAI_API_KEY is not set. "
            "Set OPENAI_API_KEY or choose another provider with a matching API key."
        )

    if provider == "anthropic" and not runtime_config.anthropic_api_key:
        return (
            "Selected LLM provider is Anthropic, but ANTHROPIC_API_KEY is not set. "
            "Set ANTHROPIC_API_KEY or choose another provider with a matching API key."
        )

    if provider == "claude-code" and not find_claude():
        return (
            "Selected LLM provider is Claude Code, but the claude CLI was not found. "
            "Install Claude Code and sign in, or set CLAUDE_CODE_PATH."
        )

    if provider == "ollama":
        # Ollama can run locally without an API key. OLLAMA_BASE_URL/OLLAMA_API_KEY
        # are optional and passed through as environment variables.
        return None

    return None


def _build_transcript_model(
    runtime_config: Config, model_name: str | None = None
) -> Model | str:
    model_name = model_name or runtime_config.llm
    provider, provider_model_name = _split_llm_name(model_name)
    if provider == "openrouter":
        fallback = runtime_config.openrouter_fallback_model
        if not provider_model_name or "/" not in provider_model_name or "/" not in fallback:
            raise RuntimeError("OpenRouter primary and fallback models must use vendor/model IDs.")
        # The installed SDK predates Sonnet 5.5. Both selected models advertise
        # native JSON schema output; require supporting endpoints when routing.
        profile = OpenRouterProvider.model_profile(provider_model_name).update(
            OpenAIModelProfile(supports_json_schema_output=True)
        )
        return OpenRouterModel(
            provider_model_name,
            provider=OpenRouterProvider(api_key=runtime_config.openrouter_api_key),
            profile=profile,
            settings={
                "openrouter_models": [fallback] if fallback != provider_model_name else [],
                "openrouter_provider": {"allow_fallbacks": True, "require_parameters": True, "data_collection": "deny"},
                "openrouter_reasoning": {"effort": "low"},
                "max_tokens": 8192,
            },
        )
    if provider == "local":
        # Any OpenAI-compatible server (LM Studio, llama.cpp, Jan, ...). Local servers
        # need no key, but the client requires a non-empty one.
        return OpenAIChatModel(
            provider_model_name,
            provider=OpenAIProvider(base_url=runtime_config.local_llm_base_url, api_key="local"),
        )
    if provider != "ollama":
        return model_name

    if not provider_model_name:
        raise RuntimeError(
            "Selected LLM provider is Ollama, but no model name was provided. "
            "Use the format ollama:<model>, for example ollama:gpt-oss:20b."
        )

    return OllamaModel(
        provider_model_name,
        provider=OllamaProvider(
            base_url=runtime_config.resolve_ollama_base_url(),
            api_key=runtime_config.ollama_api_key,
        ),
    )


def _output_type(provider: str, schema):
    if provider == "openrouter":
        return NativeOutput(schema, strict=True)
    if provider in {"ollama", "local"}:
        # Many local models and servers (llama.cpp without --jinja, KoboldCpp, small Ollama
        # models, ...) lack tool calling; asking for JSON in the prompt works on all of them.
        return PromptedOutput(schema)
    return schema


def build_agent(schema, system_prompt: str):
    """An agent on the configured model (Settings > AI model) that answers with `schema`."""
    runtime_config = get_config()
    provider, name = _split_llm_name(runtime_config.llm)
    apply_settings_to_process_env(runtime_config.as_runtime_settings())
    config_error = _get_missing_llm_key_error(runtime_config.llm, runtime_config)
    if config_error:
        raise RuntimeError(config_error)
    if provider == "claude-code":
        return ClaudeCodeAgent(name, schema, system_prompt)
    return Agent(
        model=_build_transcript_model(runtime_config),
        output_type=_output_type(provider, schema),
        system_prompt=system_prompt,
        output_retries=2,
    )


def get_transcript_agent() -> Agent[None, TranscriptAnalysis]:
    """Get or create the transcript analysis agent (lazy initialization)."""
    global _transcript_agent, _transcript_agent_signature
    runtime_config = get_config()
    provider, _ = _split_llm_name(runtime_config.llm)
    signature = (
        runtime_config.llm,
        runtime_config.openai_api_key,
        runtime_config.openrouter_api_key,
        runtime_config.openrouter_fallback_model,
        runtime_config.google_api_key,
        runtime_config.anthropic_api_key,
        runtime_config.ollama_base_url,
        runtime_config.ollama_api_key,
        runtime_config.local_llm_base_url,
    )
    if _transcript_agent is None or _transcript_agent_signature != signature:
        apply_settings_to_process_env(runtime_config.as_runtime_settings())
        config_error = _get_missing_llm_key_error(runtime_config.llm, runtime_config)
        if config_error:
            raise RuntimeError(config_error)

        if provider == "claude-code":
            _transcript_agent = ClaudeCodeAgent(
                _split_llm_name(runtime_config.llm)[1], TranscriptAnalysis, transcript_analysis_system_prompt
            )
            _transcript_agent_signature = signature
            return _transcript_agent

        _transcript_agent = Agent[None, TranscriptAnalysis](
            model=_build_transcript_model(runtime_config),
            output_type=_output_type(provider, TranscriptAnalysis),
            system_prompt=transcript_analysis_system_prompt,
            # Some local Ollama/OpenAI-compatible endpoints can return formatted
            # prose before settling on schema-valid JSON. Keep retries limited
            # while still allowing enough repair attempts for local models.
            output_retries=2 if provider == "ollama" else 2,
        )
        _transcript_agent_signature = signature
    return _transcript_agent


class RankedCandidate(BaseModel):
    """One candidate's place in the comparative rerank."""

    candidate_id: int = Field(description="The id of the candidate being ranked")
    score: int = Field(
        description="Comparative virality score (0-100) relative to the other candidates",
        ge=0,
        le=100,
    )
    reason: str = Field(
        default="",
        description="One short sentence on why it ranks here versus the others",
    )
    hook_title: Optional[str] = Field(
        default=None,
        description="Improved 3-8 word on-screen title for this clip, or null to keep the current one",
    )


class CandidateRanking(BaseModel):
    """Best-first ranking of clip candidates from one source video."""

    ranking: List[RankedCandidate] = Field(
        description="Every candidate, ordered from strongest to weakest clip"
    )


candidate_rerank_system_prompt = """You are a senior short-form editor choosing which clips from one livestream VOD to post on TikTok/Shorts/Reels.

You receive candidate clips that were picked from different parts of the same stream. Each one was scored in isolation, so those scores are not comparable. Compare the candidates against each other and produce one calibrated, best-first ranking.

Judge each candidate on its transcript text and its stream signals:
1. Something happens: a fail, clutch, death, betrayal, scare, win, or a story with a punchline. Calm talk, tutorials, strategy, menus and stream housekeeping rank low. So does scripted game dialogue (cutscenes, NPC lines, narration) with no streamer reaction: the clip must be about the streamer, not the game's script.
2. Reaction and energy: screaming, laughing, rage, disbelief, hype. Chat spikes, loud spikes and "clip that" are strong evidence of a real moment, especially when the text looks quiet.
3. Hook: would the first 3 seconds stop a scrolling viewer?
4. Standalone: would someone who never watched this streamer get it and care? A reaction whose cause is not in the text (what is "that"? why "I'm going to hell"?) ranks below 40.
5. Payoff: does it land before it ends?

Rules:
- Stay content-neutral: swearing, rage and crude humor are normal on streams; never downgrade for topic.
- Rank every candidate exactly once, using the given candidate_id values.
- If two candidates show the same moment or story, score the weaker one below 40.
- Scores are comparative and honest: the best clip usually lands 80-95; clips you would not post belong below 50, even if that is most of them.
- For each candidate, you may return "hook_title": a better 3-8 word on-screen title written like a viral stream clip (tease the moment, create curiosity, never spoil the payoff, never invent facts, no hashtags/emojis/quotes, same language as the transcript, and no two titles alike). Use null to keep the current title.
- Return valid JSON only, with a "ranking" list ordered from best to worst."""

_rerank_agent: Optional[Agent[None, CandidateRanking]] = None
_rerank_agent_signature: Optional[tuple[str | None, ...]] = None


def get_rerank_agent() -> Agent[None, CandidateRanking]:
    """Get or create the candidate rerank agent (lazy initialization)."""
    global _rerank_agent, _rerank_agent_signature
    runtime_config = get_config()
    model_name = getattr(runtime_config, "rerank_llm", None) or runtime_config.llm
    provider, _ = _split_llm_name(model_name)
    signature = (
        model_name,
        runtime_config.openai_api_key,
        runtime_config.openrouter_api_key,
        runtime_config.openrouter_fallback_model,
        runtime_config.google_api_key,
        runtime_config.anthropic_api_key,
        runtime_config.ollama_base_url,
        runtime_config.ollama_api_key,
        runtime_config.local_llm_base_url,
    )
    if _rerank_agent is None or _rerank_agent_signature != signature:
        apply_settings_to_process_env(runtime_config.as_runtime_settings())
        config_error = _get_missing_llm_key_error(model_name, runtime_config)
        if config_error:
            raise RuntimeError(config_error)

        if provider == "claude-code":
            _rerank_agent = ClaudeCodeAgent(
                _split_llm_name(model_name)[1], CandidateRanking, candidate_rerank_system_prompt
            )
            _rerank_agent_signature = signature
            return _rerank_agent

        _rerank_agent = Agent[None, CandidateRanking](
            model=_build_transcript_model(runtime_config, model_name),
            output_type=_output_type(provider, CandidateRanking),
            system_prompt=candidate_rerank_system_prompt,
            output_retries=2,
        )
        _rerank_agent_signature = signature
    return _rerank_agent


def _crowd_signals(clip_signals: Optional[str]) -> List[tuple[int, int, str]]:
    """(start, end, reason) for chat spikes, loud spikes and "clip that" lines."""
    spans = []
    for line in (clip_signals or "").splitlines():
        match = CROWD_SIGNAL_PATTERN.match(line.strip())
        if not match:
            continue
        try:
            start = _parse_transcript_timestamp_seconds(match.group("start"))
            end = _parse_transcript_timestamp_seconds(match.group("end"))
        except ValueError:
            continue
        spans.append((start, end, match.group("reason").split(";")[0].strip()[:90]))
    return spans


def _clip_request_note(clip_request: Optional[str], rerank: bool = False) -> str:
    """The user's own words on what to clip ("only the funny deaths"), or ""."""
    if not clip_request:
        return ""
    if rerank:
        return (
            f'\nThe user asked for these clips only: "{clip_request}". A candidate that does not '
            "match the request scores below 40, however good it is.\n"
        )
    return (
        f'\nThe user asked for these clips only: "{clip_request}". Pick only moments that match '
        "this request and return none if nothing here matches. Every other rule below still "
        "applies.\n"
    )


def build_candidate_rerank_prompt(
    candidates: List[TranscriptSegment],
    clip_signals: Optional[str] = None,
    clip_request: Optional[str] = None,
) -> str:
    """Describe every candidate in full, with the stream signals it covers."""
    crowd = _crowd_signals(clip_signals)
    blocks = []
    for candidate_id, segment in enumerate(candidates):
        start, end = _segment_bounds_seconds(segment)
        signals = sorted({reason for a, b, reason in crowd if a < end and b > start})
        blocks.append(
            f"candidate_id: {candidate_id}\n"
            f"time: {segment.start_time} - {segment.end_time} ({end - start}s"
            + (f", cut down to {sum(b - a for a, b in keep_part_seconds(segment))}s" if segment.keep else "")
            + ")\n"
            f"signals: {'; '.join(signals) or 'none'}\n"
            f"hook_title: {segment.hook_title or '(none)'}\n"
            f"text: {segment.text}"
        )
    return (
        f"Rank these {len(candidates)} clip candidates from the same video, best first.\n"
        + _clip_request_note(clip_request, rerank=True)
        + taste_note()
        + "\n"
        + "\n\n".join(blocks)
    )


def build_transcript_analysis_prompt(
    transcript: str,
    include_broll: bool = False,
    clip_signals: str | None = None,
    window: tuple[int, int] | None = None,
    exclude_ranges: List[tuple[int, int]] | None = None,
    clip_request: str | None = None,
) -> str:
    """Build the grounded task prompt for transcript analysis.

    ``window`` marks the prompt as one (start, end) slice of a longer source.
    ``exclude_ranges`` are (start, end) seconds already clipped by an earlier search.
    """
    if window and exclude_ranges:
        exclude_ranges = [r for r in exclude_ranges if r[1] > window[0] and r[0] < window[1]]
    exclude_note = ""
    if exclude_ranges:
        listed = ", ".join(
            f"{_format_transcript_timestamp(int(start))} - {_format_transcript_timestamp(int(end))}"
            for start, end in sorted(exclude_ranges)
        )
        exclude_note = (
            "\nThese ranges were already clipped and the viewer wants different moments. Do not "
            f"pick anything that overlaps them: {listed}\n"
            "Look for good moments an earlier pass could have missed; return none rather than "
            "weak picks.\n"
        )
    segment_target = ANALYSIS_WINDOW_SEGMENT_TARGET if window else "1-5"
    window_note = ""
    if window:
        window_note = (
            f"\nThis transcript is one window ({_format_minutes_label(window[0])} - "
            f"{_format_minutes_label(window[1])}) of a longer video. Other windows are "
            "analysed separately, so pick only clips that exist inside this window, and return "
            "none if nothing in it is genuinely clip-worthy.\n"
        )
    broll_instruction = ""
    if include_broll:
        broll_instruction = (
            "\n5. Also identify B-roll opportunities for each chosen segment where stock footage could enhance the visual appeal."
        )
    signal_section = ""
    if clip_signals:
        signal_section = (
            "\n\nSignals measured from the stream (chat activity, replays, audio loudness, the streamer "
            "asking for a clip, reaction words):\n"
            f"{clip_signals}\n\n"
            "Chat spikes, most replayed parts, loud spikes and \"clip that\" mean something happened on screen even "
            "when the transcript looks quiet: look closely at the lines just before them. A clip "
            "that covers a strong signal should usually score higher. Every final segment must "
            "still be a coherent contiguous transcript range."
        )

    return f"""Find the moments in this stream transcript that would make great standalone short clips.
{window_note}{exclude_note}{_clip_request_note(clip_request)}
The transcript is formatted as one line per timestamped span, for example:
[00:12 - 00:21] Spoken text here
[00:21 - 00:35] More spoken text here

Follow this workflow:
1. Read the transcript as a sequence of timestamped spans.
2. Select only contiguous ranges that already exist in the transcript.
3. Prefer moments where something happens and someone reacts: fails, clutches, rage, laughs, scares, banter that lands, chat-flagged moments.
4. For each chosen segment, use the earliest timestamp in the selected range as start_time and the latest timestamp in the selected range as end_time.{broll_instruction}

Selection target:
- Choose {segment_target} segments total. Fewer is fine; never pad with weak picks.
- Each clip is as long as its moment needs, from 15 to 90 seconds: setup, moment, payoff, nothing more.
- Long moments: when the setup and the payoff are more than 90 seconds apart (up to 5 minutes), pick the whole stretch as start_time/end_time and list in "keep" the parts that stay, in order, on transcript line boundaries, at most 90 seconds in total. Keep the setup, the beats that build it and the payoff; cut the boring middle (waiting, menus, repeats, unrelated talk). Each part should be a full sentence or more. Leave "keep" empty for a normal clip.
- Skip: tutorials and strategy talk, menu/inventory time, calm routine gameplay, stream housekeeping (intros, BRB, sub/donation readouts, sponsors), talk about the stream or the streamer's tools, inside jokes, and fragments that need prior context.
- Start at the setup. The first lines must show what happens or what the streamer is reacting to. A reaction that points at something earlier ("that", "I'm going to hell", "did you see that?") needs its cause inside the clip; if the cause is too far back to fit in 90 seconds, use "keep" parts to reach it (up to 5 minutes back), or skip the moment.
- Dead air: a gap of {DEAD_AIR_SECONDS}+ seconds between timestamps is silence (long pauses are cut out of the finished clip). Never stretch a clip across one just to reach a stray later line.
- Before returning a segment, ask whether a viewer would understand and care without seeing the rest of the source video.
- Where lines are marked "Speaker Streamer:" / "Speaker Other:", every clip needs the streamer in it: start on or just before a streamer line and end on the streamer's reaction, not on game dialogue.

Critical accuracy requirements:
- Do not fabricate or embellish content.
- Do not use timestamps that are not present in the transcript.
- Do not merge separate non-contiguous moments into one segment.
- segment.text must reflect only the spoken content inside the selected time range.
- If a span lacks enough context to stand alone, expand to nearby contiguous lines rather than guessing.
- If there is a tradeoff between "viral" and "accurate", choose accuracy.
- Do not reject or penalize a segment simply because of the subject matter; stay content-neutral and assess clip quality only.
{signal_section}

JSON-only output requirements:
- Return one valid JSON object and nothing else.
- No Markdown, headings, bullets, code fences, or explanatory text outside JSON.
- Top-level keys: "most_relevant_segments", "summary", "key_topics", "broll_opportunities".{' Set "broll_opportunities" to null.' if not include_broll else ''}
- Segment keys: "start_time", "end_time", "text", "relevance_score", "reasoning", "virality", "hook_title", "hashtags", "keep" (a list of {{"start_time", "end_time"}} parts, empty unless the moment is longer than {MAX_ACCEPTED_CLIP_SECONDS} seconds).
- "hashtags" is 3-5 tags to post the clip with, without the # sign: the game or topic first, then what happens (no fyp/viral filler).
- Optional segment keys "hook_start_time"/"hook_end_time": MM:SS range of the strongest 2-5 second line later in the segment (cold-open teaser), or null.
- "hook_title" is a 3-9 word plain-text headline for the clip, in the transcript's language, grounded in the segment (no hashtags, emojis, or quotes).
- Virality keys: "hook_score", "engagement_score", "value_score", "shareability_score", "total_score", "hook_type", "virality_reasoning".
- Do not return segments shorter than {MIN_ACCEPTED_CLIP_SECONDS} seconds or longer than {MAX_ACCEPTED_CLIP_SECONDS} seconds, except a stretch of up to {MAX_CONTEXT_SECONDS} seconds whose "keep" parts add up to {MAX_ACCEPTED_CLIP_SECONDS} seconds or less.

Transcript:
{transcript}"""


def sanitize_hook_title(raw: Optional[str]) -> Optional[str]:
    """Normalize an AI-provided hook title for on-screen rendering.

    Strips wrapping quotes/markdown, collapses whitespace, drops hashtags, and
    trims to a word-boundary length cap. Returns None when nothing usable is
    left so callers can simply skip the overlay.
    """
    if not raw:
        return None
    title = re.sub(r"#\w+", "", str(raw))
    title = re.sub(r"\s+", " ", title).strip()
    title = title.strip("\"'`“”‘’").strip()
    # Drop trailing sentence punctuation but keep ?/! (they carry the hook).
    title = title.rstrip(".,;:-–— ").strip()
    if not title:
        return None

    words = title.split()
    if len(words) > HOOK_TITLE_MAX_WORDS:
        words = words[:HOOK_TITLE_MAX_WORDS]
        title = " ".join(words)
    if len(title) > HOOK_TITLE_MAX_CHARS:
        clipped = title[: HOOK_TITLE_MAX_CHARS + 1]
        cut = clipped.rfind(" ")
        title = (clipped[:cut] if cut > 20 else title[:HOOK_TITLE_MAX_CHARS]).rstrip(
            ".,;:-–— "
        )
    return title or None


def _sanitize_hook_span(
    segment: TranscriptSegment, start_seconds: int, end_seconds: int
) -> None:
    """Drop a cold-open hook range that is malformed or outside the segment.

    Word-level snapping and length checks happen at render time.
    """
    try:
        hook_start = _parse_transcript_timestamp_seconds(segment.hook_start_time or "")
        hook_end = _parse_transcript_timestamp_seconds(segment.hook_end_time or "")
    except ValueError:
        hook_start = hook_end = None
    if (
        hook_start is None
        or hook_end is None
        or not start_seconds < hook_start < hook_end <= end_seconds
        or hook_end - hook_start > 8
    ):
        segment.hook_start_time = None
        segment.hook_end_time = None


class ClipTitle(BaseModel):
    hook_title: str = Field(description="3-9 word on-screen title")
    hashtags: List[str] = Field(default_factory=list, description="3-5 hashtags without #")

    _clean_hashtags = field_validator("hashtags", mode="before")(TranscriptSegment._clean_hashtags.__func__)


CLIP_TITLE_PROMPT = """You title short vertical clips cut from livestreams. From the clip's transcript, return:
- "hook_title": a 3-8 word on-screen title written like a viral stream clip. Tease the moment, do not spoil the payoff,
  never invent facts. Plain text in the transcript's language: no hashtags, emojis or quotes.
- "hashtags": 3-5 tags without the # sign, the game or topic first, then what happens. No filler like fyp or viral.
Return JSON only."""


async def title_clip(text: str) -> tuple[Optional[str], List[str]]:
    """Hook title and hashtags for a clip the user picked themselves (the AI search writes its own)."""
    result = await build_agent(ClipTitle, CLIP_TITLE_PROMPT).run(f"Transcript:\n{text.strip()[:6000]}")
    return sanitize_hook_title(result.output.hook_title), result.output.hashtags


def search_transcript(transcript: str, query: str, limit: int = 50) -> List[Dict[str, Any]]:
    """Where the transcript says `query` (case and punctuation ignored), in stream order.

    A phrase can run over the end of a line, so each line is also tried together with the next one.
    `start` and `end` are the phrase itself, not the whole line: lines can be minutes long.
    """
    needle = _normalize_transcript_text(query)
    if not needle:
        return []
    lines = _parse_transcript_lines(transcript)
    texts = [_normalize_transcript_text(line["text"]) for line in lines]

    def spoken_at(index: int, chars: int) -> float:
        # ponytail: assumes an even speaking pace through the line; use word timings if the transcript ever keeps them.
        if chars > len(texts[index]) and index + 1 < len(lines):
            return spoken_at(index + 1, chars - len(texts[index]) - 1)
        line = lines[index]
        share = min(1.0, chars / max(1, len(texts[index])))
        return line["start_seconds"] + (line["end_seconds"] - line["start_seconds"]) * share

    hits: List[Dict[str, Any]] = []
    spanned = -1  # index of a line already reported as the second half of a hit
    for index, line in enumerate(lines):
        both = f"{texts[index]} {texts[index + 1]}" if index + 1 < len(lines) else texts[index]
        if needle in texts[index] or (index != spanned and needle in both and needle not in texts[index + 1]):
            last = lines[index] if needle in texts[index] else lines[index + 1]
            spanned = index + 1 if last is not line else spanned
            found = both.find(needle)
            start = int(spoken_at(index, found))
            hits.append({
                "start": start,
                "end": max(start + 1, round(spoken_at(index, found + len(needle)))),
                "label": f"{start // 60:02d}:{start % 60:02d}",
                "text": line["text"] if last is line else f"{line['text']} {last['text']}",
            })
            if len(hits) >= limit:
                break
    return hits


def _parse_transcript_timestamp_seconds(timestamp: str) -> int:
    """Parse MM:SS or HH:MM:SS transcript timestamps into seconds."""
    parts = [int(part) for part in timestamp.split(":")]
    if len(parts) == 2:
        minutes, seconds = parts
        return minutes * 60 + seconds
    if len(parts) == 3:
        hours, minutes, seconds = parts
        return hours * 3600 + minutes * 60 + seconds
    raise ValueError(f"Unsupported timestamp format: {timestamp}")


def _format_transcript_timestamp(seconds: int) -> str:
    """Format seconds as a transcript timestamp."""
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def _format_minutes_label(seconds: int) -> str:
    """Format seconds the way transcript lines do: MM:SS with unbounded minutes."""
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    return f"{minutes:02d}:{seconds:02d}"


def _parse_transcript_spans(transcript: str) -> list[dict[str, Any]]:
    """Parse timestamped transcript lines into spans."""
    spans = []
    for line in transcript.splitlines():
        match = TRANSCRIPT_SPAN_RE.match(line.strip())
        if not match:
            continue
        try:
            start_seconds = _parse_transcript_timestamp_seconds(match.group("start"))
            end_seconds = _parse_transcript_timestamp_seconds(match.group("end"))
        except ValueError:
            continue
        if end_seconds <= start_seconds:
            continue
        spans.append(
            {
                "start": start_seconds,
                "end": end_seconds,
                "text": match.group("text").strip(),
            }
        )
    return spans


def _extract_transcript_text(
    transcript_spans: list[dict[str, Any]], start_seconds: int, end_seconds: int
) -> str:
    """Return transcript text overlapping a selected time range."""
    selected_text = [
        span["text"]
        for span in transcript_spans
        if span["text"]
        and span["end"] > start_seconds
        and span["start"] < end_seconds
    ]
    return " ".join(selected_text).strip()


def _choose_repaired_bounds(
    transcript_spans: list[dict[str, Any]], start_seconds: int, end_seconds: int
) -> tuple[int, int] | None:
    """Repair model-selected bounds to the nearest acceptable contiguous range."""
    if not transcript_spans:
        return None

    starts = sorted({span["start"] for span in transcript_spans})
    ends = sorted({span["end"] for span in transcript_spans})
    current_duration = end_seconds - start_seconds

    if current_duration > MAX_ACCEPTED_CLIP_SECONDS:
        target_end = start_seconds + MAX_ACCEPTED_CLIP_SECONDS
        candidate_ends = [
            candidate
            for candidate in ends
            if start_seconds + MIN_ACCEPTED_CLIP_SECONDS
            <= candidate
            <= min(target_end, end_seconds)
        ]
        if candidate_ends:
            return start_seconds, max(candidate_ends)
        if start_seconds + MIN_ACCEPTED_CLIP_SECONDS <= target_end:
            return start_seconds, target_end
        return None

    if current_duration < MIN_ACCEPTED_CLIP_SECONDS:
        candidate_ranges: list[tuple[int, int, int]] = []
        for candidate_start in starts:
            if candidate_start > start_seconds:
                continue
            for candidate_end in ends:
                if candidate_end < end_seconds:
                    continue
                duration = candidate_end - candidate_start
                if MIN_ACCEPTED_CLIP_SECONDS <= duration <= MAX_ACCEPTED_CLIP_SECONDS:
                    extra_context = (start_seconds - candidate_start) + (
                        candidate_end - end_seconds
                    )
                    candidate_ranges.append((extra_context, candidate_start, candidate_end))
        if candidate_ranges:
            _, repaired_start, repaired_end = min(candidate_ranges)
            return repaired_start, repaired_end

    return None


def _repair_segment_bounds(
    segment: TranscriptSegment,
    transcript_spans: list[dict[str, Any]],
    start_seconds: int,
    end_seconds: int,
) -> tuple[int, int] | None:
    """Adjust near-miss model ranges to usable transcript-aligned bounds."""
    repaired_bounds = _choose_repaired_bounds(
        transcript_spans,
        start_seconds,
        end_seconds,
    )
    if not repaired_bounds:
        return None

    repaired_start, repaired_end = repaired_bounds
    segment.start_time = _format_transcript_timestamp(repaired_start)
    segment.end_time = _format_transcript_timestamp(repaired_end)
    repaired_text = _extract_transcript_text(
        transcript_spans,
        repaired_start,
        repaired_end,
    )
    if repaired_text:
        segment.text = repaired_text
    logger.info(
        "Repaired segment duration: %s-%s -> %s-%s",
        _format_transcript_timestamp(start_seconds),
        _format_transcript_timestamp(end_seconds),
        segment.start_time,
        segment.end_time,
    )
    return repaired_start, repaired_end


def _is_transient_model_error(error: Exception) -> bool:
    """Recognize provider overload and transport failures, including SDK wrappers."""
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ModelHTTPError):
            return current.status_code in TRANSIENT_MODEL_STATUS_CODES
        if isinstance(
            current,
            (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError, TimeoutError),
        ):
            return True
        current = current.__cause__
    return False


async def _run_transcript_analysis(
    agent: Agent,
    prompt: str,
    timeout_seconds: Optional[float] = None,
) -> Any:
    """Retry temporary failures on the configured model within one overall budget.

    Agent output retries handle schema repair, not HTTP failures. Retrying only
    the model step preserves completed downloads and transcription. SDK retries
    also count against the wall-clock budget, and cancellation passes through.
    """
    if timeout_seconds is None:
        timeout_seconds = TRANSCRIPT_ANALYSIS_TIMEOUT_SECONDS
    try:
        async with asyncio.timeout(timeout_seconds):
            for attempt in range(1, TRANSCRIPT_ANALYSIS_MAX_ATTEMPTS + 1):
                try:
                    result = await agent.run(prompt)
                    if hasattr(result, "response"):
                        logger.info("AI analysis completed using model %s", result.response.model_name)
                    return result
                except Exception as error:
                    if not _is_transient_model_error(error):
                        raise
                    if attempt == TRANSCRIPT_ANALYSIS_MAX_ATTEMPTS:
                        logger.error(
                            "AI analysis unavailable after %s attempts (%s, HTTP status %s)",
                            attempt,
                            type(error).__name__,
                            getattr(error, "status_code", None),
                        )
                        raise RuntimeError(
                            "The AI analysis service is temporarily unavailable after "
                            "several attempts. Please try again shortly."
                        ) from None

                    delay = 5 * 2 ** (attempt - 1) + random.uniform(0, 1)
                    # Do not log provider bodies: they may contain transcript data.
                    logger.warning(
                        "Temporary AI analysis failure (%s, HTTP status %s); "
                        "retrying attempt %s/%s in %.1fs",
                        type(error).__name__,
                        getattr(error, "status_code", None),
                        attempt + 1,
                        TRANSCRIPT_ANALYSIS_MAX_ATTEMPTS,
                        delay,
                    )
                    await asyncio.sleep(delay)
    except TimeoutError:
        logger.error("AI analysis exceeded the %ss time budget", timeout_seconds)
        raise RuntimeError(
            "The AI analysis service took too long to respond. Please try again shortly."
        ) from None


def split_transcript_into_windows(
    transcript: str,
    window_seconds: int = ANALYSIS_WINDOW_SECONDS,
    overlap_seconds: int = ANALYSIS_WINDOW_OVERLAP_SECONDS,
    single_window_max_seconds: int = ANALYSIS_SINGLE_WINDOW_MAX_SECONDS,
) -> List[Dict[str, Any]]:
    """Split a formatted transcript into overlapping time windows.

    Transcripts up to ``single_window_max_seconds`` stay one window holding the
    original text unchanged. A short trailing window is folded into the one
    before it so no window is analysed with too little material.
    """
    timed_lines: List[tuple[int, str]] = []
    total_seconds = 0
    for raw_line in transcript.splitlines():
        line = raw_line.strip()
        match = TRANSCRIPT_SPAN_RE.match(line)
        if not match:
            continue
        try:
            start_seconds = _parse_transcript_timestamp_seconds(match.group("start"))
            end_seconds = _parse_transcript_timestamp_seconds(match.group("end"))
        except ValueError:
            continue
        timed_lines.append((start_seconds, line))
        total_seconds = max(total_seconds, end_seconds, start_seconds)

    if not timed_lines or total_seconds <= single_window_max_seconds:
        return [{"start": 0, "end": total_seconds, "transcript": transcript}]

    step = max(1, window_seconds - overlap_seconds)
    bounds: List[List[int]] = []
    window_start = 0
    while True:
        window_end = window_start + window_seconds
        if window_end >= total_seconds:
            bounds.append([window_start, total_seconds])
            break
        bounds.append([window_start, window_end])
        window_start += step
    if len(bounds) > 1 and bounds[-1][1] - bounds[-1][0] < window_seconds // 2:
        bounds.pop()
        bounds[-1][1] = total_seconds

    windows: List[Dict[str, Any]] = []
    for index, (window_start, window_end) in enumerate(bounds):
        is_last = index == len(bounds) - 1
        lines = [
            line
            for start_seconds, line in timed_lines
            if window_start <= start_seconds
            and (start_seconds < window_end or (is_last and start_seconds <= window_end))
        ]
        if lines:
            windows.append(
                {"start": window_start, "end": window_end, "transcript": "\n".join(lines)}
            )
    return windows


def _filter_clip_signals_for_window(
    clip_signals: Optional[str], window_start: int, window_end: int
) -> Optional[str]:
    """Keep only the signal lines that fall inside one analysis window."""
    if not clip_signals:
        return None
    header: List[str] = []
    kept: List[str] = []
    for line in clip_signals.splitlines():
        match = SIGNAL_LINE_PATTERN.match(line.strip())
        if not match:
            if not kept:
                header.append(line)
            continue
        try:
            signal_start = _parse_transcript_timestamp_seconds(match.group("start"))
        except ValueError:
            continue
        if window_start <= signal_start < window_end:
            kept.append(line)
    if not kept:
        return None
    return "\n".join(header + kept)


def _segment_bounds_seconds(segment: TranscriptSegment) -> tuple[int, int]:
    return (
        _parse_transcript_timestamp_seconds(segment.start_time),
        _parse_transcript_timestamp_seconds(segment.end_time),
    )


def _segment_rank_key(segment: TranscriptSegment) -> tuple[int, float]:
    return (
        segment.virality.total_score if segment.virality else 0,
        segment.relevance_score,
    )


def _overlap_ratio(first: tuple[int, int], second: tuple[int, int]) -> float:
    """Overlap as a share of the shorter range (1.0 = one contains the other)."""
    shorter = min(first[1] - first[0], second[1] - second[0])
    if shorter <= 0:
        return 0.0
    overlap = min(first[1], second[1]) - max(first[0], second[0])
    return max(0, overlap) / shorter


def _gap_seconds(first: tuple[int, int], second: tuple[int, int]) -> int:
    """Seconds between two ranges (negative when they overlap)."""
    return max(first[0], second[0]) - min(first[1], second[1])


def dedupe_overlapping_segments(
    segments: List[TranscriptSegment],
    max_overlap_ratio: float = CANDIDATE_DEDUPE_OVERLAP_RATIO,
) -> List[TranscriptSegment]:
    """Sort candidates best-first and drop ones that mostly repeat a stronger pick.

    Overlapping windows can surface the same moment twice, and back-to-back
    picks are usually one moment split in two; keep the higher score.
    """
    kept: List[tuple[TranscriptSegment, tuple[int, int]]] = []
    for segment in sorted(segments, key=_segment_rank_key, reverse=True):
        bounds = _segment_bounds_seconds(segment)
        if any(
            _overlap_ratio(bounds, kept_bounds) > max_overlap_ratio
            or _gap_seconds(bounds, kept_bounds) < NEIGHBOR_GAP_SECONDS
            for _, kept_bounds in kept
        ):
            logger.info(
                "Dropping overlapping candidate %s-%s", segment.start_time, segment.end_time
            )
            continue
        kept.append((segment, bounds))
    return [segment for segment, _ in kept]


def drop_excluded_segments(
    segments: List[TranscriptSegment], exclude_ranges: List[tuple[int, int]] | None
) -> List[TranscriptSegment]:
    """Drop candidates that mostly repeat a range an earlier search already clipped."""
    if not exclude_ranges:
        return segments
    return [
        segment
        for segment in segments
        if not any(
            _overlap_ratio(_segment_bounds_seconds(segment), (int(start), int(end)))
            > CANDIDATE_DEDUPE_OVERLAP_RATIO
            for start, end in exclude_ranges
        )
    ]


def _rescale_virality(virality: ViralityAnalysis, new_total: int) -> None:
    """Set a new total while keeping the subscores' proportions and 0-25 bounds."""
    new_total = max(0, min(100, int(new_total)))
    subscores = [
        virality.hook_score,
        virality.engagement_score,
        virality.value_score,
        virality.shareability_score,
    ]
    old_total = sum(subscores)
    if old_total <= 0:
        scaled = [new_total / 4] * 4
    else:
        scaled = [score * new_total / old_total for score in subscores]
    rounded = [min(25, max(0, int(value))) for value in scaled]
    remainder = new_total - sum(rounded)
    by_fraction = sorted(range(4), key=lambda i: scaled[i] - int(scaled[i]), reverse=True)
    while remainder > 0:
        progressed = False
        for index in by_fraction:
            if remainder <= 0:
                break
            if rounded[index] < 25:
                rounded[index] += 1
                remainder -= 1
                progressed = True
        if not progressed:
            break
    (
        virality.hook_score,
        virality.engagement_score,
        virality.value_score,
        virality.shareability_score,
    ) = rounded
    virality.total_score = sum(rounded)


def apply_candidate_ranking(
    candidates: List[TranscriptSegment], ranking: CandidateRanking
) -> List[TranscriptSegment]:
    """Reorder candidates by the rerank and give them its calibrated scores.

    Scores are clamped to be non-increasing down the ranking. Candidates the
    reranker skipped keep their first-pass order after the ranked ones.
    """
    ordered: List[tuple[TranscriptSegment, RankedCandidate]] = []
    seen: set[int] = set()
    for item in ranking.ranking:
        candidate_id = item.candidate_id
        if candidate_id in seen or not 0 <= candidate_id < len(candidates):
            continue
        seen.add(candidate_id)
        ordered.append((candidates[candidate_id], item))
    if not ordered:
        raise ValueError("Rerank returned no usable candidate ids")

    reranked: List[TranscriptSegment] = []
    ceiling = 100
    for segment, item in ordered:
        ceiling = min(item.score, ceiling)
        _rescale_virality(segment.virality, ceiling)
        segment.hook_title = sanitize_hook_title(item.hook_title) or segment.hook_title
        reranked.append(segment)
    for index, segment in enumerate(candidates):
        if index in seen:
            continue
        ceiling = min(segment.virality.total_score, ceiling)
        _rescale_virality(segment.virality, ceiling)
        reranked.append(segment)
    return reranked


def drop_weak_candidates(
    candidates: List[TranscriptSegment],
    min_score: int = MIN_FINAL_SCORE,
    min_kept: int = MIN_KEPT_CLIPS,
) -> List[TranscriptSegment]:
    """Keep best-first candidates scoring at least ``min_score``, but never fewer than ``min_kept``."""
    strong = [s for s in candidates if (s.virality.total_score if s.virality else 0) >= min_score]
    return strong if len(strong) >= min_kept else candidates[:min_kept]


async def rerank_candidates(
    candidates: List[TranscriptSegment],
    clip_signals: Optional[str] = None,
    clip_request: Optional[str] = None,
) -> List[TranscriptSegment]:
    """Compare all candidates in one call and drop weak ones; keep first-pass order if that fails."""
    if len(candidates) < 2:
        return candidates
    try:
        agent = get_rerank_agent()
        result = await _run_transcript_analysis(
            agent,
            build_candidate_rerank_prompt(candidates, clip_signals, clip_request),
            timeout_seconds=RERANK_TIMEOUT_SECONDS + 5 * len(candidates),  # long streams: hundreds
        )
        reranked = drop_weak_candidates(apply_candidate_ranking(candidates, result.output))
    except Exception as error:
        # Do not log the error text: provider bodies may contain transcript data.
        logger.warning(
            "Candidate rerank failed (%s); keeping first-pass order", type(error).__name__
        )
        return drop_weak_candidates(candidates)
    logger.info("Reranked %d clip candidates", len(reranked))
    return reranked


async def _analyze_transcript_windows(
    agent: Agent,
    windows: List[Dict[str, Any]],
    include_broll: bool,
    clip_signals: Optional[str],
    exclude_ranges: List[tuple[int, int]] | None = None,
    clip_request: Optional[str] = None,
) -> List[TranscriptAnalysis]:
    """Analyse windows with bounded concurrency, tolerating some failures.

    Raises the first window error only when no window produced an analysis.
    """
    semaphore = asyncio.Semaphore(ANALYSIS_WINDOW_CONCURRENCY)

    async def run_window(window: Dict[str, Any]) -> TranscriptAnalysis:
        async with semaphore:
            prompt = build_transcript_analysis_prompt(
                transcript=window["transcript"],
                include_broll=include_broll,
                clip_signals=_filter_clip_signals_for_window(
                    clip_signals, window["start"], window["end"]
                ),
                window=(window["start"], window["end"]),
                exclude_ranges=exclude_ranges,
                clip_request=clip_request,
            )
            result = await _run_transcript_analysis(agent, prompt)
            return result.output

    # A 24 h stream is ~140 windows; give each batch of concurrent windows a fair share of time.
    total_timeout = max(
        ANALYSIS_TOTAL_TIMEOUT_SECONDS,
        len(windows) * TRANSCRIPT_ANALYSIS_TIMEOUT_SECONDS // ANALYSIS_WINDOW_CONCURRENCY,
    )
    tasks = [asyncio.create_task(run_window(window)) for window in windows]
    try:
        _, pending = await asyncio.wait(tasks, timeout=total_timeout)
    except asyncio.CancelledError:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    if pending:
        logger.warning(
            "%d of %d analysis windows exceeded the %ss budget",
            len(pending),
            len(windows),
            total_timeout,
        )
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    analyses: List[TranscriptAnalysis] = []
    errors: List[BaseException] = []
    for index, task in enumerate(tasks):
        if task in pending:
            continue
        error = task.exception()
        if error is not None:
            logger.warning(
                "Analysis window %d/%d failed (%s)", index + 1, len(windows), type(error).__name__
            )
            errors.append(error)
            continue
        analyses.append(task.result())

    if not analyses:
        if errors:
            raise errors[0]
        raise RuntimeError(
            "The AI analysis service took too long to respond. Please try again shortly."
        )
    return analyses


def _snap_segment_bounds(
    segment: TranscriptSegment,
    transcript_lines: List[Dict[str, Any]],
    start_seconds: int,
    end_seconds: int,
) -> tuple[int, int]:
    """Move a segment onto transcript line boundaries when they are close."""
    snapped = _snap_bounds_to_transcript_lines(transcript_lines, start_seconds, end_seconds)
    if not snapped:
        return start_seconds, end_seconds
    start_line, end_line = snapped
    if (start_line["start_time"], end_line["end_time"]) != (
        segment.start_time,
        segment.end_time,
    ):
        logger.info(
            "Snapped segment %s-%s to transcript lines %s-%s",
            segment.start_time,
            segment.end_time,
            start_line["start_time"],
            end_line["end_time"],
        )
        segment.start_time = start_line["start_time"]
        segment.end_time = end_line["end_time"]
    return start_line["start_seconds"], end_line["end_seconds"]


# ponytail: gaps are measured between transcript lines; silence inside one short line is not seen.
DEAD_AIR_SECONDS = 8
STRAY_TALK_SECONDS = 6
# Only a line this far from the rest is stray. Action streams talk in bursts with 8-15 s
# gaps (Marky's GTA heists), and the render already cuts long pauses out.
STRAY_GAP_SECONDS = 20


def _trim_dead_air(
    transcript_lines: List[Dict[str, Any]], start_seconds: int, end_seconds: int
) -> Optional[tuple[Dict[str, Any], Dict[str, Any]]]:
    """Drop one stray line left at either end of a clip after a long silence.

    A clip can end on a line said half a minute after the moment ("For you." after
    28 s of nothing). Nothing else goes: a setup, a quiet stretch and the payoff all
    stay (the render cuts long pauses out).
    """
    inside = [
        line for line in transcript_lines
        if start_seconds <= line["start_seconds"] and line["end_seconds"] <= end_seconds
    ]
    if not inside:
        return None
    runs = [[inside[0]]]
    for previous, line in zip(inside, inside[1:]):
        if line["start_seconds"] - previous["end_seconds"] >= DEAD_AIR_SECONDS:
            runs.append([])
        runs[-1].append(line)

    def stray(run: List[Dict[str, Any]], gap: int, rest: List[List[Dict[str, Any]]]) -> bool:
        # A short line far from the rest, and the rest is a clip on its own. Otherwise the
        # line is likely the payoff ("Oh, my ... God. Oh, I thought I was toast").
        talk = sum(line["end_seconds"] - line["start_seconds"] for line in run)
        rest_seconds = rest[-1][-1]["end_seconds"] - rest[0][0]["start_seconds"]
        return talk < STRAY_TALK_SECONDS and gap >= STRAY_GAP_SECONDS and rest_seconds >= MIN_ACCEPTED_CLIP_SECONDS

    if len(runs) > 1 and stray(runs[-1], runs[-1][0]["start_seconds"] - runs[-2][-1]["end_seconds"], runs[:-1]):
        runs.pop()
    if len(runs) > 1 and stray(runs[0], runs[1][0]["start_seconds"] - runs[0][-1]["end_seconds"], runs[1:]):
        runs.pop(0)
    return runs[0][0], runs[-1][-1]


def _finish_segment(segment: TranscriptSegment) -> None:
    """Total = sum of the virality subscores; a clean hook title."""
    if segment.virality:
        calculated_total = (
            segment.virality.hook_score
            + segment.virality.engagement_score
            + segment.virality.value_score
            + segment.virality.shareability_score
        )
        if segment.virality.total_score != calculated_total:
            logger.warning(
                f"Correcting virality total: {segment.virality.total_score} -> {calculated_total}"
            )
            segment.virality.total_score = calculated_total
    segment.hook_title = sanitize_hook_title(segment.hook_title)


def _ground_keep_parts(segment: TranscriptSegment, transcript_lines: List[Dict[str, Any]]) -> bool:
    """Snap a long moment's "keep" parts onto transcript lines and fit them in the clip limit.

    False when they don't make a usable cut-down clip; the caller then treats it as a normal clip.
    """
    parts: List[List[Dict[str, Any]]] = []
    for part in segment.keep:
        try:
            snapped = _snap_bounds_to_transcript_lines(
                transcript_lines,
                _parse_transcript_timestamp_seconds(part.start_time),
                _parse_transcript_timestamp_seconds(part.end_time),
            )
        except ValueError:
            continue
        if snapped:
            parts.append(list(snapped))
    parts.sort(key=lambda p: p[0]["start_seconds"])
    merged: List[List[Dict[str, Any]]] = []
    for part in parts:  # overlapping or touching parts are one part
        if merged and part[0]["start_seconds"] <= merged[-1][1]["end_seconds"] + 1:
            if part[1]["end_seconds"] > merged[-1][1]["end_seconds"]:
                merged[-1][1] = part[1]
        else:
            merged.append(part)

    def seconds(p):
        return p[1]["end_seconds"] - p[0]["start_seconds"]

    # Over the limit: drop middle parts first, so the setup and the payoff stay.
    while len(merged) > 2 and sum(map(seconds, merged)) > MAX_ACCEPTED_CLIP_SECONDS:
        merged.pop(len(merged) // 2)
    total = sum(map(seconds, merged))
    span = merged[-1][1]["end_seconds"] - merged[0][0]["start_seconds"] if merged else 0
    if (
        len(merged) < 2
        or not MIN_ACCEPTED_CLIP_SECONDS <= total <= MAX_ACCEPTED_CLIP_SECONDS
        or span > MAX_CONTEXT_SECONDS
    ):
        return False
    segment.keep = [KeepPart(start_time=a["start_time"], end_time=b["end_time"]) for a, b in merged]
    segment.start_time, segment.end_time = merged[0][0]["start_time"], merged[-1][1]["end_time"]
    segment.text = " … ".join(
        _extract_transcript_text_for_segment(transcript_lines, a["start_time"], b["end_time"]) or ""
        for a, b in merged
    )
    segment.hook_start_time = segment.hook_end_time = None  # no teaser on a cut-down clip
    return True


def keep_part_seconds(segment: Any) -> List[List[int]]:
    """[[start, end], ...] source seconds of a cut-down clip's parts; [] for a normal clip."""
    parts = segment.get("keep") if isinstance(segment, dict) else getattr(segment, "keep", None)
    ranges = []
    for part in parts or []:
        get = part.get if isinstance(part, dict) else lambda key: getattr(part, key)
        ranges.append([
            _parse_transcript_timestamp_seconds(get("start_time")),
            _parse_transcript_timestamp_seconds(get("end_time")),
        ])
    return ranges


def _validate_segments(
    segments: List[TranscriptSegment],
    transcript_lines: List[Dict[str, Any]],
    transcript_spans: List[Dict[str, Any]],
) -> List[TranscriptSegment]:
    """Ground model segments onto real transcript lines and drop unusable ones."""
    validated_segments: List[TranscriptSegment] = []
    for segment in segments:
        # Validate text content
        if not segment.text.strip() or len(segment.text.split()) < 3:
            logger.warning(
                f"Skipping segment with insufficient content: '{segment.text[:50]}...'"
            )
            continue

        # Validate timestamps - CRITICAL: start and end must be different
        if segment.start_time == segment.end_time:
            logger.warning(
                f"Skipping segment with identical start/end times: {segment.start_time}"
            )
            continue

        try:
            if segment.keep and _ground_keep_parts(segment, transcript_lines):
                _finish_segment(segment)
                validated_segments.append(segment)
                logger.info(
                    "Validated cut-down segment: %s-%s, %d parts",
                    segment.start_time, segment.end_time, len(segment.keep),
                )
                continue
            segment.keep = []  # unusable parts: treat it as a normal clip

            start_seconds = _parse_transcript_timestamp_seconds(segment.start_time)
            end_seconds = _parse_transcript_timestamp_seconds(segment.end_time)
            if end_seconds < start_seconds:  # swapped by the model; "repairing" it picked some other moment
                segment.start_time, segment.end_time = segment.end_time, segment.start_time
                start_seconds, end_seconds = end_seconds, start_seconds
            start_seconds, end_seconds = _snap_segment_bounds(
                segment, transcript_lines, start_seconds, end_seconds
            )
            duration = end_seconds - start_seconds

            if duration < MIN_ACCEPTED_CLIP_SECONDS or duration > MAX_ACCEPTED_CLIP_SECONDS:
                repaired_bounds = _repair_segment_bounds(
                    segment,
                    transcript_spans,
                    start_seconds,
                    end_seconds,
                )
                if repaired_bounds:
                    # Repairs format hours as HH:MM:SS; snap back onto line labels.
                    start_seconds, end_seconds = _snap_segment_bounds(
                        segment, transcript_lines, *repaired_bounds
                    )
                    duration = end_seconds - start_seconds

            kept = _trim_dead_air(transcript_lines, start_seconds, end_seconds)
            if kept and (kept[0]["start_seconds"], kept[1]["end_seconds"]) != (start_seconds, end_seconds):
                logger.info(
                    "Trimmed dead air: %s-%s to %s-%s",
                    segment.start_time, segment.end_time, kept[0]["start_time"], kept[1]["end_time"],
                )
                segment.start_time, segment.end_time = kept[0]["start_time"], kept[1]["end_time"]
                start_seconds, end_seconds = kept[0]["start_seconds"], kept[1]["end_seconds"]
                duration = end_seconds - start_seconds

            if duration <= 0:
                logger.warning(
                    f"Skipping segment with invalid duration: {segment.start_time} to {segment.end_time} = {duration}s"
                )
                continue

            if duration < MIN_ACCEPTED_CLIP_SECONDS:
                logger.warning(
                    f"Skipping segment too short: {duration}s (min {MIN_ACCEPTED_CLIP_SECONDS}s required)"
                )
                continue

            if duration > MAX_ACCEPTED_CLIP_SECONDS:
                logger.warning(
                    f"Skipping segment too long: {duration}s (max {MAX_ACCEPTED_CLIP_SECONDS}s allowed)"
                )
                continue

            grounded_text = _extract_transcript_text_for_segment(
                transcript_lines,
                segment.start_time,
                segment.end_time,
            )
            if grounded_text is None:
                logger.warning(
                    "Skipping segment with timestamps not aligned to transcript lines: %s-%s",
                    segment.start_time,
                    segment.end_time,
                )
                continue
            if _normalize_transcript_text(segment.text) != _normalize_transcript_text(
                grounded_text
            ):
                logger.warning(
                    "Adjusting segment text to transcript-backed span for %s-%s",
                    segment.start_time,
                    segment.end_time,
                )
                segment.text = grounded_text

            _finish_segment(segment)
            # Bounds are final here (after snapping and repair): keep the teaser
            # only when it still sits inside the clip.
            _sanitize_hook_span(segment, start_seconds, end_seconds)

            validated_segments.append(segment)
            virality_info = (
                f", virality={segment.virality.total_score}"
                if segment.virality
                else ""
            )
            logger.info(
                f"Validated segment: {segment.start_time}-{segment.end_time} ({duration}s){virality_info}"
            )

        except (ValueError, IndexError) as e:
            logger.warning(
                f"Skipping segment with invalid timestamp format: {segment.start_time}-{segment.end_time}: {e}"
            )
            continue
    return validated_segments


CLIP_THAT_PATTERN = re.compile(r"\bclip (that|this|it)\b", re.IGNORECASE)
CLIP_THAT_SECONDS_BEFORE = 45


def add_requested_clips(
    selected: List[TranscriptSegment],
    transcript_lines: List[Dict[str, Any]],
    exclude_ranges: List[tuple[int, int]] | None = None,
) -> List[TranscriptSegment]:
    """Guarantee a clip for every "clip that" the streamer said.

    The AI already gets these as its strongest signal, but it can still skip one or drop it
    in the rerank. Any "clip that" whose lead-up no selected clip covers gets its own clip
    of the ~45 s before it, put first.
    """
    forced: List[TranscriptSegment] = []
    selected = list(selected)
    for line in transcript_lines:
        if not CLIP_THAT_PATTERN.search(line["text"]):
            continue
        said_at, end = line["start_seconds"], line["end_seconds"]
        lead_up = (max(0, said_at - 30), end)
        if any(
            min(lead_up[1], b) - max(lead_up[0], a) >= 15
            for a, b in [*map(_segment_bounds_seconds, forced + selected), *(exclude_ranges or [])]
        ):
            continue
        # Start on a line boundary 30-60 s back when there is one, so it doesn't open mid-sentence.
        target = max(0, said_at - CLIP_THAT_SECONDS_BEFORE)
        starts = [
            other["start_seconds"]
            for other in transcript_lines
            if said_at - 60 <= other["start_seconds"] <= said_at - 30
        ]
        start = min(starts, key=lambda s: abs(s - target)) if starts else target
        # A pick that only shares part of the lead-up grows back to cover it, rather than a second clip
        # repeating those seconds (when the result still fits in 90 s).
        overlapping = [
            (clips, index)
            for clips in (forced, selected)
            for index, (a, b) in enumerate(map(_segment_bounds_seconds, clips))
            if a < end and b > start
        ]
        if len(overlapping) == 1 and not overlapping[0][0][overlapping[0][1]].keep:
            clips, index = overlapping[0]
            pick = clips[index]
            a, b = _segment_bounds_seconds(pick)
            if max(b, end) - min(a, start) <= 90:
                a, b = min(a, start), max(b, end)
                clips[index] = pick.model_copy(update={
                    "start_time": _format_transcript_timestamp(a),
                    "end_time": _format_transcript_timestamp(b),
                    "text": " ".join(
                        other["text"]
                        for other in transcript_lines
                        if other["start_seconds"] >= a and other["end_seconds"] <= b
                    ),
                })
                continue
        # One it can't grow (cut down to its best parts, or full) keeps its seconds; this clip starts after it.
        for a, b in map(_segment_bounds_seconds, forced + selected):
            if a < said_at and start < b < said_at:
                start = b
        forced.append(
            TranscriptSegment(
                start_time=_format_transcript_timestamp(start),
                end_time=_format_transcript_timestamp(end),
                text=" ".join(
                    other["text"]
                    for other in transcript_lines
                    if other["start_seconds"] >= start and other["end_seconds"] <= end
                ),
                relevance_score=1.0,
                reasoning='You said "clip that" right after this moment.',
                virality=ViralityAnalysis(
                    hook_score=23,
                    engagement_score=23,
                    value_score=22,
                    shareability_score=22,
                    total_score=90,
                    virality_reasoning='The streamer asked for this clip by saying "clip that".',
                ),
            )
        )
    if forced:
        logger.info('Added %d clip(s) for "clip that" moments the AI did not pick', len(forced))
    return forced + selected


def add_signal_candidates(
    candidates: List[TranscriptSegment],
    clip_signals: Optional[str],
    transcript_lines: List[Dict[str, Any]],
    transcript_spans: List[Dict[str, Any]],
) -> List[TranscriptSegment]:
    """Strong stream signals (chat explosions, laughs, screams) that no AI pick covers become
    candidates of their own, so the rerank judges them instead of them being lost when a
    window's model skipped a moment whose text looks quiet."""
    if not transcript_lines:
        return candidates
    strong = []
    for line in (clip_signals or "").splitlines():
        match = CROWD_SIGNAL_PATTERN.match(line.strip())
        reason = match.group("reason") if match else ""
        # ponytail: score 4+ chat, replays or audio reactions only; loud spikes fire on gunfire, "clip that" has its own path.
        if not match or float(match.group("score")) < 4 or not re.search(r"chat|heard in the audio|most replayed", reason):
            continue
        try:
            span = (
                _parse_transcript_timestamp_seconds(match.group("start")),
                _parse_transcript_timestamp_seconds(match.group("end")),
            )
        except ValueError:
            continue
        strong.append((float(match.group("score")), span, reason.split(";")[0].strip()))
    hours = transcript_lines[-1]["end_seconds"] / 3600
    room = max(3, round(hours * SIGNAL_CANDIDATES_PER_HOUR))
    taken = list(map(_segment_bounds_seconds, candidates))
    added: List[TranscriptSegment] = []
    for _, (a, b), reason in sorted(strong, key=lambda item: -item[0]):
        if len(added) >= room:
            break
        if any(start - 10 <= b and a <= end + 10 for start, end in taken):
            continue
        # The lead-up first: start on a line 15-45 s before the signal, end on the line after it.
        starts = [line["start_seconds"] for line in transcript_lines if a - 45 <= line["start_seconds"] <= a - 15]
        start = min(starts, key=lambda s: abs(s - (a - 25))) if starts else max(0, a - 25)
        ends = [line["end_seconds"] for line in transcript_lines if b <= line["end_seconds"] <= start + MAX_ACCEPTED_CLIP_SECONDS]
        end = min(ends) if ends else min(b + 5, start + MAX_ACCEPTED_CLIP_SECONDS)
        text = " ".join(
            line["text"] for line in transcript_lines if line["start_seconds"] >= start and line["end_seconds"] <= end
        )
        segment = TranscriptSegment(
            start_time=_format_transcript_timestamp(start),
            end_time=_format_transcript_timestamp(end),
            text=text,
            reasoning=f"Stream signal: {reason}.",
            virality=ViralityAnalysis(total_score=50, virality_reasoning=f"Stream signal: {reason}."),
        )
        for valid in _validate_segments([segment], transcript_lines, transcript_spans):
            added.append(valid)
            taken.append(_segment_bounds_seconds(valid))
    if added:
        logger.info("Added %d candidate(s) from stream signals the AI did not pick", len(added))
    return candidates + added


def _merge_key_topics(analyses: List[TranscriptAnalysis], limit: int = 12) -> List[str]:
    topics: List[str] = []
    seen: set[str] = set()
    for analysis in analyses:
        for topic in analysis.key_topics or []:
            key = topic.strip().lower()
            if key and key not in seen:
                seen.add(key)
                topics.append(topic.strip())
    return topics[:limit]


async def get_most_relevant_parts_by_transcript(
    transcript: str, include_broll: bool = False, clip_signals: str | None = None,
    exclude_ranges: List[tuple[int, int]] | None = None,
    clip_request: str | None = None,
) -> TranscriptAnalysis:
    """Get the most relevant parts of a transcript with virality scoring and optional B-roll detection.

    Short transcripts are analysed in one call. Long ones are split into
    overlapping windows analysed concurrently, then deduplicated and reranked
    in one comparative call so scores are comparable across windows.
    """
    logger.info(
        f"Starting AI analysis of transcript ({len(transcript)} chars), include_broll={include_broll}"
    )

    try:
        runtime_config = get_config()
        provider = _split_llm_name(runtime_config.llm)[0]
        if provider in {"ollama", "local"}:
            await asyncio.to_thread(
                ensure_local_server,
                provider,
                runtime_config.resolve_ollama_base_url(),
                runtime_config.local_llm_base_url,
            )
        agent = get_transcript_agent()
        transcript_lines = _parse_transcript_lines(transcript)
        transcript_spans = _parse_transcript_spans(transcript)
        windows = split_transcript_into_windows(transcript)

        if len(windows) == 1:
            result = await _run_transcript_analysis(
                agent,
                build_transcript_analysis_prompt(
                    transcript=transcript,
                    include_broll=include_broll,
                    clip_signals=clip_signals,
                    exclude_ranges=exclude_ranges,
                    clip_request=clip_request,
                )
            )
            analyses = [result.output]
        else:
            logger.info("Analysing transcript in %d overlapping windows", len(windows))
            analyses = await _analyze_transcript_windows(
                agent, windows, include_broll, clip_signals, exclude_ranges, clip_request
            )

        candidates: List[TranscriptSegment] = []
        for analysis in analyses:
            logger.info(
                f"AI analysis found {len(analysis.most_relevant_segments)} segments"
            )
            candidates.extend(
                _validate_segments(
                    analysis.most_relevant_segments, transcript_lines, transcript_spans
                )
            )

        # Best-first by virality (primary) then relevance (secondary), without
        # near-duplicates; then compare them all in one rerank call (calibrates
        # scores across windows, rewrites titles, drops weak picks).
        if not clip_request:
            candidates = add_signal_candidates(
                dedupe_overlapping_segments(candidates), clip_signals, transcript_lines, transcript_spans
            )
        candidates = await rerank_candidates(
            drop_excluded_segments(dedupe_overlapping_segments(candidates), exclude_ranges),
            clip_signals,
            clip_request,
        )

        # No clip-count cap: every candidate that survives the rerank is rendered.
        # Filtered again because "clip that" requests are added back here.
        validated_segments = drop_excluded_segments(
            add_requested_clips(candidates, transcript_lines, exclude_ranges), exclude_ranges
        )

        broll_opportunities = None
        if include_broll:
            broll_opportunities = [
                opportunity
                for analysis in analyses
                for opportunity in (analysis.broll_opportunities or [])
            ] or None

        final_analysis = TranscriptAnalysis(
            most_relevant_segments=validated_segments,
            summary=" ".join(
                analysis.summary.strip() for analysis in analyses if analysis.summary
            ),
            key_topics=_merge_key_topics(analyses),
            broll_opportunities=broll_opportunities,
        )

        logger.info(f"Selected {len(validated_segments)} segments for processing")
        if validated_segments:
            top = validated_segments[0]
            logger.info(
                f"Top segment - relevance: {top.relevance_score:.2f}, virality: {top.virality.total_score if top.virality else 'N/A'}"
            )

        return final_analysis

    except UnexpectedModelBehavior as e:
        # Small local models often answer in prose instead of the clip list; "Exceeded maximum retries
        # (2) for output validation" told the user nothing.
        logger.error(f"Error in transcript analysis: {e}")
        raise RuntimeError(
            "Transcript analysis failed: the AI model did not answer with a list of clips. "
            "Press Resume to try again, or pick a bigger model in Settings > AI model."
        ) from e
    except Exception as e:
        logger.error(f"Error in transcript analysis: {e}")
        raise RuntimeError(f"Transcript analysis failed: {str(e)}") from e


def get_most_relevant_parts_sync(transcript: str) -> TranscriptAnalysis:
    """Synchronous wrapper for the async function."""
    return asyncio.run(get_most_relevant_parts_by_transcript(transcript))
