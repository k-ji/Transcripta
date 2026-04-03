#!/usr/bin/env python3
"""
Podcast Transcript Summarizer

Summarizes podcast transcripts using Ollama (default) or any OpenAI-compatible API.

Usage:
    python summarize.py                         # Summarize today's episodes (Ollama)
    python summarize.py --all                   # Summarize all unsummarized
    python summarize.py --date 2024-01-15       # Summarize specific date
    python summarize.py --podcast oddlots       # Summarize specific podcast
    python summarize.py --limit 10              # Limit to 10 episodes
    python summarize.py --model llama3:70b      # Use specific model
    python summarize.py --oldest-first          # Process oldest first
    python summarize.py --stats                 # Show summary statistics
    python summarize.py --list                  # List podcasts with status

Environment variables for OpenAI-compatible API:
    SUMMARIZE_API_BASE   Base URL (default: http://localhost:11434/v1 for Ollama)
    SUMMARIZE_API_KEY    API key (default: 'ollama')
    SUMMARIZE_MODEL      Model name (default: qwen2.5:32b-instruct)
"""

import os
import sys
import argparse
from pathlib import Path
from datetime import datetime

# Ensure utils is importable
sys.path.insert(0, str(Path(__file__).parent))

from podcast_db import (
    get_db_connection, init_db, DB_PATH, summary_stats
)

# --- Model Settings ---
DEFAULT_MODEL = 'qwen2.5:32b-instruct'

# --- Prompt Templates ---

SYSTEM_PROMPT = """You are an analyst preparing a briefing for a Portfolio Manager focused on macro and equities."""

# Podcast IDs that use the news-style prompt
WSJ_PODCASTS = {'wsjwhatsnews', 'wsjtechnewsbriefing', 'wsjopinionpotomacwat', 'wsjstakeontheweek'}

# Chinese-language podcasts -- summarize in Simplified Chinese
CHINESE_PODCASTS = {'101'}

NEWS_SUMMARY_PROMPT = """Summarize this news podcast transcript. Extract the key stories and their market relevance.

TRANSCRIPT:
{transcript}

---

## Headlines
- List each news story covered (one line each)

## Market-Relevant Stories (expand only the ones that matter)
For each story with market impact:
- **What happened**: the facts
- **Why it matters**: market/economic implications
- **Tickers/sectors affected**: if any

## Key Numbers
- Specific data points, figures, percentages mentioned

Rules:
- Be concise — these are news briefings, not deep dives
- Focus on facts, not commentary
- Skip human interest / filler stories unless they signal something bigger

## REQUIRED: Tags & Short Summary (output at the END)
```
SHORT_SUMMARY: 2-3 sentence summary of the episode for a portfolio manager (English even for Chinese podcasts)
TICKERS: comma-separated stock tickers mentioned (e.g. AAPL, NVDA, META) or NONE
ASSETS: comma-separated asset classes discussed (e.g. US Equities, Crude Oil, Treasuries) or NONE
THEMES: comma-separated key themes (e.g. AI Infrastructure, Geopolitics, Private Credit) or NONE
```"""

CHINESE_SUMMARY_PROMPT = """用简体中文总结这个播客的内容。提取对投资者和科技行业从业者有价值的信息。

TRANSCRIPT:
{transcript}

---

## 核心要点（最重要的3-5个）
- 每个要点需包含：观点是什么、为什么重要

## 公司与行业分析
- 提到的具体公司（用$TICKER标注）
- 业绩、估值、竞争格局
- 行业趋势与变化

## 技术与AI
- 产品/模型进展
- 应用趋势与商业化
- 基础设施（芯片、云、数据中心）

## 宏观与政策
- 相关经济/政策信号
- 中美关系、地缘政治

## 值得关注的观点
- 非共识或逆向思维
- 被低估的风险

## 关键引用
- 1-3句原文引用

规则：
- 信息密度高，不要啰嗦
- 不要遗漏重要细节
- 用简体中文输出

## REQUIRED: Tags & Short Summary (output at the END, in English)
```
SHORT_SUMMARY: 2-3 sentence summary of the episode for a portfolio manager (always English)
TICKERS: comma-separated stock tickers mentioned (e.g. AAPL, NVDA, META) or NONE
ASSETS: comma-separated asset classes discussed (e.g. US Equities, Crude Oil, Treasuries) or NONE
THEMES: comma-separated key themes (e.g. AI Infrastructure, Geopolitics, Private Credit) or NONE
```"""

SUMMARY_PROMPT = """Extract information from this podcast transcript WITHOUT losing detail, but also identify what actually matters for markets.

TRANSCRIPT:
{transcript}

---

## 1. Top 5 Market-Relevant Takeaways (MOST IMPORTANT)
- Rank the 5 most important insights
- Each must include:
  - What the view is
  - Why it matters for markets
  - Time horizon (short / medium / long)

---

## 2. Market Views & Calls
- Directional views (rates, equities, FX, commodities)
- Price targets, levels, ranges
- Timeframes
- Bull vs bear cases

---

## 3. Macro & Economics
- Data (actual vs expected)
- Policy signals (Fed, fiscal)
- Growth / inflation narratives
- Liquidity dynamics (if mentioned or implied)

---

## 4. Company & Sector Intelligence
- Companies ($TICKER)
- Earnings / guidance
- Sector rotation / relative value
- Capex trends (important for AI)

---

## 5. Technology & AI
- Product / model developments
- Adoption trends
- Infrastructure (chips, cloud, data centers)
- Monetization vs hype gap

---

## 6. Geopolitics & Policy
- Trade, tariffs, sanctions
- Elections / policy shifts
- US-China / global dynamics

---

## 7. Contrarian or Non-Consensus Views
- Explicit contrarian views
- OR implicit ones inferred from discussion

---

## 8. Cross-Asset / Cross-Theme Links (CRITICAL)
- Explicitly connect:
  - macro -> equities
  - AI capex -> earnings / margins
  - rates -> sector performance
- Highlight second-order effects

---

## 9. What is Likely Wrong / Weak
- Challenge assumptions
- Identify overconfidence or missing risks

---

## 10. Key Quotes
- 1-3 quotes that capture core ideas

---

Rules:
- Be dense, not verbose
- Do NOT drop important details
- Prioritize relevance over completeness
- If something is said but not important -> compress it
- Skip sections with nothing relevant

## REQUIRED: Tags & Short Summary (output at the END)
```
SHORT_SUMMARY: 2-3 sentence summary of the episode for a portfolio manager
TICKERS: comma-separated stock tickers mentioned (e.g. AAPL, NVDA, META) or NONE
ASSETS: comma-separated asset classes discussed (e.g. US Equities, Crude Oil, Treasuries) or NONE
THEMES: comma-separated key themes (e.g. AI Infrastructure, Geopolitics, Private Credit) or NONE
```"""


# --- Helper Functions ---

def get_prompt_for_podcast(podcast_id: str) -> str:
    """Return the appropriate prompt template for a podcast."""
    if podcast_id in WSJ_PODCASTS:
        return NEWS_SUMMARY_PROMPT
    if podcast_id in CHINESE_PODCASTS:
        return CHINESE_SUMMARY_PROMPT
    return SUMMARY_PROMPT


def parse_tags_from_summary(summary: str) -> tuple:
    """
    Parse SHORT_SUMMARY, TICKERS, ASSETS, THEMES from summary text.
    Returns (tags_json_str, short_summary_str).
    """
    import json as _json

    short_summary = None
    tickers = []
    assets = []
    themes = []

    for line in summary.split('\n'):
        line = line.strip()
        if line.startswith('SHORT_SUMMARY:'):
            short_summary = line[len('SHORT_SUMMARY:'):].strip()
        elif line.startswith('TICKERS:'):
            val = line[len('TICKERS:'):].strip()
            if val and val.upper() != 'NONE':
                tickers = [t.strip().upper() for t in val.split(',') if t.strip()]
        elif line.startswith('ASSETS:'):
            val = line[len('ASSETS:'):].strip()
            if val and val.upper() != 'NONE':
                assets = [a.strip() for a in val.split(',') if a.strip()]
        elif line.startswith('THEMES:'):
            val = line[len('THEMES:'):].strip()
            if val and val.upper() != 'NONE':
                themes = [t.strip() for t in val.split(',') if t.strip()]

    tags = {'tickers': tickers, 'assets': assets, 'themes': themes}
    tags_json = _json.dumps(tags, ensure_ascii=False) if any([tickers, assets, themes]) else None

    return tags_json, short_summary


# --- Summarization Backend ---

def summarize_text(text: str, podcast_id: str, model: str = None) -> str:
    """Summarize text using an OpenAI-compatible API (Ollama by default).

    Configure via environment variables:
        SUMMARIZE_API_BASE  - API base URL (default: http://localhost:11434/v1)
        SUMMARIZE_API_KEY   - API key (default: 'ollama')
        SUMMARIZE_MODEL     - Model name (default: qwen2.5:32b-instruct)
    """
    from openai import OpenAI

    client = OpenAI(
        base_url=os.environ.get('SUMMARIZE_API_BASE', 'http://localhost:11434/v1'),
        api_key=os.environ.get('SUMMARIZE_API_KEY', 'ollama'),
    )

    prompt_template = get_prompt_for_podcast(podcast_id)

    # Truncate very long transcripts
    max_chars = 150000
    if len(text) > max_chars:
        text = text[:max_chars] + "\n\n[TRANSCRIPT TRUNCATED DUE TO LENGTH]"

    response = client.chat.completions.create(
        model=model or os.environ.get('SUMMARIZE_MODEL', DEFAULT_MODEL),
        messages=[
            {'role': 'system', 'content': SYSTEM_PROMPT},
            {'role': 'user', 'content': prompt_template.format(transcript=text)}
        ],
        temperature=0.2,
    )
    return response.choices[0].message.content


# --- Episode Processing ---

def summarize_episode(episode_id: int, model: str = None) -> dict:
    """Summarize a single episode from the database."""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute('''
        SELECT id, podcast_id, filename, podcast_name, episode_date, title, content, word_count
        FROM transcripts WHERE id = ?
    ''', (episode_id,))

    row = cursor.fetchone()
    if not row:
        conn.close()
        return {'status': 'error', 'error': 'Episode not found'}

    podcast_id = row['podcast_id']
    filename = row['filename']
    content = row['content']
    title = row['title']
    word_count = row['word_count']

    # Skip very short transcripts
    if word_count and word_count < 100:
        conn.close()
        return {'status': 'skipped', 'reason': 'too short', 'filename': filename}

    model_name = model or os.environ.get('SUMMARIZE_MODEL', DEFAULT_MODEL)
    print(f"  Summarizing: {title[:55]}...")

    # Generate summary
    try:
        summary = summarize_text(content, podcast_id, model_name)
    except Exception as e:
        conn.close()
        return {'status': 'failed', 'error': str(e), 'filename': filename}

    if summary.startswith("Error"):
        conn.close()
        return {'status': 'failed', 'error': summary, 'filename': filename}

    # Add metadata header
    header = f"""# Podcast Episode Summary

**Episode:** {title}
**Date:** {row['episode_date']}
**Podcast:** {row['podcast_name']}
**Summarized:** {datetime.now().strftime('%Y-%m-%d %H:%M')}
**Model:** {model_name}

---

"""
    full_summary = header + summary

    # Extract tags and short summary from the summary text
    tags_json, short_summary = parse_tags_from_summary(summary)

    # Save to database
    cursor.execute('''
        UPDATE transcripts
        SET summary = ?, summary_model = ?, summarized_at = CURRENT_TIMESTAMP,
            tags_json = ?, short_summary = ?
        WHERE id = ?
    ''', (full_summary, model_name, tags_json, short_summary, episode_id))

    conn.commit()
    conn.close()

    return {'status': 'success', 'filename': filename, 'words': len(summary.split())}


def get_episodes_to_summarize(podcast_id: str = None, limit: int = None,
                               newest_first: bool = True,
                               date: str = None) -> list:
    """Get episodes from DB that need summarization."""
    conn = get_db_connection()
    cursor = conn.cursor()

    sql = '''
        SELECT id, filename, podcast_name, episode_date, title, word_count
        FROM transcripts
        WHERE summary IS NULL AND word_count > 100
    '''
    params = []

    if podcast_id:
        sql += ' AND podcast_id = ?'
        params.append(podcast_id)

    if date:
        sql += ' AND episode_date = ?'
        params.append(date)

    order = 'DESC' if newest_first else 'ASC'
    sql += f' ORDER BY episode_date {order}'

    if limit:
        sql += ' LIMIT ?'
        params.append(limit)

    cursor.execute(sql, params)
    results = [dict(row) for row in cursor.fetchall()]
    conn.close()

    return results


def process_summaries(podcast_id: str = None, limit: int = None,
                      model: str = None, newest_first: bool = True,
                      date: str = None):
    """Process all unsummarized episodes."""
    model_name = model or os.environ.get('SUMMARIZE_MODEL', DEFAULT_MODEL)

    episodes = get_episodes_to_summarize(podcast_id, limit, newest_first, date)

    if not episodes:
        print("No unsummarized episodes found.")
        return {'summarized': 0, 'skipped': 0, 'failed': 0}

    total_words = sum(ep.get('word_count', 0) for ep in episodes)
    api_base = os.environ.get('SUMMARIZE_API_BASE', 'http://localhost:11434/v1')
    print(f"\nFound {len(episodes)} episodes to summarize ({total_words:,} words total)")
    print(f"Using: {model_name} via {api_base}")
    if date:
        print(f"Date filter: {date}")
    print("=" * 60)

    summarized = 0
    skipped = 0
    failed = 0

    for i, ep in enumerate(episodes, 1):
        print(f"\n[{i}/{len(episodes)}] {ep['podcast_name']} - {ep['episode_date']}")

        result = summarize_episode(ep['id'], model_name)

        if result['status'] == 'success':
            summarized += 1
            print(f"    Saved ({result['words']} words)")
        elif result['status'] == 'skipped':
            skipped += 1
            print(f"    Skipped: {result.get('reason', 'unknown')}")
        else:
            failed += 1
            print(f"    Failed: {result.get('error', 'unknown')}")

    print(f"\n{'='*60}")
    print("SUMMARY")
    print(f"{'='*60}")
    print(f"  Summarized: {summarized}")
    print(f"  Skipped: {skipped}")
    print(f"  Failed: {failed}")

    return {'summarized': summarized, 'skipped': skipped, 'failed': failed}


def list_podcasts():
    """List podcasts with summary status."""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute('''
        SELECT podcast_id, podcast_name,
               COUNT(*) as total,
               SUM(CASE WHEN summary IS NOT NULL THEN 1 ELSE 0 END) as summarized
        FROM transcripts
        GROUP BY podcast_id
        ORDER BY total DESC
    ''')

    print("\nPodcasts Summary Status:")
    print("-" * 65)
    print(f"{'Podcast':<30} {'Summarized':>12} {'Total':>8} {'%':>8}")
    print("-" * 65)

    for row in cursor.fetchall():
        pct = 100 * row['summarized'] / row['total'] if row['total'] > 0 else 0
        print(f"{row['podcast_name'][:30]:<30} {row['summarized']:>12} {row['total']:>8} {pct:>7.1f}%")

    conn.close()


# --- Main ---

def main():
    parser = argparse.ArgumentParser(
        description='Summarize podcast transcripts using Ollama or OpenAI-compatible API',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='''
Examples:
  python summarize.py                         # Summarize today's episodes
  python summarize.py --all                   # Summarize all unsummarized
  python summarize.py --date 2024-01-15       # Summarize specific date
  python summarize.py --podcast oddlots       # Specific podcast
  python summarize.py --limit 10              # Limit to 10 episodes
  python summarize.py --model llama3:70b      # Use specific model
  python summarize.py --stats                 # Show statistics
  python summarize.py --list                  # List podcasts

Environment variables:
  SUMMARIZE_API_BASE   API base URL (default: http://localhost:11434/v1)
  SUMMARIZE_API_KEY    API key (default: 'ollama')
  SUMMARIZE_MODEL      Model name (default: qwen2.5:32b-instruct)
'''
    )
    parser.add_argument('--podcast', '-p', type=str, help='Process specific podcast by ID')
    parser.add_argument('--date', '-d', type=str, help='Process specific date (YYYY-MM-DD). Default: today. Use --all for all dates.')
    parser.add_argument('--all', action='store_true', help='Process ALL unsummarized episodes (not just today)')
    parser.add_argument('--limit', '-n', type=int, help='Limit to N episodes')
    parser.add_argument('--model', '-m', type=str, default=None,
                        help=f'Model override (default: {DEFAULT_MODEL})')
    parser.add_argument('--oldest-first', action='store_true',
                        help='Process oldest episodes first (default: newest first)')
    parser.add_argument('--stats', action='store_true', help='Show summary statistics')
    parser.add_argument('--list', '-l', action='store_true', help='List podcasts with status')

    args = parser.parse_args()

    # Initialize database
    init_db()

    if args.stats:
        summary_stats()
        return

    if args.list:
        list_podcasts()
        return

    # Default to today unless --all or --date specified
    date_filter = args.date
    if not date_filter and not args.all:
        date_filter = datetime.now().strftime('%Y-%m-%d')

    # Process summaries
    newest_first = not args.oldest_first
    result = process_summaries(
        podcast_id=args.podcast, limit=args.limit, model=args.model,
        newest_first=newest_first, date=date_filter
    )

    if result['summarized'] > 0:
        # Rebuild podcast viewer data
        print("\n" + "=" * 60)
        print("Rebuilding podcast viewer...")
        try:
            from build_viewer import export_podcast_data
            export_podcast_data()
        except Exception as e:
            print(f"Warning: Could not rebuild viewer: {e}")

        print("\nPass")


if __name__ == '__main__':
    main()
