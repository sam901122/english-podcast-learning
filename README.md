# World in Words

Daily English-learning notes generated from BBC World Service's **What in the World** podcast.

## How it works

On weekdays, GitHub Actions reads the official BBC RSS feed, processes one eligible episode,
uses Gemini to transcribe its audio and generate Traditional Chinese learning notes, then deploys the
static site to GitHub Pages. Audio and full transcripts are not committed to the repository.

## Setup

1. In the GitHub repository, open **Settings → Secrets and variables → Actions**.
2. Create repository secrets named `GEMINI_FREE_API_KEY` and `GEMINI_PAID_API_KEY`.
   Each AI operation tries the free key up to three times, then the paid key up to three times.
   Failed attempts wait 30 seconds before the next attempt, including when switching keys.
   Exception: an explicit free-quota exhaustion error skips remaining free attempts and switches
   to the paid key immediately, without sleeping. A bare 429 still uses the normal retry delay.
   Paid attempts retain the three-attempt limit and 30-second retry delay. If no paid key is
   configured, free-quota exhaustion raises an error immediately.
   Daily rate-limit errors (such as "20 requests per day") also trigger immediate paid fallback.
   Gemini HTTP requests have a 120-second timeout, and SDK-level retries are disabled.
   The SDK version is pinned because Interactions uses its own retry configuration.
   Retries stop as soon as an attempt succeeds; if all six fail, the update raises an error.
   This adds at most 150 seconds of retry waiting per operation, excluding request duration.
   For local runs without a paid key, it raises an error after three failed free attempts.
   Actions streams timestamped progress immediately: each AI operation logs its model, key tier,
   attempt number, duration, and errors, with a waiting message every 30 seconds while blocked.
   Audio download, Gemini upload/cleanup, validation, and saving are timed separately.
   Retry waits are explicitly logged. An attempt may include separate upload, generation,
   and cleanup requests, so its total duration can exceed the per-request timeout.
3. Open **Settings → Pages** and select **GitHub Actions** as the deployment source.
4. Run **Actions → Update daily podcast → Run workflow** once.

The default feed is `https://podcasts.files.bbci.co.uk/w13xtvrv.rss`. The update runs at 08:00
Asia/Taipei, Tuesday through Saturday. Both can be changed in the workflow or with the
`PODCAST_FEED_URL` environment variable.

The workflow transcribes the complete episode. Each manual or scheduled run checks the first 10
playable RSS entries in feed order against the IDs in `site/data/episodes.json`. It processes at most
one episode, starting with the newest and picking up an older missing episode once newer ones are
indexed. Add episode IDs as strings to `scripts/skipped_episode_ids.json` to exclude them from
automatic selection. Pushing code does not trigger podcast processing.

## Local feed check

```powershell
python -m pip install -r requirements.txt
python scripts/update_podcast.py --dry-run
```

To run the complete process locally, put the following in a local `.env` file and omit `--dry-run`:

```dotenv
GEMINI_FREE_API_KEY=your-free-key
GEMINI_PAID_API_KEY=your-paid-key
```

To select a specific playable RSS entry, pass its zero-based position, for example
`--episode-offset 0` for the newest episode. An explicit offset can select indexed or skipped
episodes and can reach beyond the 10-entry window. Use `--dry-run` to confirm the title before
processing, since the offset can shift when new episodes arrive.

## Attribution

This is an independent educational project and is not affiliated with the BBC. Podcast content
belongs to the BBC. The site links listeners to the official BBC episode pages and does not host
podcast audio or publish full transcripts.
