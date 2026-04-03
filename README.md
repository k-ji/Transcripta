# Transcripta

Podcast transcript pipeline: fetch, transcribe, summarize, browse.

Transcripta automates the end-to-end workflow of collecting podcast episodes from RSS feeds and YouTube, transcribing audio with Whisper, generating structured summaries with LLMs, and browsing everything in a single-page viewer.

## Quick Start

```bash
git clone https://github.com/youruser/Transcripta.git
cd Transcripta
pip install -r requirements.txt
```

Open the viewer with the included sample data:

```bash
open viewer/transcripta.html
# or serve it:
python3 -m http.server 8080 -d viewer
```

Then add your own podcasts to `config/podcasts.yaml` and run the pipeline.

## Pipeline

```
config/podcasts.yaml
        |
        v
  [1] FETCH          fetch_podcasts.py / fetch_youtube.py
        |                 Download audio + metadata from RSS or YouTube
        v
  [2] TRANSCRIBE     Whisper (mlx-whisper or openai-whisper)
        |                 Audio -> timestamped transcript JSON
        v
  [3] SUMMARIZE      Ollama / OpenAI API / Claude Code
        |                 Transcript -> structured market briefing
        v
  [4] BUILD VIEWER   build_viewer.py
        |                 Database -> podcast_data.js + transcript JSONs
        v
  viewer/transcripta.html
```

## Configuration

Edit `config/podcasts.yaml` to add or remove podcasts.

**RSS feeds** (most podcasts):

```yaml
mypodcast:
  name: My Podcast
  rss_url: https://example.com/feed.xml
  has_transcripts: false   # set true if RSS includes transcript text
```

When `has_transcripts: true`, the fetcher extracts transcript text directly from the RSS entry and skips Whisper transcription.

**YouTube channels** (for shows without RSS):

```yaml
myshow:
  name: My Show
  type: youtube
  search_queries:
    - '"My Show" full episode'
  title_must_contain: [My Show]
```

YouTube episodes are fetched via `yt-dlp`. The `title_must_contain` filter prevents false matches from search results.

## Fetching

**RSS podcasts:**

```bash
# Fetch all RSS podcasts (new episodes only)
python3 scripts/fetch_podcasts.py

# Fetch a specific podcast
python3 scripts/fetch_podcasts.py --podcast oddlots

# Fetch episodes from a specific date
python3 scripts/fetch_podcasts.py --date 2026-04-01
```

**YouTube podcasts:**

```bash
# Fetch all YouTube podcasts
python3 scripts/fetch_youtube.py

# Fetch a specific show
python3 scripts/fetch_youtube.py --podcast realyield
```

Audio files are saved to `data/audio/` and metadata is stored in `data/podcasts.db`.

## Transcription

Transcripta uses OpenAI Whisper to convert audio to text. Two backends are supported:

**MLX Whisper (recommended for Apple Silicon):**

```bash
pip install mlx-whisper
python3 scripts/transcribe.py --backend mlx
```

**OpenAI Whisper (CPU/CUDA):**

```bash
pip install openai-whisper torch
python3 scripts/transcribe.py --backend openai
```

Both backends require `ffmpeg`:

```bash
# macOS
brew install ffmpeg

# Ubuntu/Debian
sudo apt install ffmpeg
```

Transcripts are saved as JSON files in `data/transcripts/{podcast_id}/` with timestamps and word-level alignment.

## Summarization

Three options for generating summaries:

**Ollama (default, local, free):**

```bash
# Install Ollama: https://ollama.ai
ollama pull llama3.1:8b

python3 scripts/summarize.py
```

**OpenAI-compatible API:**

```bash
export OPENAI_API_KEY=sk-...
python3 scripts/summarize.py --provider openai --model gpt-4o
```

**Claude Code (interactive):**

Use the included skill for Claude Code to summarize transcripts conversationally:

```bash
# Copy skill to your Claude Code commands directory
cp skills/summarize-podcasts.md .claude/commands/

# Then in Claude Code:
# /summarize-podcasts 2026-04-01
```

Each summary includes structured tags at the end:

```
SHORT_SUMMARY: 2-3 sentence summary for a portfolio manager
TICKERS: AAPL, NVDA (or NONE)
ASSETS: US Equities, Crude Oil (or NONE)
THEMES: AI Infrastructure, Geopolitics (or NONE)
```

## Viewer

The viewer is a single HTML file (`viewer/transcripta.html`) that loads episode data from `viewer/podcast_data.js` and transcript JSONs from `viewer/transcripts/`.

**Rebuild viewer data after fetching/summarizing:**

```bash
python3 scripts/build_viewer.py
```

This generates:
- `viewer/podcast_data.js` -- episode list with summaries
- `viewer/transcripts/{podcast_id}/{episode_id}.json` -- individual transcript files

**Features:**
- Channel filter bar with provider grouping
- Full-text search across titles and summaries
- Dark/light theme toggle
- Summary and transcript tabs per episode
- Keyboard navigation

**Serving remotely:**

```bash
python3 -m http.server 8080 -d viewer
```

Or point any static file server (nginx, Caddy) at the `viewer/` directory.

## Claude Code Integration

The `skills/` directory contains prompt files for Claude Code:

| File | Purpose |
|------|---------|
| `skills/summarize-podcasts.md` | Summarize unsummarized transcripts using Claude |

To install a skill:

```bash
mkdir -p .claude/commands
cp skills/summarize-podcasts.md .claude/commands/
```

Then invoke it in Claude Code with `/summarize-podcasts` or `/summarize-podcasts 2026-04-01`.

## Database

All episode data is stored in a SQLite database at `data/podcasts.db`.

**Schema:**

```sql
CREATE TABLE transcripts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    podcast_id TEXT NOT NULL,
    podcast_name TEXT,
    filename TEXT UNIQUE,
    title TEXT,
    episode_date TEXT,
    audio_url TEXT,
    content TEXT,           -- full transcript text
    word_count INTEGER,
    summary TEXT,           -- LLM-generated summary
    summary_model TEXT,     -- model used for summary
    summary_date TEXT,      -- when summary was generated
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE VIRTUAL TABLE transcripts_fts USING fts5(
    title, content, summary, podcast_name,
    content='transcripts', content_rowid='id'
);
```

**Full-text search example:**

```bash
python3 -c "
import sqlite3
conn = sqlite3.connect('data/podcasts.db')
rows = conn.execute('''
    SELECT t.podcast_name, t.title, t.episode_date
    FROM transcripts_fts fts
    JOIN transcripts t ON fts.rowid = t.id
    WHERE transcripts_fts MATCH 'inflation AND rates'
    ORDER BY t.episode_date DESC LIMIT 10
''').fetchall()
for r in rows:
    print(f'{r[2]}  {r[0]}: {r[1]}')
"
```

**Helper functions** in `scripts/podcast_db.py`:

```python
from podcast_db import get_db, add_summary, search_transcripts

# Add a summary
add_summary('episode_filename', 'Summary text...', 'model-name')

# Full-text search
results = search_transcripts('tariffs china')
```

## Project Structure

```
Transcripta/
  config/
    podcasts.yaml          # Podcast sources configuration
  scripts/
    podcast_db.py          # Database helpers
    utils.py               # Shared utilities
    fetch_podcasts.py      # RSS feed fetcher
    fetch_youtube.py       # YouTube fetcher (yt-dlp)
    transcribe.py          # Whisper transcription
    summarize.py           # LLM summarization
    build_viewer.py        # Generate viewer data files
  viewer/
    transcripta.html       # Single-page transcript browser
    podcast_data.js        # Episode data (generated)
    transcripts/           # Transcript JSONs (generated)
  skills/
    summarize-podcasts.md  # Claude Code summarization skill
  data/
    podcasts.db            # SQLite database (generated)
    transcripts/           # Raw transcript files (generated)
    audio/                 # Downloaded audio (generated)
  requirements.txt
```

## License

MIT
