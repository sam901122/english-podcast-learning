"""Publish AI-generated learning notes for one recent BBC episode."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "site" / "data"
EPISODES_DIR = DATA_DIR / "episodes"
INDEX_FILE = DATA_DIR / "episodes.json"
SKIPPED_EPISODES_FILE = ROOT / "scripts" / "skipped_episode_ids.json"
BACKFILL_WINDOW = 10
DEFAULT_FEED_URL = "https://podcasts.files.bbci.co.uk/w13xtvrv.rss"
SPOTIFY_SHOW_ID = "2mPQrJT37b3iXf4zxlnPOD"
SPOTIFY_EMBED_URL = f"https://open.spotify.com/embed/show/{SPOTIFY_SHOW_ID}"
USER_AGENT = "english-podcast-learning-project/1.0"
DEFAULT_GEMINI_MODEL = "gemini-3.6-flash"
DEFAULT_GEMINI_WORD_FORM_MODEL = "gemini-3.6-flash"
HEARTBEAT_INTERVAL_SECONDS = 30
AI_REQUEST_TIMEOUT_MS = 120_000
SUMMARY_ZH_PREFIX = "本集 BBC 節目《What in the World》探討"
STUDY_LEVELS = {
    "practical": {
        "label": "practical",
        "levels": ["A2", "B1"],
        "guidance": "common, concrete, broadly useful words and everyday phrases",
        "vocabulary_min": 10,
        "vocabulary_max": 10,
        "phrase_count": 5,
    },
    "advanced": {
        "label": "advanced",
        "levels": ["B2", "C1", "C2"],
        "guidance": "precise, nuanced words and sophisticated phrases useful in news and discussion",
        "vocabulary_min": 10,
        "vocabulary_max": 10,
        "phrase_count": 5,
    },
    "topic": {
        "label": "topic-focused",
        "levels": ["A1", "A2", "B1", "B2", "C1", "C2"],
        "guidance": "place names and words or short terms closely tied to this episode's subject",
        "vocabulary_min": 3,
        "vocabulary_max": 15,
        "phrase_count": 0,
    },
}


def log(message: str) -> None:
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    print(f"[{timestamp}] {message}", flush=True)


def run_logged(label, operation, *args, **kwargs):
    """Report elapsed time even while a blocking operation has not returned."""
    started = time.monotonic()
    finished = threading.Event()

    def heartbeat():
        while not finished.wait(HEARTBEAT_INTERVAL_SECONDS):
            log(f"WAITING {label}; elapsed={time.monotonic() - started:.1f}s")

    log(f"START {label}")
    reporter = threading.Thread(target=heartbeat, daemon=True)
    reporter.start()
    try:
        result = operation(*args, **kwargs)
    except BaseException as error:
        finished.set()
        reporter.join()
        log(f"FAILED {label}; elapsed={time.monotonic() - started:.1f}s; "
            f"{type(error).__name__}: {error}")
        raise
    else:
        finished.set()
        reporter.join()
        log(f"DONE {label}; elapsed={time.monotonic() - started:.1f}s")
        return result


class GeminiRequestError(RuntimeError):
    """All configured Gemini request attempts have failed."""


def is_quota_exhausted(error: Exception) -> bool:
    """Require explicit quota evidence; a bare 429 can be a temporary rate limit."""
    status = getattr(error, "status_code", None) or getattr(error, "code", None)
    if isinstance(status, int) and status != 429:
        return False
    details = getattr(error, "body", None) or getattr(error, "response_json", None)
    message = f"{error} {json.dumps(details, default=str) if details else ''}".casefold()
    explicit_quota = "quota" in message and any(
        marker in message for marker in ("exceed", "exhaust", "ran out", "depleted")
    )
    daily_limit = "limit" in message and "exceed" in message and any(
        marker in message for marker in ("per day", "per_day", "perday", "daily")
    )
    short_term_limit = any(marker in message for marker in ("per minute", "per_minute", "perminute"))
    return daily_limit or (explicit_quota and not short_term_limit)


class GeminiClient:
    """Gemini operations used by the podcast pipeline."""

    def __init__(self, free_api_key: str, paid_api_key: str | None = None) -> None:
        from google import genai

        # Keep retry counts and delays under our control, including SDK retries.
        def create_client(key):
            client = genai.Client(api_key=key, http_options={
                "timeout": AI_REQUEST_TIMEOUT_MS,
                "retry_options": {"attempts": 1},
            })
            # Interactions has a separate retry implementation in google-genai.
            # Disable it too, so only our loop controls retries and waiting.
            client.interactions.sdk_configuration.retry_config.strategy = "none"
            return client

        self._free_client = create_client(free_api_key)
        self._paid_client = create_client(paid_api_key) if paid_api_key else None

    def _with_fallback(self, operation, label="AI request"):
        clients = [("free", self._free_client)]
        if self._paid_client is not None:
            clients.append(("paid", self._paid_client))
        completed_attempts = 0
        for tier_index, (tier, client) in enumerate(clients):
            for attempt in range(1, 4):
                attempt_label = f"{label}; tier={tier}; attempt={attempt}/3"
                try:
                    return run_logged(attempt_label, operation, client)
                except Exception as error:
                    completed_attempts += 1
                    if tier == "free" and is_quota_exhausted(error):
                        if self._paid_client is None:
                            raise GeminiRequestError(
                                f"Free quota exhausted after {completed_attempts} attempts; "
                                "no paid key configured"
                            ) from error
                        log(f"FALLBACK {label}; free quota exhausted; switching to paid immediately without sleeping")
                        break
                    if tier_index == len(clients) - 1 and attempt == 3:
                        raise GeminiRequestError(
                            f"Gemini failed after {completed_attempts} attempts: {error}"
                        ) from error
                    next_tier, next_attempt = (tier, attempt + 1) if attempt < 3 else ("paid", 1)
                    log(f"RETRY {label}; waiting 30s before {next_tier} attempt {next_attempt}/3")
                    time.sleep(30)

    def generate_json(self, *, prompt: str, schema: dict, model: str | None = None,
                      operation_name: str = "structured response") -> dict:
        model = model or os.getenv("ANALYSIS_MODEL", DEFAULT_GEMINI_MODEL)
        def request(client):
            response = client.interactions.create(
                model=model,
                input=prompt,
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": schema,
                },
            )
            if not response.output_text:
                raise RuntimeError("Gemini returned an empty structured response")
            return json.loads(response.output_text)

        return self._with_fallback(request, f"AI {operation_name}; model={model}")

    def transcribe(self, audio_path: Path) -> str:
        model = os.getenv("TRANSCRIPTION_MODEL", DEFAULT_GEMINI_MODEL)
        def request(client):
            uploaded = run_logged("Audio upload to Gemini", client.files.upload, file=audio_path)
            try:
                log(f"Sending transcription request; model={model}")
                response = client.interactions.create(
                    model=model,
                    input=[
                        {
                            "type": "text",
                            "text": "BBC World Service news podcast with international names and current "
                            "affairs. Transcribe all spoken English accurately. Return only "
                            "the complete verbatim transcript as plain text. Do not summarize, add headings, "
                            "identify speakers, or use Markdown.",
                        },
                        {"type": "audio", "uri": uploaded.uri, "mime_type": uploaded.mime_type},
                    ],
                )
                if not response.output_text:
                    raise RuntimeError("Gemini returned an empty transcription")
                log(f"Transcription received; characters={len(response.output_text)}")
                return response.output_text.strip()
            finally:
                try:
                    run_logged("Temporary Gemini upload cleanup", client.files.delete, name=uploaded.name)
                except Exception as error:
                    print(f"Could not delete the temporary Gemini upload: {error}")

        return self._with_fallback(request, f"AI transcription; model={model}")


def text_of(element: ET.Element | None, default: str = "") -> str:
    return (element.text or default).strip() if element is not None else default


def first_child_text(item: ET.Element, names: tuple[str, ...]) -> str:
    for child in item:
        if child.tag.split("}")[-1] in names and child.text:
            return child.text.strip()
    return ""


def episode_id(guid: str, audio_url: str) -> str:
    source = guid or audio_url
    match = re.search(r"(?:episodes/|/)([a-z0-9]{8})(?:[/?._-]|$)", source, re.I)
    return match.group(1).lower() if match else hashlib.sha256(source.encode()).hexdigest()[:16]


def parse_feed(xml_bytes: bytes) -> list[dict]:
    root = ET.fromstring(xml_bytes)
    episodes: list[dict] = []
    for item in root.findall("./channel/item"):
        enclosure = item.find("enclosure")
        audio_url = enclosure.get("url", "") if enclosure is not None else ""
        guid = text_of(item.find("guid"))
        if not audio_url:
            continue
        published_raw = text_of(item.find("pubDate"))
        try:
            published = parsedate_to_datetime(published_raw).astimezone(timezone.utc).isoformat()
        except (TypeError, ValueError):
            published = published_raw
        episodes.append(
            {
                "id": episode_id(guid, audio_url),
                "guid": guid,
                "title": text_of(item.find("title"), "Untitled episode"),
                "description": first_child_text(item, ("description", "summary")),
                "publishedAt": published,
                "bbcUrl": text_of(item.find("link")),
                "audioUrl": audio_url,
            }
        )
    return episodes


def fetch(url: str, destination: Path | None = None) -> bytes | None:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=120) as response:
        if destination is None:
            return response.read()
        with destination.open("wb") as output:
            while chunk := response.read(1024 * 1024):
                output.write(chunk)
    return None


class SpotifyEmbedDataParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._capturing = False
        self.data = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "script" and dict(attrs).get("id") == "__NEXT_DATA__":
            self._capturing = True

    def handle_data(self, data: str) -> None:
        if self._capturing:
            self.data += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._capturing:
            self._capturing = False


def find_spotify_episode_url(episode: dict) -> str:
    try:
        parser = SpotifyEmbedDataParser()
        parser.feed((fetch(SPOTIFY_EMBED_URL) or b"").decode("utf-8"))
        entity = json.loads(parser.data)["props"]["pageProps"]["state"]["data"]["entity"]
        title_matches = " ".join(entity["title"].casefold().split()) == " ".join(
            episode["title"].casefold().split()
        )
        spotify_date = entity.get("releaseDate", {}).get("isoString", "")
        date_matches = datetime.fromisoformat(spotify_date.replace("Z", "+00:00")).date() == (
            datetime.fromisoformat(episode["publishedAt"]).date()
        )
        expected_show = entity.get("relatedEntityUri") == f"spotify:show:{SPOTIFY_SHOW_ID}"
        spotify_id = entity.get("id", "")
        if title_matches and date_matches and expected_show and re.fullmatch(r"[A-Za-z0-9]+", spotify_id):
            return f"https://open.spotify.com/episode/{spotify_id}"
        print("Spotify did not return a matching latest episode; continuing without a link.")
    except Exception as error:
        print(f"Spotify lookup failed; continuing without a link: {error}")
    return ""


def load_index() -> list[dict]:
    if not INDEX_FILE.exists():
        return []
    return json.loads(INDEX_FILE.read_text(encoding="utf-8"))


def transcribe(client, audio_path: Path) -> str:
    return client.transcribe(audio_path)


def remove_advertising(client, episode: dict, transcript: str) -> str:
    schema = {
        "name": "advertising_segments",
        "strict": True,
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "segments": {
                    "type": "array",
                    "items": {"type": "string"},
                },
            },
            "required": ["segments"],
        },
    }
    prompt = f"""Identify only advertising, unrelated programme promotions, and promotional calls to action
in this podcast transcript. Return each removable passage as an EXACT, contiguous verbatim substring copied
from the transcript. Never paraphrase, correct, shorten, or include surrounding editorial content. Keep the
BBC programme introduction, presenter dialogue, interviews, news context, credits, and any passage that might
be part of the episode. When uncertain, keep it. Return an empty list when there is no clearly unrelated
promotional passage.

Episode title: {episode['title']}
BBC description: {episode['description']}

Transcript:
{transcript}
"""
    segments = client.generate_json(
        prompt=prompt, schema=schema["schema"], operation_name="advertising detection"
    )["segments"]
    cleaned = transcript
    for segment in segments:
        exact_segment = segment.strip()
        if exact_segment and exact_segment in cleaned:
            cleaned = cleaned.replace(exact_segment, "", 1)
        elif exact_segment:
            print("Ignoring an advertising segment that was not copied exactly from the transcript.")
    return re.sub(r"\s+", " ", cleaned).strip()


def summarize(client, episode: dict, transcript: str) -> dict:
    schema = {
        "name": "episode_summaries",
        "strict": True,
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "summaryZh": {"type": "string"},
                "summaryEn": {"type": "string"},
            },
            "required": ["summaryZh", "summaryEn"],
        },
    }
    prompt = f"""Summarize this BBC podcast episode accurately and concisely in two versions.
`summaryZh` MUST use Taiwan Traditional Chinese only. Never use Simplified Chinese characters or Mainland
Chinese wording anywhere in `summaryZh`. `summaryEn` must use clear, natural English.
`summaryZh` MUST begin with this exact text, character for character: {SUMMARY_ZH_PREFIX}
Continue the first sentence directly after that prefix with the episode's main topic. Do not add spaces
inside the title brackets, alter the prefix, or place any text before it.
In `summaryZh`, insert one regular half-width space at every boundary between
Chinese full-width text and half-width Latin letters or numbers (for example: "BBC 記者 Maddie").
Do not add spaces between adjacent Chinese characters. Do not invent facts.

Episode title: {episode['title']}
BBC description: {episode['description']}

Transcript:
{transcript}
"""
    return client.generate_json(prompt=prompt, schema=schema["schema"], operation_name="episode summary")


def analyze_study_level(
    client,
    transcript: str,
    study_level: str,
    excluded_words: list[str] | None = None,
) -> dict:
    config = STUDY_LEVELS[study_level]
    item_properties = {
        "word": {"type": "string"},
        "kkPhonetic": {"type": "string"},
        "partOfSpeech": {"type": "string"},
        "level": {"type": "string", "enum": config["levels"]},
        "meaningZh": {"type": "string"},
        "example": {"type": "string"},
    }
    phrase_properties = {
        "phrase": {"type": "string"},
        "highlight": {"type": "string"},
        "meaningZh": {"type": "string"},
        "example": {"type": "string"},
    }
    study_properties = {
        "vocabulary": {
            "type": "array",
            "minItems": config["vocabulary_min"],
            "maxItems": config["vocabulary_max"],
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": item_properties,
                "required": list(item_properties),
            },
        },
    }
    if config["phrase_count"]:
        study_properties["phrases"] = {
            "type": "array",
            "minItems": config["phrase_count"],
            "maxItems": config["phrase_count"],
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": phrase_properties,
                "required": list(phrase_properties),
            },
        }
    schema = {
        "name": f"{study_level}_study_set",
        "strict": True,
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": study_properties,
            "required": list(study_properties),
        },
    }
    if config["phrase_count"]:
        selection_instructions = f"""Choose exactly 10 {config['guidance']} as vocabulary, at CEFR {"-".join(config['levels'])}, and exactly
{config['phrase_count']} useful phrases at a comparable difficulty. Items may overlap with study sets created by other requests."""
        phrase_instructions = """For phrases, `phrase` is the reusable learning form and `highlight` is the exact
contiguous surface form that appears in `example` (for example, phrase `take a step back` may highlight
`taking a step back`)."""
    else:
        exclusions = ", ".join(excluded_words or []) or "(none)"
        selection_instructions = f"""Choose between {config['vocabulary_min']} and {config['vocabulary_max']} {config['guidance']}.
Use this priority and output order:
1. First include only words or short terms that are closely and specifically connected to the episode's subject.
2. Then include useful place names that appear in the transcript, such as cities, regions, countries, parks, or
   landmarks. Return every place-name item after all subject-related words.

For an everyday subject with few genuinely topic-specific terms, return a short list and do not pad it with generic
vocabulary. A vocabulary item may be a single word, a short technical term, or a proper place name. Do not return phrases.
Do not select any word already used in the practical or advanced vocabulary, including a capitalization
variant or trivial inflection. For a place name, `meaningZh` must briefly identify the place and explain its relevance
in this podcast episode, rather than merely translating its name. Excluded practical and advanced words: {exclusions}"""
        phrase_instructions = ""
    prompt = f"""Create one {config['label']} English study set from this podcast transcript.
{selection_instructions}

Every vocabulary `word` must be the exact surface form that appears in its `example`; do not convert it to
a dictionary form yet. {phrase_instructions}
Each `example` must be one complete original sentence from the transcript containing that exact word or
highlight. Do not rewrite examples and do not return multiple sentences or a paragraph.

For every word, provide its American English pronunciation in KK phonetic symbols enclosed in slashes.
Every `meaningZh` MUST use Taiwan Traditional Chinese only. Never use Simplified Chinese characters or
Mainland Chinese wording in any Chinese field. Do not invent facts, wording, words, or phrases.

Transcript:
{transcript}
"""
    return client.generate_json(
        prompt=prompt, schema=schema["schema"], operation_name=f"{study_level} study set"
    )


def analyze(client, episode: dict, transcript: str) -> dict:
    notes = summarize(client, episode, transcript)
    practical = analyze_study_level(client, transcript, "practical")
    advanced = analyze_study_level(client, transcript, "advanced")
    excluded_words = [
        item["word"]
        for study_set in (practical, advanced)
        for item in study_set["vocabulary"]
    ]
    topic = analyze_study_level(client, transcript, "topic", excluded_words)
    notes["studySets"] = {"practical": practical, "advanced": advanced, "topic": topic}
    return notes


def decide_study_words(client, items: list[dict]) -> list[dict]:
    if not items:
        return []
    count = len(items)
    schema = {
        "name": "study_word_decisions",
        "strict": True,
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "items": {
                    "type": "array",
                    "minItems": count,
                    "maxItems": count,
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "id": {"type": "integer"},
                            "word": {"type": "string"},
                            "kkPhonetic": {"type": "string"},
                        },
                        "required": ["id", "word", "kkPhonetic"],
                    },
                },
            },
            "required": ["items"],
        },
    }
    input_items = [
        {
            "id": index,
            "word": item["word"],
            "kkPhonetic": item["kkPhonetic"],
            "partOfSpeech": item["partOfSpeech"],
            "meaningZh": item["meaningZh"],
            "example": item["example"],
        }
        for index, item in enumerate(items)
    ]
    prompt = f"""Normalize the display form of exactly {count} English vocabulary items for a learner.

Return exactly one result for every input item. Preserve each integer `id` exactly and return results in
ascending `id` order. Never omit, duplicate, merge, or add an item.

For each item independently:
- Change an ordinary inflected verb to its dictionary base form.
- Change an ordinary plural count noun to singular.
- Use lowercase for an ordinary vocabulary word when it is capitalized only because it begins the example sentence.
- Preserve capitalization for proper names, acronyms, and words whose standard dictionary form requires it.
- Keep an established adjective, adverb, noun, proper name, hyphenated term, or fixed lexical form unchanged.
- Keep the original when normalization is uncertain or would make the learning item less natural in context.
- Never correct spelling, rewrite the example, change the meaning, or substitute a synonym.
- If `word` changes, return the American English KK pronunciation of the NEW word, enclosed in slashes.
- If `word` stays unchanged, copy both the original `word` and `kkPhonetic` exactly.

The JSON schema enforces the number of results. Match every result to the correct `id`.
Original word: {items[0]['word'] if count == 1 else '(see the complete item list below)'}
Input items:
{json.dumps(input_items, ensure_ascii=False, indent=2)}
"""
    try:
        payload = client.generate_json(
            prompt=prompt,
            schema=schema["schema"],
            model=os.getenv("WORD_FORM_MODEL", DEFAULT_GEMINI_WORD_FORM_MODEL),
            operation_name=f"vocabulary normalization ({count} words)",
        )
        if "items" in payload:
            decisions = payload["items"]
        elif count == 1:
            decisions = [{"id": 0, "word": payload["word"], "kkPhonetic": payload["kkPhonetic"]}]
        else:
            raise ValueError("Gemini did not return the batch items array")
        by_id = {decision["id"]: decision for decision in decisions}
        if len(decisions) != count or set(by_id) != set(range(count)):
            raise ValueError("Gemini returned missing or duplicate vocabulary IDs")
        normalized = []
        for index in range(count):
            candidate = by_id[index]["word"].strip()
            candidate_phonetic = by_id[index]["kkPhonetic"].strip()
            if not candidate or not candidate_phonetic:
                raise ValueError(f"Gemini returned an empty vocabulary decision for ID {index}")
            normalized.append({"word": candidate, "kkPhonetic": candidate_phonetic})
        return normalized
    except GeminiRequestError:
        raise
    except Exception as error:
        print(f"Batch word-form check failed; keeping all original forms: {error}")
        return [
            {"word": item["word"], "kkPhonetic": item["kkPhonetic"]}
            for item in items
        ]


def prepare_vocabulary(client, notes: dict) -> dict:
    study_sets = notes.get("studySets")
    if study_sets:
        vocabulary = [
            item
            for study_set in study_sets.values()
            for item in study_set["vocabulary"]
        ]
    else:
        vocabulary = notes.get("vocabulary", [])
    for item in vocabulary:
        item["highlight"] = item["word"]

    study_words = decide_study_words(client, vocabulary)

    for item, study_word in zip(vocabulary, study_words):
        item.update(study_word)
    return notes


def filter_topic_duplicates(notes: dict) -> dict:
    study_sets = notes.get("studySets", {})
    topic = study_sets.get("topic")
    if not topic:
        return notes
    used_words = {
        " ".join(item["word"].casefold().split())
        for study_level in ("practical", "advanced")
        for item in study_sets.get(study_level, {}).get("vocabulary", [])
    }
    topic["vocabulary"] = [
        item
        for item in topic["vocabulary"]
        if " ".join(item["word"].casefold().split()) not in used_words
    ]
    return notes


def validate_notes(notes: dict) -> None:
    for study_level, study_set in notes["studySets"].items():
        vocabulary_count = len(study_set["vocabulary"])
        phrases = study_set.get("phrases", [])
        expected_vocabulary = 3 <= vocabulary_count <= 15 if study_level == "topic" else vocabulary_count == 10
        expected_phrases = len(phrases) == 0 if study_level == "topic" else len(phrases) == 5
        if not expected_vocabulary or not expected_phrases:
            raise ValueError(f"{study_level} study set has an unexpected item count")
        for item in study_set["vocabulary"]:
            if item["highlight"].casefold() not in item["example"].casefold():
                raise ValueError(
                    f"Vocabulary highlight {item['highlight']!r} is absent from its example"
                )
        for item in phrases:
            if item["highlight"].casefold() not in item["example"].casefold():
                raise ValueError(
                    f"Phrase highlight {item['highlight']!r} is absent from its example"
                )


def save_episode(episode: dict, notes: dict, index: list[dict]) -> None:
    EPISODES_DIR.mkdir(parents=True, exist_ok=True)
    public_episode = {
        "id": episode["id"],
        "title": episode["title"],
        "description": episode["description"],
        "publishedAt": episode["publishedAt"],
        "bbcUrl": episode["bbcUrl"],
        "summaryZh": notes["summaryZh"],
        "summaryEn": notes["summaryEn"],
        "studySets": notes["studySets"],
    }
    if episode.get("spotifyUrl"):
        public_episode["spotifyUrl"] = episode["spotifyUrl"]
    detail_file = EPISODES_DIR / f"{episode['id']}.json"
    detail_file.write_text(json.dumps(public_episode, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    index[:] = [item for item in index if item.get("id") != episode["id"]]
    index_entry = {key: public_episode[key] for key in ("id", "title", "publishedAt", "bbcUrl", "summaryZh")}
    index.insert(0, index_entry)
    index.sort(key=lambda value: value.get("publishedAt", ""), reverse=True)
    INDEX_FILE.write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="Only inspect the feed")
    parser.add_argument(
        "--episode-offset",
        type=int,
        help="Process a specific RSS episode by zero-based position",
    )
    args = parser.parse_args()
    try:
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env")
    except ImportError:
        pass
    feed_url = os.getenv("PODCAST_FEED_URL", DEFAULT_FEED_URL)
    feed = parse_feed(run_logged("Fetch podcast RSS feed", fetch, feed_url) or b"")
    if not feed:
        raise RuntimeError("The podcast feed did not contain playable episodes")

    index = load_index()
    if args.episode_offset is not None:
        if args.episode_offset < 0 or args.episode_offset >= len(feed):
            raise ValueError(f"Episode offset {args.episode_offset} is outside the RSS feed")
        episode = feed[args.episode_offset]
    else:
        skipped_ids = json.loads(SKIPPED_EPISODES_FILE.read_text(encoding="utf-8"))
        excluded_ids = {item["id"] for item in index}.union(skipped_ids)
        episode = next(
            (item for item in feed[:BACKFILL_WINDOW] if item["id"] not in excluded_ids),
            None,
        )
    if episode is None:
        log(f"No eligible episode in the first {BACKFILL_WINDOW} RSS entries.")
        return 0
    log(f"New episode: {episode['title']} ({episode['id']})")
    if args.dry_run:
        return 0
    if not os.getenv("GEMINI_FREE_API_KEY"):
        raise RuntimeError("GEMINI_FREE_API_KEY is required")

    episode["spotifyUrl"] = run_logged("Spotify episode lookup", find_spotify_episode_url, episode)
    client = GeminiClient(
        os.environ["GEMINI_FREE_API_KEY"],
        os.getenv("GEMINI_PAID_API_KEY"),
    )
    with tempfile.TemporaryDirectory(prefix="english-podcast-") as temp_dir:
        audio_path = Path(temp_dir) / "episode.mp3"
        run_logged("Download episode audio", fetch, episode["audioUrl"], audio_path)
        log(f"Audio downloaded; bytes={audio_path.stat().st_size}")
        transcript = transcribe(client, audio_path)
        transcript = remove_advertising(client, episode, transcript)
        notes = analyze(client, episode, transcript)
        notes = prepare_vocabulary(client, notes)
        notes = filter_topic_duplicates(notes)
        run_logged("Validate learning notes", validate_notes, notes)
    run_logged("Save episode files", save_episode, episode, notes, index)
    log(f"Published learning notes for {episode['id']}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(run_logged("Podcast update", main))
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise
