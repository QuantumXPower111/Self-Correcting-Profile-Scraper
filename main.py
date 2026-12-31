#!/usr/bin/env python3
"""
self_correcting_scraper.py

A site-agnostic profile scraper. Playwright (async) loads the page, a Mistral-backed
self-correction loop repairs broken/missing CSS selectors, and results land in CSV.

The script hardcodes no site. All site knowledge comes from TARGETS (below) or
targets.json.

Usage:
    python self_correcting_scraper.py
    python self_correcting_scraper.py --targets targets.json --out persons.csv
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import os
import re
import shutil
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

try:
    from mistralai.client import Mistral
except ImportError as exc:  # pragma: no cover
    raise SystemExit(
        "mistralai is not installed (or is too old). Run: pip install -r requirements.txt"
    ) from exc

import httpx
from dotenv import load_dotenv
from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    async_playwright,
)

# --------------------------------------------------------------------------------------
# CONFIGURATION
# --------------------------------------------------------------------------------------

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CSV_PATH = SCRIPT_DIR / "persons.csv"
DEFAULT_CACHE_PATH = SCRIPT_DIR / "selectors.json"
DEFAULT_LOG_PATH = SCRIPT_DIR / "self_correcting_scraper.log"
DEFAULT_TARGETS_PATH = SCRIPT_DIR / "targets.json"

# If targets.json exists it wins. Otherwise this list is used.
# No site URL is shipped as a default target -- fill this in yourself, e.g.:
#
# TARGETS: list[dict[str, Any]] = [
#     {
#         "url": "https://your-site.example/profile/123",
#         "site": "your-site",
#         "robots_token": "YourBot",  # optional; overrides ROBOTS_UA_TOKEN for this URL
#         "fields": {
#             "name": "h1.profile-name",
#             "headline": None,
#             "location": None,
#             "about": None,
#             "experiences": None,
#             "educations": None,
#             "skills": None,
#         },
#     },
# ]
TARGETS: list[dict[str, Any]] = []

CSV_COLUMNS: tuple[str, ...] = (
    "name",
    "headline",
    "location",
    "about",
    "profile_url",
    "email",
    "phone",
    "skills",
    "experiences_count",
    "educations_count",
    "extraction_confidence_avg",
)

MISTRAL_MODEL = os.getenv("MISTRAL_MODEL", "mistral-small-latest")
MIN_CONFIDENCE = 0.5
MAX_CORRECTIONS_PER_FIELD = 3
MAX_HTML_CHARS = 50_000
NAV_TIMEOUT_MS = 45_000
SELECTOR_TIMEOUT_MS = 5_000
MAX_LIST_ITEMS = 50
RETRY_STATUSES = {429, 503}
BACKOFF_SECONDS = (1.0, 2.0)  # applied before attempts 2 and 3
MAX_NAV_ATTEMPTS = 3

BROWSER_INSTALL_TIMEOUT_S = 900
# Tried in order when the bundled Chromium build is missing and cannot be downloaded.
FALLBACK_CHANNELS = ("chrome", "msedge")

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 "
    "SelfCorrectingScraper/1.0"
)
# Token used when matching robots.txt groups. Per-target "robots_token" overrides it,
# which is how you satisfy hosts whose robots.txt only allows named crawlers.
ROBOTS_UA_TOKEN = "SelfCorrectingScraper"

LIST_FIELDS = frozenset({"experiences", "educations", "skills"})

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
MAILTO_RE = re.compile(r"""mailto:([^"'>?\s]+)""", re.IGNORECASE)
TEL_RE = re.compile(r"""tel:([+0-9()\-.\s]{6,})""", re.IGNORECASE)

LAUNCH_ARGS = ["--no-sandbox", "--disable-dev-shm-usage"]

log = logging.getLogger("self_correcting_scraper")


# --------------------------------------------------------------------------------------
# PERSON MODEL
# --------------------------------------------------------------------------------------


@dataclass
class Person:
    name: str = ""
    headline: str = ""
    location: str = ""
    about: str = ""
    profile_url: str = ""
    experiences: list[dict] = field(default_factory=list)
    educations: list[dict] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)
    email: str = ""  # only populated when the page actually exposes one
    phone: str = ""  # same


# --------------------------------------------------------------------------------------
# LOGGING
# --------------------------------------------------------------------------------------


def configure_logging(log_path: Path) -> None:
    log.setLevel(logging.INFO)
    log.handlers.clear()

    fmt = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")

    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(fmt)
    log.addHandler(file_handler)

    console = logging.StreamHandler(sys.stderr)
    console.setLevel(logging.INFO)
    console.setFormatter(fmt)
    log.addHandler(console)


# --------------------------------------------------------------------------------------
# BROWSER BOOTSTRAP
# --------------------------------------------------------------------------------------

INSTALL_COMMAND = f"{Path(sys.executable).name} -m playwright install chromium"


def _chromium_path(playwright: Playwright) -> Path | None:
    """Path Playwright expects for its bundled Chromium, or None if unknown."""
    try:
        return Path(playwright.chromium.executable_path)
    except Exception:  # noqa: BLE001 - older builds may not expose this
        return None


async def _run_playwright_install() -> tuple[bool, str]:
    """Download the Chromium build. Returns (ok, combined_output)."""
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "playwright", "install", "chromium",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except OSError as exc:
        return False, f"could not start installer: {exc}"

    try:
        stdout, _ = await asyncio.wait_for(
            process.communicate(), timeout=BROWSER_INSTALL_TIMEOUT_S
        )
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        return False, f"installer timed out after {BROWSER_INSTALL_TIMEOUT_S}s"

    output = (stdout or b"").decode("utf-8", errors="replace").strip()
    return process.returncode == 0, output


async def ensure_chromium(playwright: Playwright, auto_install: bool) -> Path | None:
    """Make sure a usable browser exists before launch.

    Returns the missing executable path when it is still absent afterwards, so the
    caller can fall back to a system browser channel.
    """
    executable = _chromium_path(playwright)
    if executable is None or executable.exists():
        return None

    log.warning("Playwright's Chromium is not installed (expected at %s)", executable)

    if not auto_install:
        log.warning("Skipping download (--no-auto-install). Fix with: %s", INSTALL_COMMAND)
        return executable

    log.info("Downloading Chromium now; this happens once and can take a few minutes...")
    ok, output = await _run_playwright_install()
    if not ok:
        log.warning("Automatic Chromium install failed:\n%s", output or "(no output)")
        return executable

    if executable.exists():
        log.info("Chromium installed successfully")
        return None

    log.warning("Installer finished but %s is still missing", executable)
    return executable


async def launch_browser(playwright: Playwright, headless: bool) -> Browser:
    """Launch bundled Chromium, falling back to system Chrome/Edge if it is absent."""
    try:
        return await playwright.chromium.launch(headless=headless, args=LAUNCH_ARGS)
    except Exception as exc:  # noqa: BLE001 - only browser-missing is recoverable
        message = str(exc)
        if "Executable doesn't exist" not in message and "playwright install" not in message:
            raise

    for channel in FALLBACK_CHANNELS:
        log.warning("Bundled Chromium unavailable; trying installed '%s'", channel)
        try:
            browser = await playwright.chromium.launch(
                headless=headless, args=LAUNCH_ARGS, channel=channel
            )
        except Exception as exc:  # noqa: BLE001 - try the next channel
            log.info("Channel '%s' unavailable (%s)", channel, str(exc).splitlines()[0])
            continue
        log.info("Using system browser channel '%s'", channel)
        return browser

    detected = ", ".join(FALLBACK_CHANNELS)
    raise SystemExit(
        "No usable browser found. Download Playwright's Chromium with:\n"
        f"    {INSTALL_COMMAND}\n"
        f"(also tried system channels: {detected})"
    )


# --------------------------------------------------------------------------------------
# SELECTOR CACHE
# --------------------------------------------------------------------------------------


class SelectorCache:
    """Persistent selector memory keyed by 'site::field'.

    On success: hits += 1. On failure: hits -= 1, entry deleted at hits <= 0 so the
    next run asks Mistral again instead of retrying a dead selector forever.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._data: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            log.warning("Could not read selector cache %s (%s); starting empty", self._path, exc)
            return
        if isinstance(raw, dict):
            for key, entry in raw.items():
                if isinstance(entry, dict) and entry.get("selector"):
                    self._data[key] = entry

    def save(self) -> None:
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        try:
            tmp.write_text(json.dumps(self._data, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as exc:
            log.warning("Could not persist selector cache: %s", exc)

    @staticmethod
    def _key(site: str, field_name: str) -> str:
        return f"{site}::{field_name}"

    def get(self, site: str, field_name: str) -> dict[str, Any] | None:
        entry = self._data.get(self._key(site, field_name))
        if not entry:
            return None
        return dict(entry)

    def record_success(self, site: str, field_name: str, entry: dict[str, Any]) -> None:
        key = self._key(site, field_name)
        existing = self._data.get(key, {})
        existing.update(entry)
        existing["hits"] = int(existing.get("hits", 0)) + 1
        self._data[key] = existing
        self.save()

    def record_failure(self, site: str, field_name: str) -> None:
        key = self._key(site, field_name)
        entry = self._data.get(key)
        if not entry:
            return
        entry["hits"] = int(entry.get("hits", 0)) - 1
        if entry["hits"] <= 0:
            del self._data[key]
            log.info("Cache entry dropped for %s (hits exhausted)", key)
        self.save()


# --------------------------------------------------------------------------------------
# MISTRAL ORACLE
# --------------------------------------------------------------------------------------

SYSTEM_PROMPT_TEMPLATE = """You analyze HTML and return a CSS selector plus extraction strategy
that pulls the '{field}' field from a profile page. Return ONLY
valid JSON with keys:
  selector: CSS selector string
  extraction: one of 'text', 'attribute', 'list-of-text', 'html'
  attribute: attribute name if extraction == 'attribute', else null
  confidence: float 0.0-1.0
If the page genuinely does not contain the field, return
{{selector: null, extraction: null, attribute: null, confidence: 0.0}}."""

VALID_STRATEGIES = frozenset({"text", "attribute", "list-of-text", "html"})


class SelectorOracle:
    def __init__(self, api_key: str, model: str = MISTRAL_MODEL) -> None:
        self._client = Mistral(api_key=api_key)
        self._model = model

    async def suggest(self, field_name: str, html: str) -> dict[str, Any] | None:
        """Ask Mistral for a selector. Returns None on transport/parse failure."""
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT_TEMPLATE.format(field=field_name)},
            {"role": "user", "content": html},
        ]
        try:
            response = await self._complete(messages)
        except Exception as exc:
            log.warning("Mistral call failed for field '%s': %s", field_name, exc)
            return None

        text = _message_text(response)
        payload = _parse_json_object(text)
        if payload is None:
            log.warning("Mistral returned unparseable JSON for field '%s'", field_name)
            return None

        selector = payload.get("selector")
        extraction = payload.get("extraction")
        attribute = payload.get("attribute")
        try:
            confidence = float(payload.get("confidence") or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0

        if not selector or extraction not in VALID_STRATEGIES or confidence < MIN_CONFIDENCE:
            log.warning(
                "Low-confidence correction for field '%s' (confidence=%.2f, selector=%r)",
                field_name, confidence, selector,
            )
            return None

        return {
            "selector": str(selector),
            "extraction": str(extraction),
            "attribute": attribute if extraction == "attribute" else None,
            "confidence": confidence,
        }

    async def _complete(self, messages: list[dict[str, str]]) -> Any:
        chat = self._client.chat
        if hasattr(chat, "complete_async"):
            return await chat.complete_async(
                model=self._model,
                messages=messages,
                response_format={"type": "json_object"},
                temperature=0.1,
            )
        return await asyncio.to_thread(
            chat.complete,
            model=self._model,
            messages=messages,
            response_format={"type": "json_object"},
            temperature=0.1,
        )


def _message_text(response: Any) -> str:
    try:
        content = response.choices[0].message.content
    except (AttributeError, IndexError, TypeError):
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for chunk in content:
            text = getattr(chunk, "text", None)
            if isinstance(text, str):
                parts.append(text)
            elif isinstance(chunk, dict) and isinstance(chunk.get("text"), str):
                parts.append(chunk["text"])
        return "".join(parts)
    return ""


def _parse_json_object(text: str) -> dict[str, Any] | None:
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE)
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(cleaned[start : end + 1])
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None
    return None


# --------------------------------------------------------------------------------------
# ROBOTS.TXT GATE
# --------------------------------------------------------------------------------------


class RobotsGate:
    """Fetches and caches robots.txt per origin, then answers can_fetch() for URLs.

    `token` is the user-agent token matched against robots groups. Callers pass the
    per-target override when a host only whitelists named crawlers.
    """

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client
        self._parsers: dict[str, RobotFileParser | None] = {}

    @staticmethod
    def _origin(url: str) -> str:
        parsed = urlparse(url)
        return f"{parsed.scheme}://{parsed.netloc}"

    async def _parser_for(self, origin: str) -> RobotFileParser | None:
        if origin in self._parsers:
            return self._parsers[origin]

        robots_url = f"{origin}/robots.txt"
        parser: RobotFileParser | None = None
        try:
            response = await self._client.get(robots_url, follow_redirects=True, timeout=15.0)
            if response.status_code == 200:
                parser = RobotFileParser()
                parser.set_url(robots_url)
                parser.parse(response.text.splitlines())
                log.info("robots.txt loaded from %s", robots_url)
            elif response.status_code in (401, 403):
                parser = RobotFileParser()
                parser.set_url(robots_url)
                parser.parse(["User-agent: *", "Disallow: /"])
                log.warning(
                    "robots.txt at %s returned %s; treating as disallow-all",
                    robots_url, response.status_code,
                )
            else:
                log.info("robots.txt at %s returned %s; assuming allow", robots_url,
                         response.status_code)
        except httpx.HTTPError as exc:
            log.warning("robots.txt fetch failed for %s (%s); assuming allow", robots_url, exc)

        self._parsers[origin] = parser
        return parser

    async def allowed(self, url: str, token: str = ROBOTS_UA_TOKEN) -> tuple[bool, str]:
        parser = await self._parser_for(self._origin(url))
        if parser is None:
            return True, "no robots.txt"
        if parser.can_fetch(token, url) or parser.can_fetch(USER_AGENT, url):
            return True, "allowed"
        return False, "disallowed by robots.txt"

    async def crawl_delay(self, url: str, token: str = ROBOTS_UA_TOKEN) -> float:
        parser = await self._parser_for(self._origin(url))
        if parser is None:
            return 0.0
        delay = parser.crawl_delay(token) or parser.crawl_delay("*")
        return float(delay or 0.0)


# --------------------------------------------------------------------------------------
# EXTRACTION PRIMITIVES
# --------------------------------------------------------------------------------------


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    text = re.sub(r"[ \t\u00a0]+", " ", value).strip()
    return text or None


async def extract_with_selector(page: Page, entry: dict[str, Any]) -> Any:
    """Run one extraction strategy. Returns None on any failure or empty result."""
    selector = entry.get("selector")
    if not selector:
        return None
    strategy = entry.get("extraction") or "text"
    attribute = entry.get("attribute")

    try:
        locator = page.locator(selector)

        if strategy == "attribute":
            if not attribute:
                return None
            return _clean(await locator.first.get_attribute(attribute, timeout=SELECTOR_TIMEOUT_MS))

        if strategy == "list-of-text":
            count = await locator.count()
            if count == 0:
                return None
            values: list[str] = []
            for index in range(min(count, MAX_LIST_ITEMS)):
                try:
                    text = _clean(await locator.nth(index).inner_text(timeout=SELECTOR_TIMEOUT_MS))
                except Exception:
                    continue
                if text:
                    values.append(text)
            return values or None

        if strategy == "html":
            return _clean(await locator.first.inner_html(timeout=SELECTOR_TIMEOUT_MS))

        return _clean(await locator.first.inner_text(timeout=SELECTOR_TIMEOUT_MS))
    except Exception:
        return None


def condense_html(html: str) -> str:
    """Shrink HTML for the model: drop scripts/styles/comments, cap at MAX_HTML_CHARS."""
    html = re.sub(r"(?is)<script\b.*?</script>", "", html)
    html = re.sub(r"(?is)<style\b.*?</style>", "", html)
    html = re.sub(r"(?is)<!--.*?-->", "", html)
    html = re.sub(r"[ \t]{2,}", " ", html)
    html = re.sub(r"\n\s*\n+", "\n", html)
    if len(html) > MAX_HTML_CHARS:
        html = html[:MAX_HTML_CHARS] + "\n<!-- truncated -->"
    return html


def apply_value(person: Person, field_name: str, value: Any, strategy: str) -> None:
    if field_name in ("experiences", "educations"):
        if isinstance(value, str):
            setattr(person, field_name,
                    [{"html": value}] if strategy == "html" else [{"text": value}])
        elif isinstance(value, list):
            items: list[dict] = []
            for item in value:
                if isinstance(item, dict):
                    items.append(item)
                elif isinstance(item, str) and item.strip():
                    items.append({"html": item} if strategy == "html" else {"text": item})
            setattr(person, field_name, items)
        return

    if field_name == "skills":
        if isinstance(value, str):
            parts = [part.strip() for part in re.split(r"[,;\n|]", value) if part.strip()]
            setattr(person, field_name, parts)
        elif isinstance(value, list):
            setattr(person, field_name, [str(item).strip() for item in value if str(item).strip()])
        return

    if isinstance(value, list):
        value = "\n".join(str(item) for item in value)
    setattr(person, field_name, str(value).strip())


async def resolve_field(
    page: Page,
    html_for_model: str,
    site: str,
    field_name: str,
    initial_selector: str | None,
    cache: SelectorCache,
    oracle: SelectorOracle,
) -> tuple[Any, str, list[float]]:
    """Resolve one field. Returns (value, strategy, confidences_used).

    value is None when the field is a miss.
    """
    confidences: list[float] = []
    candidate: dict[str, Any] | None = None
    candidate_from_cache = False

    if initial_selector:
        candidate = {"selector": initial_selector, "extraction": "text", "attribute": None}
    else:
        cached = cache.get(site, field_name)
        if cached:
            candidate = cached
            candidate_from_cache = True
            log.info("Using cached selector for %s::%s", site, field_name)

    corrections = 0
    while True:
        if candidate:
            value = await extract_with_selector(page, candidate)
            if value:
                if candidate_from_cache:
                    cache.record_success(site, field_name, candidate)
                if candidate.get("confidence") is not None:
                    confidences.append(float(candidate["confidence"]))
                return value, candidate.get("extraction") or "text", confidences
            if candidate_from_cache:
                cache.record_failure(site, field_name)
                candidate_from_cache = False
            else:
                log.info("Configured selector failed for %s::%s", site, field_name)

        if corrections >= MAX_CORRECTIONS_PER_FIELD:
            log.warning("Field '%s' on %s: %d corrections exhausted, skipping",
                        field_name, site, MAX_CORRECTIONS_PER_FIELD)
            return None, "", confidences

        corrections += 1
        log.warning("Asking Mistral for '%s' on %s (correction %d/%d)",
                    field_name, site, corrections, MAX_CORRECTIONS_PER_FIELD)
        suggestion = await oracle.suggest(field_name, html_for_model)
        if not suggestion:
            continue

        cache.record_success(site, field_name, suggestion)
        candidate = suggestion
        candidate_from_cache = True


# --------------------------------------------------------------------------------------
# NAVIGATION
# --------------------------------------------------------------------------------------


class RetryableStatus(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status


async def goto_with_retry(page: Page, url: str) -> None:
    last_error: Exception | None = None
    for attempt in range(1, MAX_NAV_ATTEMPTS + 1):
        try:
            response = await page.goto(url, wait_until="networkidle", timeout=NAV_TIMEOUT_MS)
            if response is not None and response.status in RETRY_STATUSES:
                raise RetryableStatus(response.status)
            return
        except Exception as exc:  # noqa: BLE001 - classified immediately below
            last_error = exc
            retryable = (
                isinstance(exc, RetryableStatus)
                or "net::" in str(exc)
                or "Timeout" in type(exc).__name__
            )
            if attempt >= MAX_NAV_ATTEMPTS or not retryable:
                break
            delay = BACKOFF_SECONDS[min(attempt - 1, len(BACKOFF_SECONDS) - 1)]
            log.warning("Navigation attempt %d/%d failed for %s (%s); retrying in %.0fs",
                        attempt, MAX_NAV_ATTEMPTS, url, exc, delay)
            await asyncio.sleep(delay)
    raise RuntimeError(f"navigation failed for {url}: {last_error}")


# --------------------------------------------------------------------------------------
# CONTACT SWEEP
# --------------------------------------------------------------------------------------


def harvest_contacts(html: str, person: Person) -> None:
    """Fill email/phone only if the page genuinely exposes them."""
    if not person.email:
        match = MAILTO_RE.search(html)
        if match:
            person.email = match.group(1).strip()
        else:
            match = EMAIL_RE.search(html)
            if match:
                person.email = match.group(0).strip()

    if not person.phone:
        match = TEL_RE.search(html)
        if match:
            person.phone = re.sub(r"[^\d+]", "", match.group(1))


# --------------------------------------------------------------------------------------
# PER-TARGET PIPELINE
# --------------------------------------------------------------------------------------


def site_key(target: dict[str, Any]) -> str:
    explicit = target.get("site")
    if explicit:
        return str(explicit)
    host = urlparse(str(target.get("url", ""))).netloc.lower()
    return host[4:] if host.startswith("www.") else host


async def process_target(
    context: BrowserContext,
    target: dict[str, Any],
    cache: SelectorCache,
    oracle: SelectorOracle,
    gate: RobotsGate,
    writer: csv.DictWriter,
    stats: dict[str, int],
) -> None:
    url = str(target.get("url") or "").strip()
    if not url:
        log.warning("Target without a url skipped")
        stats["targets_skipped"] += 1
        return

    site = site_key(target)
    person = Person(profile_url=url)
    confidences: list[float] = []
    robots_token = str(target.get("robots_token") or ROBOTS_UA_TOKEN)

    allowed, reason = await gate.allowed(url, robots_token)
    if not allowed:
        log.warning("ABORT %s -- %s", url, reason)
        stats["targets_aborted"] += 1
        _write_row(writer, person, confidences)
        return

    delay = await gate.crawl_delay(url, robots_token)
    if delay:
        log.info("Honoring crawl-delay of %.0fs for %s", delay, site)
        await asyncio.sleep(delay)

    page = await context.new_page()
    try:
        log.info("Fetching %s (robots token: %s)", url, robots_token)
        await goto_with_retry(page, url)
        html = await page.content()
        html_for_model = condense_html(html)

        fields: dict[str, Any] = target.get("fields") or {}
        if not fields:
            log.warning("Target %s has no field map", url)

        for field_name, initial_selector in fields.items():
            if not hasattr(person, field_name):
                log.warning("Unknown field '%s' in target %s", field_name, url)
                continue
            value, strategy, used_confidences = await resolve_field(
                page, html_for_model, site, field_name,
                str(initial_selector) if initial_selector else None,
                cache, oracle,
            )
            if value is None:
                stats[f"miss::{field_name}"] = stats.get(f"miss::{field_name}", 0) + 1
                continue
            confidences.extend(used_confidences)
            apply_value(person, field_name, value, strategy)
            stats["fields_extracted"] += 1

        harvest_contacts(html, person)

        stats["targets_ok"] += 1
        _write_row(writer, person, confidences)
        log.info("Done %s (name=%r, %d field(s) extracted)",
                 url, person.name, stats["fields_extracted"])
    except Exception as exc:  # noqa: BLE001 - one bad target must not kill the run
        stats["targets_failed"] += 1
        log.warning("Target failed %s: %s", url, exc)
        _write_row(writer, person, confidences)
    finally:
        await page.close()


def _write_row(writer: csv.DictWriter, person: Person, confidences: Iterable[float]) -> None:
    values = list(confidences)
    writer.writerow(
        {
            "name": person.name,
            "headline": person.headline,
            "location": person.location,
            "about": person.about,
            "profile_url": person.profile_url,
            "email": person.email,
            "phone": person.phone,
            "skills": "; ".join(person.skills),
            "experiences_count": len(person.experiences),
            "educations_count": len(person.educations),
            "extraction_confidence_avg": round(sum(values) / len(values), 3) if values else 0.0,
        }
    )


# --------------------------------------------------------------------------------------
# TARGET LOADING / CLI
# --------------------------------------------------------------------------------------


def load_targets(explicit_path: Path | None) -> list[dict[str, Any]]:
    path = explicit_path or DEFAULT_TARGETS_PATH
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise SystemExit(f"{path} is not valid JSON: {exc}") from exc
        if isinstance(data, dict):
            data = data.get("targets", [])
        if not isinstance(data, list):
            raise SystemExit(f"{path} must contain a list of targets")
        log.info("Loaded %d target(s) from %s", len(data), path)
        return [item for item in data if isinstance(item, dict)]

    if TARGETS:
        log.info("Loaded %d target(s) from the in-script TARGETS list", len(TARGETS))
        return list(TARGETS)

    raise SystemExit(
        "No targets configured. Fill in the TARGETS list at the top of the script, "
        f"or create {DEFAULT_TARGETS_PATH.name}."
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Self-correcting profile scraper")
    parser.add_argument("--targets", type=Path, default=None, help="Path to targets.json")
    parser.add_argument("--out", type=Path, default=DEFAULT_CSV_PATH, help="CSV output path")
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE_PATH, help="Selector cache path")
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG_PATH, help="Log file path")
    parser.add_argument("--headful", action="store_true", help="Show the browser window")
    parser.add_argument(
        "--no-auto-install",
        action="store_true",
        help="Do not download Chromium automatically when it is missing",
    )
    return parser.parse_args(argv)


# --------------------------------------------------------------------------------------
# MAIN
# --------------------------------------------------------------------------------------


async def run(args: argparse.Namespace) -> int:
    load_dotenv()
    api_key = os.getenv("MISTRAL_API_KEY")
    if not api_key:
        raise SystemExit("MISTRAL_API_KEY missing. Put it in .env next to this script.")

    configure_logging(args.log)
    targets = load_targets(args.targets)
    cache = SelectorCache(args.cache)
    oracle = SelectorOracle(api_key)

    stats: dict[str, int] = {
        "targets_ok": 0,
        "targets_failed": 0,
        "targets_aborted": 0,
        "targets_skipped": 0,
        "fields_extracted": 0,
    }

    async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}) as client:
        gate = RobotsGate(client)

        with open(args.out, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS, extrasaction="ignore")
            writer.writeheader()

            async with async_playwright() as playwright:
                await ensure_chromium(playwright, auto_install=not args.no_auto_install)
                browser = await launch_browser(playwright, headless=not args.headful)
                context = await browser.new_context(
                    user_agent=USER_AGENT,
                    viewport={"width": 1280, "height": 900},
                )
                await context.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                )
                try:
                    for target in targets:
                        await process_target(context, target, cache, oracle, gate, writer, stats)
                finally:
                    await browser.close()

    log.info(
        "Run complete: %d ok, %d failed, %d aborted by robots, %d skipped, "
        "%d field(s) extracted -> %s",
        stats["targets_ok"], stats["targets_failed"], stats["targets_aborted"],
        stats["targets_skipped"], stats["fields_extracted"], args.out,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        log.info("Interrupted by user")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
