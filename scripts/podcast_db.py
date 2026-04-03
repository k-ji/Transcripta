#!/usr/bin/env python3
"""
Podcast Transcript Database Manager

Stores podcast transcripts in SQLite with FTS5 full-text search.

Usage:
    python podcast_db.py --import-all        # Import all transcripts from data/transcripts/
    python podcast_db.py --search "keyword"  # Search transcripts
    python podcast_db.py --list              # List recent episodes
    python podcast_db.py --stats             # Show database statistics
    python podcast_db.py --summary-stats     # Show summary statistics
    python podcast_db.py --unsummarized      # List unsummarized transcripts
    python podcast_db.py --add file.txt -p podcast_id  # Add a single transcript
"""

import sqlite3
import os
import sys
import argparse
import re
from pathlib import Path
from datetime import datetime

# Ensure utils is importable
sys.path.insert(0, str(Path(__file__).parent))
from utils import get_data_dir, load_config

DB_PATH = get_data_dir() / 'podcasts.db'


def get_db_connection():
    """Get database connection with Row factory."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    """Initialize database schema with FTS5 full-text search."""
    conn = get_db_connection()
    cursor = conn.cursor()

    # Main transcripts table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS transcripts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            podcast_id TEXT NOT NULL,
            podcast_name TEXT,
            episode_date DATE,
            title TEXT,
            filename TEXT UNIQUE,
            filepath TEXT,
            content TEXT,
            word_count INTEGER,
            summary TEXT,
            summary_model TEXT,
            summarized_at TIMESTAMP,
            episode_url TEXT,
            tags_json TEXT,
            short_summary TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # Add columns if they don't exist (for existing databases)
    for col, coltype in [
        ('summary', 'TEXT'), ('summary_model', 'TEXT'),
        ('summarized_at', 'TIMESTAMP'), ('episode_url', 'TEXT'),
        ('tags_json', 'TEXT'), ('short_summary', 'TEXT'),
    ]:
        try:
            cursor.execute(f'ALTER TABLE transcripts ADD COLUMN {col} {coltype}')
        except Exception:
            pass

    # FTS5 full-text search virtual table (graceful fallback)
    try:
        cursor.execute('''
            CREATE VIRTUAL TABLE IF NOT EXISTS transcripts_fts USING fts5(
                title,
                content,
                content='transcripts',
                content_rowid='id'
            )
        ''')

        # Triggers to keep FTS in sync
        cursor.execute('''
            CREATE TRIGGER IF NOT EXISTS transcripts_ai AFTER INSERT ON transcripts BEGIN
                INSERT INTO transcripts_fts(rowid, title, content)
                VALUES (new.id, new.title, new.content);
            END
        ''')

        cursor.execute('''
            CREATE TRIGGER IF NOT EXISTS transcripts_ad AFTER DELETE ON transcripts BEGIN
                INSERT INTO transcripts_fts(transcripts_fts, rowid, title, content)
                VALUES ('delete', old.id, old.title, old.content);
            END
        ''')

        cursor.execute('''
            CREATE TRIGGER IF NOT EXISTS transcripts_au AFTER UPDATE ON transcripts BEGIN
                INSERT INTO transcripts_fts(transcripts_fts, rowid, title, content)
                VALUES ('delete', old.id, old.title, old.content);
                INSERT INTO transcripts_fts(rowid, title, content)
                VALUES (new.id, new.title, new.content);
            END
        ''')
    except Exception as e:
        print(f"Warning: FTS5 not available ({e}). Full-text search disabled.")

    # Indexes
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_podcast_id ON transcripts(podcast_id)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_episode_date ON transcripts(episode_date)')

    conn.commit()
    conn.close()
    print(f"Database initialized: {DB_PATH}")


def parse_filename(filename: str) -> dict:
    """Parse episode info from filename like '2024-01-15-Episode_Title.txt'"""
    info = {'date': None, 'title': filename}

    # Try to extract date from beginning
    match = re.match(r'^(\d{4}-\d{2}-\d{2})-(.+)\.txt$', filename)
    if match:
        info['date'] = match.group(1)
        info['title'] = match.group(2).replace('_', ' ')

    return info


def import_transcript(filepath: Path, podcast_id: str, podcast_name: str, conn: sqlite3.Connection) -> bool:
    """Import a single transcript file into the database."""
    cursor = conn.cursor()

    filename = filepath.name

    # Check if already exists
    cursor.execute('SELECT id FROM transcripts WHERE filename = ?', (filename,))
    if cursor.fetchone():
        return False  # Already exists

    # Parse filename for metadata
    info = parse_filename(filename)

    # Read content
    try:
        content = filepath.read_text(encoding='utf-8')
    except Exception as e:
        print(f"  Error reading {filename}: {e}")
        return False

    # Extract YouTube URL from header if present
    episode_url = None
    if content.startswith('<!-- youtube:'):
        first_line, content = content.split('\n', 1)
        match = re.search(r'<!-- youtube:(https?://[^\s]+) -->', first_line)
        if match:
            episode_url = match.group(1)

    word_count = len(content.split())

    # Insert into database
    cursor.execute('''
        INSERT INTO transcripts (podcast_id, podcast_name, episode_date, title, filename, filepath, content, word_count, episode_url)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (podcast_id, podcast_name, info['date'], info['title'], filename, str(filepath), content, word_count, episode_url))

    return True


def import_all_transcripts(config: dict = None):
    """Import all existing transcript files into the database.

    Scans data/transcripts/<podcast_id>/ directories for .txt files.

    Args:
        config: Optional podcast config dict mapping podcast_id to metadata
                (e.g. {'oddlots': {'name': 'Odd Lots', ...}}).
                If None, loads from podcasts.yaml.
    """
    init_db()
    conn = get_db_connection()

    if config is None:
        config = load_config()

    transcripts_root = get_data_dir() / 'transcripts'
    if not transcripts_root.exists():
        print(f"Transcripts directory not found: {transcripts_root}")
        print("Create it and add podcast transcript folders:")
        print(f"  {transcripts_root}/<podcast_id>/*.txt")
        conn.close()
        return

    imported = 0
    skipped = 0

    # Scan all podcast directories under data/transcripts/
    for podcast_dir in sorted(transcripts_root.iterdir()):
        if not podcast_dir.is_dir() or podcast_dir.name.startswith('.'):
            continue

        podcast_id = podcast_dir.name

        # Resolve podcast name from config or directory name
        podcast_name = podcast_id
        if config and podcast_id in config:
            podcast_name = config[podcast_id].get('name', podcast_id)

        print(f"\nImporting: {podcast_name} ({podcast_id})")

        # Import all .txt files
        txt_files = list(podcast_dir.glob('*.txt'))
        for filepath in txt_files:
            if import_transcript(filepath, podcast_id, podcast_name, conn):
                imported += 1
                if imported % 50 == 0:
                    print(f"  Imported {imported} transcripts...")
                    conn.commit()
            else:
                skipped += 1

        conn.commit()

    conn.close()

    print(f"\n{'='*50}")
    print(f"Import complete!")
    print(f"  New transcripts: {imported}")
    print(f"  Skipped (exist): {skipped}")
    print(f"  Database: {DB_PATH}")


def search_transcripts(query: str, limit: int = 20, podcast_id: str = None):
    """Full-text search across all transcripts."""
    conn = get_db_connection()
    cursor = conn.cursor()

    sql = '''
        SELECT t.podcast_name, t.episode_date, t.title,
               snippet(transcripts_fts, 1, '>>>', '<<<', '...', 50) as snippet,
               t.word_count
        FROM transcripts_fts fts
        JOIN transcripts t ON fts.rowid = t.id
        WHERE transcripts_fts MATCH ?
    '''
    params = [query]

    if podcast_id:
        sql += ' AND t.podcast_id = ?'
        params.append(podcast_id)

    sql += ' ORDER BY rank LIMIT ?'
    params.append(limit)

    cursor.execute(sql, params)
    results = cursor.fetchall()

    print(f"\nSearch results for: '{query}'")
    print(f"{'='*60}")

    if not results:
        print("No results found.")
        return

    for row in results:
        print(f"\n[{row['episode_date']}] {row['podcast_name']}")
        print(f"  {row['title']}")
        print(f"  ...{row['snippet']}...")

    print(f"\n{len(results)} results found.")
    conn.close()


def list_episodes(podcast_id: str = None, limit: int = 20):
    """List episodes in the database."""
    conn = get_db_connection()
    cursor = conn.cursor()

    sql = 'SELECT podcast_name, episode_date, title, word_count FROM transcripts'
    params = []

    if podcast_id:
        sql += ' WHERE podcast_id = ?'
        params.append(podcast_id)

    sql += ' ORDER BY episode_date DESC LIMIT ?'
    params.append(limit)

    cursor.execute(sql, params)
    results = cursor.fetchall()

    print(f"\nRecent episodes:")
    print(f"{'='*60}")

    for row in results:
        print(f"[{row['episode_date']}] {row['podcast_name'][:20]:20} | {row['title'][:40]} ({row['word_count']} words)")

    conn.close()


def show_stats():
    """Show database statistics."""
    conn = get_db_connection()
    cursor = conn.cursor()

    print(f"\nPodcast Database Statistics")
    print(f"{'='*60}")
    print(f"Database: {DB_PATH}")
    if DB_PATH.exists():
        print(f"Size: {DB_PATH.stat().st_size / 1024 / 1024:.1f} MB")

    # Total episodes
    cursor.execute('SELECT COUNT(*) FROM transcripts')
    total = cursor.fetchone()[0]
    print(f"\nTotal episodes: {total}")

    # Total words
    cursor.execute('SELECT SUM(word_count) FROM transcripts')
    total_words = cursor.fetchone()[0] or 0
    print(f"Total words: {total_words:,}")

    # By podcast
    print(f"\nBy podcast:")
    cursor.execute('''
        SELECT podcast_name, COUNT(*) as count, SUM(word_count) as words,
               MIN(episode_date) as oldest, MAX(episode_date) as newest
        FROM transcripts
        GROUP BY podcast_id
        ORDER BY count DESC
    ''')

    for row in cursor.fetchall():
        print(f"  {row['podcast_name'][:25]:25} | {row['count']:4} episodes | {row['words']:>10,} words | {row['oldest']} to {row['newest']}")

    conn.close()


def add_transcript(filepath: str, podcast_id: str = None):
    """Add a single transcript to the database."""
    filepath = Path(filepath)
    if not filepath.exists():
        print(f"File not found: {filepath}")
        return

    init_db()
    conn = get_db_connection()

    config = load_config()

    # Try to determine podcast from path or argument
    if not podcast_id:
        # Use parent directory name as podcast_id
        podcast_id = filepath.parent.name.lower().replace(' ', '_')

    podcast_name = podcast_id
    if config and podcast_id in config:
        podcast_name = config[podcast_id].get('name', podcast_id)

    if import_transcript(filepath, podcast_id, podcast_name, conn):
        print(f"Added: {filepath.name}")
    else:
        print(f"Already exists: {filepath.name}")

    conn.commit()
    conn.close()


def add_summary(filename: str, summary: str, model: str = None):
    """Add or update summary for a transcript. Also parses tags and short_summary from text."""
    import json as _json

    conn = get_db_connection()
    cursor = conn.cursor()

    # Parse tags from summary text
    tags_json = None
    short_summary = None
    tickers, assets, themes = [], [], []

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

    if any([tickers, assets, themes]):
        tags_json = _json.dumps({'tickers': tickers, 'assets': assets, 'themes': themes}, ensure_ascii=False)

    cursor.execute('''
        UPDATE transcripts
        SET summary = ?, summary_model = ?, summarized_at = CURRENT_TIMESTAMP,
            tags_json = COALESCE(?, tags_json), short_summary = COALESCE(?, short_summary)
        WHERE filename = ?
    ''', (summary, model, tags_json, short_summary, filename))

    if cursor.rowcount == 0:
        print(f"Transcript not found: {filename}")
    else:
        conn.commit()

    conn.close()
    return cursor.rowcount > 0


def get_unsummarized(podcast_id: str = None, limit: int = 100):
    """Get transcripts that haven't been summarized yet."""
    conn = get_db_connection()
    cursor = conn.cursor()

    sql = 'SELECT id, filename, podcast_name, episode_date, title FROM transcripts WHERE summary IS NULL'
    params = []

    if podcast_id:
        sql += ' AND podcast_id = ?'
        params.append(podcast_id)

    sql += ' ORDER BY episode_date DESC LIMIT ?'
    params.append(limit)

    cursor.execute(sql, params)
    results = cursor.fetchall()
    conn.close()

    return [dict(row) for row in results]


def summary_stats():
    """Show summary statistics."""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute('SELECT COUNT(*) FROM transcripts')
    total = cursor.fetchone()[0]

    if total == 0:
        print("\nNo transcripts in database.")
        conn.close()
        return

    cursor.execute('SELECT COUNT(*) FROM transcripts WHERE summary IS NOT NULL')
    summarized = cursor.fetchone()[0]

    print(f"\nSummary Statistics:")
    print(f"{'='*50}")
    print(f"Total transcripts: {total}")
    print(f"Summarized: {summarized} ({100*summarized/total:.1f}%)")
    print(f"Unsummarized: {total - summarized}")

    # By podcast
    print(f"\nBy podcast:")
    cursor.execute('''
        SELECT podcast_name,
               COUNT(*) as total,
               SUM(CASE WHEN summary IS NOT NULL THEN 1 ELSE 0 END) as summarized
        FROM transcripts
        GROUP BY podcast_id
        ORDER BY total DESC
    ''')

    for row in cursor.fetchall():
        pct = 100 * row['summarized'] / row['total'] if row['total'] > 0 else 0
        print(f"  {row['podcast_name'][:25]:25} | {row['summarized']:4}/{row['total']:4} ({pct:5.1f}%)")

    conn.close()


def main():
    parser = argparse.ArgumentParser(description='Podcast Transcript Database Manager')
    parser.add_argument('--import-all', '-i', action='store_true', help='Import all existing transcripts')
    parser.add_argument('--search', '-s', type=str, help='Search transcripts')
    parser.add_argument('--list', '-l', action='store_true', help='List recent episodes')
    parser.add_argument('--stats', action='store_true', help='Show database statistics')
    parser.add_argument('--summary-stats', action='store_true', help='Show summary statistics')
    parser.add_argument('--add', '-a', type=str, help='Add a single transcript file')
    parser.add_argument('--podcast', '-p', type=str, help='Filter by podcast ID')
    parser.add_argument('--limit', '-n', type=int, default=20, help='Limit results')
    parser.add_argument('--init', action='store_true', help='Initialize database')
    parser.add_argument('--unsummarized', action='store_true', help='List unsummarized transcripts')

    args = parser.parse_args()

    if args.init:
        init_db()
    elif args.import_all:
        import_all_transcripts()
    elif args.search:
        search_transcripts(args.search, args.limit, args.podcast)
    elif args.list:
        list_episodes(args.podcast, args.limit)
    elif args.stats:
        show_stats()
    elif args.summary_stats:
        summary_stats()
    elif args.unsummarized:
        episodes = get_unsummarized(args.podcast, args.limit)
        print(f"\nUnsummarized episodes ({len(episodes)}):")
        for ep in episodes:
            print(f"  [{ep['episode_date']}] {ep['podcast_name'][:20]:20} | {ep['title'][:50]}")
    elif args.add:
        add_transcript(args.add, args.podcast)
    else:
        parser.print_help()


if __name__ == '__main__':
    main()
