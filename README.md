<div align="center">

# Self-Correcting Profile Scraper

[![Python](https://img.shields.io/badge/Python-3.10+-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Playwright](https://img.shields.io/badge/Playwright-2EAD33?style=for-the-badge&logo=playwright&logoColor=white)](https://playwright.dev/)
[![Mistral AI](https://img.shields.io/badge/Mistral_AI-FA520F?style=for-the-badge&logo=mistralai&logoColor=white)](https://mistral.ai/)
[![License](https://img.shields.io/badge/License-MIT-green?style=for-the-badge)](LICENSE)

**A site-agnostic profile scraper powered by Playwright and Mistral AI.**  
Automatically repairs broken or missing CSS selectors and exports structured profile data to CSV—with zero site-specific logic hardcoded into the script.

</div>

---

## 📖 Overview

```text
targets.json ──► Playwright ──► Selector ──► Extraction
   (load)            │         (Mistral)      (Person)
                     │             │
                     ▼             ▼
                robots.txt   selectors.json
                   gate       (hit cache)
```

### How the Self-Correction Loop Works

1. **Page Load:** Navigates to the URL via `goto_with_retry` (up to 3 attempts with backoff on HTTP `429`/`503`).
2. **Field Resolution:** For each field in the target's `fields` map:
   - Tries your **configured selector** first, then the **cached selector**, and finally **Mistral AI**.
   - On a miss, sends condensed HTML + the field name to Mistral, receiving `{selector, extraction, attribute, confidence}`.
   - Saves the new selector in `selectors.json` (keyed by `site::field`) and retries extraction.
   - Caps retries at **3 correction attempts per field per page**.
3. **Export:** Populates a `Person` object, sweeps `mailto:` / `tel:` links, and appends one row to `persons.csv`.

> **Cross-Run Memory (`selectors.json`):**  
> Each cached selector tracks a `hits` counter—incrementing on success and decrementing on failure. When `hits <= 0`, the entry is automatically purged so Mistral re-learns it on the next run instead of reusing a dead selector.

### The `Person` Model

| CSV Column | Data Type | Source / Behavior |
| :--- | :--- | :--- |
| `name`, `headline`, `location`, `about` | `str` | Selector extraction |
| `profile_url` | `str` | Target URL |
| `experiences`, `educations` | `list[dict]` | Selector extraction (exported as `*_count` in CSV) |
| `skills` | `list[str]` | Selector extraction (joined by `; `) |
| `email`, `phone` | `str` | **Only** populated if exposed on the page (`mailto:` / `tel:` / regex) |

---

## 🚀 Quick Start

### 1. Install Dependencies

```bash
python -m venv .venv
.venv\Scripts\activate          # macOS/Linux: source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m playwright install chromium
```

<details>
<summary><strong>View <code>requirements.txt</code></strong></summary>

```text
playwright>=1.44
mistralai>=2.0
python-dotenv>=1.0
httpx>=0.27
```

*Note: Chromium (~150 MB) downloads once on setup. If the download fails, Playwright falls back to a system Chrome/Edge installation.*

</details>

---

### 2. Configure `.env`

Create a `.env` file in the same directory as `self_correcting_scraper.py` using a key from the [Mistral Console](https://console.mistral.ai "Mistral AI Console"):

```dotenv
MISTRAL_API_KEY=your-key-here

# Optional model override
MISTRAL_MODEL=mistral-small-latest
```

Verify that your environment loads the key properly:

```bash
python -c "import os, dotenv; dotenv.load_dotenv(); k=os.getenv('MISTRAL_API_KEY'); print('Key loaded:', bool(k), '| Length:', len(k or ''))"
```

---

### 3. Configure `targets.json`

Define the profile URLs and fields you want to extract:

```json
[
  {
    "url": "https://your-site.example/profile/123",
    "site": "your-site",
    "fields": {
      "name": "h1.profile-name",
      "headline": null,
      "location": null,
      "about": null,
      "experiences": null,
      "educations": null,
      "skills": null
    }
  }
]
```

* **Selector values:** Provide a CSS selector string to try first, or set to `null` to have Mistral discover it immediately.
* **Supported fields:** `name`, `headline`, `location`, `about`, `experiences`, `educations`, `skills`, `email`, `phone`.
* **Contact fields:** `email` and `phone` are swept automatically from `mailto:` / `tel:` links—only add them to `fields` if you want to pin a specific selector.
* **Optional keys:** Omit `site` to default to the URL's hostname. Add `"robots_token"` to override the default User-Agent token for a specific target.

---

### 4. Run the Scraper

```bash
# Standard headless run (reads targets.json -> writes persons.csv)
python self_correcting_scraper.py

# Watch the browser live
python self_correcting_scraper.py --headful

# Custom file paths
python self_correcting_scraper.py --targets my-targets.json --out persons.csv

# Isolated batch run with dedicated logs and cache
python self_correcting_scraper.py \
  --out ./runs/b1.csv \
  --cache ./runs/b1.selectors.json \
  --log ./runs/b1.log
```

> **Note:** Positional URL arguments (e.g., `python self_correcting_scraper.py https://example.com`) are not supported. All URLs must be configured in `targets.json` or the in-script `TARGETS` list.

#### CLI Flags

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--targets PATH` | `targets.json` | Path to target configuration JSON |
| `--out PATH` | `persons.csv` | Output CSV file path |
| `--cache PATH` | `selectors.json` | Persistent selector cache path |
| `--log PATH` | `self_correcting_scraper.log` | Execution log file path |
| `--headful` | `False` (headless) | Launch Chromium with a visible UI window |
| `--no-auto-install` | `False` | Skip automatic Chromium download if missing |
| `--help` | — | Display CLI help menu |

---

### 5. Inspect Output (`persons.csv`)

Exported in **UTF-8 with BOM** so Microsoft Excel opens special characters cleanly:

| Column | Description |
| :--- | :--- |
| `name`, `headline`, `location`, `about` | Extracted profile text |
| `profile_url` | Source URL from `targets.json` |
| `email`, `phone` | Extracted or swept contact info (blank if absent) |
| `skills` | Semicolon-separated list (`Python; SQL; Playwright`) |
| `experiences_count`, `educations_count` | Item counts for extracted experience/education entries |
| `extraction_confidence_avg` | Mean confidence score across **Mistral-suggested** selectors (`0.0` if only manual selectors were used) |

*Every target produces exactly one CSV row—even if skipped by `robots.txt` or failed during navigation—keeping row counts predictable.*

---

## 🔧 Common Operations

* **Reset one field:** Delete its `"site::field"` block inside `selectors.json`.
* **Reset all learned selectors:** Delete `selectors.json` (`rm selectors.json` or `del selectors.json`).
* **Force re-learning on next miss:** Set `"hits": 1` on a cached entry in `selectors.json`; a single failed lookup will evict it and trigger Mistral.
* **Test locally:** Point a target URL at a local HTML fixture (`file:///...`) with all fields set to `null` to watch Mistral learn selectors in a single pass.

---

## ⚠️ Responsible Use

> **Read Before Running:**  
> This tool is site-agnostic and can extract structured profile data from any page you point it at, including platforms whose Terms of Service prohibit automated scraping.

* **Permitted Use:** Self-auditing your own public profiles, scraping sites/test fixtures you own, academic research with documented consent/IRB approval, or sites whose `robots.txt` and Terms explicitly permit automated access.
* **Prohibited Use:** Scraping platforms that ban automated collection (such as LinkedIn under Section 8.2 of its User Agreement), spoofing crawler tokens (e.g., setting `robots_token: "LinkedInBot"`), or harvesting personal contact/employment data without authorization.
* **Built-in Safeguards:** `robots.txt` acts as a hard gate—disallowed URLs abort immediately with a `WARNING`, `Crawl-delay` directives are honored, and HTTP `401`/`403` responses on `robots.txt` fail closed (`Disallow: /`).

---

## 📋 Technical Reference

### Architecture

```text
run() ──► load_targets()  ◄── targets.json or TARGETS
      ──► SelectorCache   ◄── selectors.json (hits up/down)
      ──► SelectorOracle  ◄── Mistral Chat API
      ──► RobotsGate      ◄── Per-origin robots.txt (fail-closed)
      ──► Browser Loop    ──► process_target() ──► CSV Row
```

### Cache Entry Format (`selectors.json`)

```json
{
  "your-site::headline": {
    "selector": "div.profile-headline",
    "extraction": "text",
    "attribute": null,
    "confidence": 0.92,
    "hits": 3
  }
}
```

* **Supported extraction strategies:** `text` (default), `attribute` (requires `attribute` name), `list-of-text`, and `html`.
* **Resilience:** Per-target `try/except` isolation ensures one failed page never halts a batch run. Page HTML is never written to logs.

---

## 📜 License

Distributed under the **MIT License**. See [`LICENSE`](LICENSE) for details.
