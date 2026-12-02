# INTHEKNOW

Feed scraper behind **AiTribe Wire**, the AI content aggregator for AiTribe at TribeHouse.

- `sources.json` lists every feed (news, blogs and newsletters, podcasts, YouTube channels, Reddit, Bluesky, Hacker News, Mastodon). Add a source by adding a line. `"filter": true` keeps only AI-related posts from a general feed; `"limit"` caps items per run (default 8).
- `fetch.py` reads every feed, keeps the last 21 days, pulls attributed quotes from article text, and writes `data/items.json`.
- `.github/workflows/fetch.yml` runs it every 3 hours and commits the result. Run it by hand from the Actions tab with "Run workflow".
- A weekday Claude task copies `data/items.json` into the AiTribe Wire page. Starred items, notes, quotes and drafts live in the page itself, not here.

X (Twitter) is not scraped: its terms forbid it.
