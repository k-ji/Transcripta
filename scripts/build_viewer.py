#!/usr/bin/env python3
"""
Build Podcast Viewer Data

Exports podcast data from database to JavaScript files for the viewer.
Splits into index (metadata + summaries) and per-episode transcript JSON files
for fast initial load.

Usage:
    python build_viewer.py              # Build with default limit (200 per podcast)
    python build_viewer.py --limit 100  # Limit episodes per podcast
    python build_viewer.py --all        # Export all episodes (no limit)
"""

import json
import argparse
import sys
from pathlib import Path
from datetime import datetime

# Ensure utils is importable
sys.path.insert(0, str(Path(__file__).parent))

from utils import get_project_root
from podcast_db import get_db_connection, init_db, DB_PATH

# Output paths
VIEWER_DIR = get_project_root() / 'viewer'
OUTPUT_JS = VIEWER_DIR / 'podcast_data.js'
TRANSCRIPTS_DIR = VIEWER_DIR / 'transcripts'


def export_podcast_data(limit_per_podcast: int = None):
    """Export podcast data from database to JavaScript files.

    Creates:
    - viewer/podcast_data.js: index with metadata + summaries (no transcripts)
    - viewer/transcripts/{podcast_id}/{episode_id}.json: individual transcript files

    Args:
        limit_per_podcast: Max episodes per podcast to export. None = all.
    """
    init_db()
    conn = get_db_connection()
    cursor = conn.cursor()

    # Get all podcasts
    cursor.execute('''
        SELECT DISTINCT podcast_id, podcast_name
        FROM transcripts
        ORDER BY podcast_name
    ''')
    podcasts = [dict(row) for row in cursor.fetchall()]

    data = {
        'podcasts': [],
        'episodes': {}
    }

    # Create transcripts directory
    TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)

    total_transcript_files = 0

    for podcast in podcasts:
        pid = podcast['podcast_id']
        pname = podcast['podcast_name']

        # Create per-podcast transcript directory
        podcast_dir = TRANSCRIPTS_DIR / pid
        podcast_dir.mkdir(parents=True, exist_ok=True)

        # Get episodes for this podcast
        sql = '''
            SELECT id, filename, episode_date, title, content, summary, word_count, episode_url, tags_json, short_summary
            FROM transcripts
            WHERE podcast_id = ?
            ORDER BY episode_date DESC
        '''
        params = [pid]

        if limit_per_podcast:
            sql += ' LIMIT ?'
            params.append(limit_per_podcast)

        cursor.execute(sql, params)
        episodes = []

        for row in cursor.fetchall():
            ep_id = row['id']
            content = row['content']

            # Write transcript to separate file
            if content:
                transcript_path = podcast_dir / f"{ep_id}.json"
                transcript_path.write_text(
                    json.dumps({"content": content}, ensure_ascii=False),
                    encoding='utf-8'
                )
                total_transcript_files += 1

            ep_data = {
                'id': ep_id,
                'filename': row['filename'],
                'date': row['episode_date'],
                'title': row['title'],
                # No content in index - loaded on demand
                'summary': row['summary'],
                'word_count': row['word_count'],
                'has_summary': row['summary'] is not None,
                'has_content': content is not None and len(content) > 0,
                'url': row['episode_url'],
                'short_summary': row['short_summary'],
            }
            # Parse tags_json if present
            if row['tags_json']:
                try:
                    ep_data['tags'] = json.loads(row['tags_json'])
                except Exception:
                    pass
            episodes.append(ep_data)

        # Count totals
        cursor.execute('SELECT COUNT(*) FROM transcripts WHERE podcast_id = ?', (pid,))
        total = cursor.fetchone()[0]

        cursor.execute('SELECT COUNT(*) FROM transcripts WHERE podcast_id = ? AND summary IS NOT NULL', (pid,))
        summarized = cursor.fetchone()[0]

        data['podcasts'].append({
            'id': pid,
            'name': pname,
            'total_episodes': total,
            'summarized': summarized,
            'loaded_episodes': len(episodes)
        })

        data['episodes'][pid] = episodes

        print(f"  {pname}: {len(episodes)} episodes exported ({summarized}/{total} summarized)")

    conn.close()

    # Write JavaScript index file (no transcripts)
    VIEWER_DIR.mkdir(parents=True, exist_ok=True)

    js_content = f"// Podcast data - Generated {datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
    js_content += f"const PODCAST_DATA = {json.dumps(data, ensure_ascii=False)};\n"

    OUTPUT_JS.write_text(js_content, encoding='utf-8')
    print(f"\nIndex exported to: {OUTPUT_JS}")
    print(f"Index size: {OUTPUT_JS.stat().st_size / 1024 / 1024:.1f} MB")
    print(f"Transcript files: {total_transcript_files}")

    return data


def main():
    parser = argparse.ArgumentParser(description='Build podcast viewer data')
    parser.add_argument('--limit', '-n', type=int, default=200,
                        help='Limit episodes per podcast (default: 200)')
    parser.add_argument('--all', '-a', action='store_true',
                        help='Export all episodes (no limit)')

    args = parser.parse_args()

    limit = None if args.all else args.limit

    print(f"Exporting podcast data from: {DB_PATH}")
    if limit:
        print(f"Limit: {limit} episodes per podcast")
    print("=" * 50)

    export_podcast_data(limit)

    print("\nPass")


if __name__ == '__main__':
    main()
