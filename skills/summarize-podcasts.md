# Summarize Podcast Transcripts

> Copy this file to `.claude/commands/` to use as a Claude Code skill.

Summarize unsummarized podcast transcripts and save each summary to the database immediately after generating it.

**Database:** `data/podcasts.db`

## Arguments

If a date argument is provided (e.g. `2026-04-01`), only summarize episodes from that date. Otherwise, summarize today's unsummarized episodes.

## Steps

1. **Get unsummarized episodes** from the database:

```bash
python3 -c "
import sqlite3
conn = sqlite3.connect('data/podcasts.db')
c = conn.cursor()
c.execute('''SELECT id, podcast_id, filename, podcast_name, episode_date, title, content, word_count
FROM transcripts WHERE summary IS NULL AND word_count > 100 AND episode_date = 'DATE_HERE'
ORDER BY episode_date DESC''')
for r in c.fetchall():
    print(f'{r[0]}|{r[1]}|{r[2]}|{r[3]}|{r[4]}|{r[5]}|{r[7]}')
conn.close()
"
```

2. **For EACH episode**, one at a time:

   a. Read the transcript content from the database
   b. Choose the correct summary prompt based on podcast_id:
      - **News-style podcasts** (e.g. `wsjwhatsnews`): Use NEWS style — extract headlines, market-relevant stories, key numbers
      - **Chinese-language podcasts**: Summarize in Simplified Chinese — core points, company/industry analysis, tech/AI, macro/policy, notable views, key quotes
      - **All others**: Full analyst briefing — Top 5 Market-Relevant Takeaways, Market Views & Calls, Macro & Economics, Company & Sector Intelligence, Technology & AI, Geopolitics & Policy, Contrarian Views, Cross-Asset Links, What is Likely Wrong, Key Quotes
   c. Generate the summary
   d. **IMMEDIATELY save** to the database — do NOT batch:

```bash
python3 -c "
import sys; sys.path.insert(0, 'scripts')
from podcast_db import add_summary
add_summary('FILENAME', '''SUMMARY_TEXT_HERE''', 'claude-code')
"
```

   e. Print `Saved: FILENAME` after each save

3. At the END of each summary, always include these tags:
```
SHORT_SUMMARY: 2-3 sentence summary for a portfolio manager (always English, even for non-English podcasts)
TICKERS: comma-separated stock tickers (e.g. AAPL, NVDA) or NONE
ASSETS: comma-separated asset classes (e.g. US Equities, Crude Oil) or NONE
THEMES: comma-separated themes (e.g. AI Infrastructure, Geopolitics) or NONE
```

4. **Rebuild Transcripta viewer** after all summaries are saved:

```bash
python3 scripts/build_viewer.py
```

## Rules

- Save each summary IMMEDIATELY after generating — do NOT wait to batch
- Skip episodes with word_count < 100
- For very long transcripts (>15000 words), summarize in chunks then combine
- If saving by filename fails (e.g. special characters), save directly by ID using SQL UPDATE
- Print `Pass` when all episodes are done
