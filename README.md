# World in Words

Daily English-learning notes generated from BBC World Service's **What in the World** podcast.

## How it works

On weekdays, GitHub Actions reads the official BBC RSS feed, processes one eligible episode,
uses Gemini to transcribe its audio and generate Traditional Chinese learning notes, then deploys the
static site to GitHub Pages. Audio and full transcripts are not committed to the repository.

## Setup

1. In the GitHub repository, open **Settings → Secrets and variables → Actions**.
2. Create repository secrets named `GEMINI_FREE_API_KEY` and `GEMINI_PAID_API_KEY`.
   Each Gemini operation tries the free key up to three times, waiting 30 seconds between failures.
   After three failures it switches immediately to the paid key for up to three attempts, also
   30 seconds apart. If those fail, the entire flow exits with an error before saving notes.
   This policy applies to all operation errors, including invalid or empty model responses.
   Each new operation starts with the free key again. Each HTTP request has a 180-second timeout;
   SDK retries are disabled so provider `Retry-After` headers cannot cause hidden long sleeps.
   Transcription attempts include upload and best-effort cleanup, so an attempt can contain
   multiple HTTP requests. Cleanup failures are logged without retrying successful generation.
3. Open **Settings → Pages** and select **GitHub Actions** as the deployment source.
4. Run **Actions → Update daily podcast → Run workflow** once.

The default feed is `https://podcasts.files.bbci.co.uk/w13xtvrv.rss`. The update is scheduled at 06:05 and 08:05
Asia/Taipei, Tuesday through Saturday. Both can be changed in the workflow or with the
`PODCAST_FEED_URL` environment variable.

The workflow transcribes the complete episode. Each manual or scheduled run checks the first 10
playable RSS entries in feed order against the IDs in `site/data/episodes.json`. It processes at most
one episode, starting with the newest and picking up an older missing episode once newer ones are
indexed. Add episode IDs as strings to `scripts/skipped_episode_ids.json` to exclude them from
automatic selection. Pushing code does not trigger podcast processing.

Logs stream immediately and include UTC timestamps, run identity, pipeline stages, models, key
tier (never the key), attempt counts, durations, provider errors, available request IDs and
Retry-After headers, and fallback decisions. Prompts, audio and transcripts are not deliberately
logged. Error messages are capped and API keys are redacted. The workflow preserves the log as
a `podcast-diagnostics` artifact for 14 days, including on failure. The Gemini SDK is pinned
because its Interactions retry configuration differs from the Files API; transport tests guard
against hidden retries when upgrading it.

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
