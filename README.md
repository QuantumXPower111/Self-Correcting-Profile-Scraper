# Self-Correcting-Profile-Scraper
A site-agnostic profile scraper. Playwright loads a page, a Mistral-backed self-correction loop repairs broken or missing CSS selectors, and the result lands in CSV. Nothing about any site is baked into the logic — all site knowledge lives in `targets.json`.
