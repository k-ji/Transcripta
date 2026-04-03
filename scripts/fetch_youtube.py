#!/usr/bin/env python3
"""
YouTube Caption Fetcher

Downloads captions/subtitles from YouTube videos using yt-dlp.
Supports playlist-based and search-based video discovery.

Usage:
    python fetch_youtube.py                     # Fetch all YouTube shows
    python fetch_youtube.py --show realyield    # Fetch specific show
    python fetch_youtube.py --list              # List configured shows
    python fetch_youtube.py --limit 5           # Limit to 5 most recent videos
    python fetch_youtube.py --days 7            # Only fetch from last 7 days

Config file: config/podcasts.yaml (entries with type: youtube)
Requires: yt-dlp (brew install yt-dlp)
"""

import subprocess
import json
import re
import os
import sys
import argparse
from pathlib import Path
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

# Add scripts dir to path for local imports
sys.path.insert(0, str(Path(__file__).parent))
from utils import get_project_root, get_data_dir, get_config_path, load_config


def get_youtube_config(config: dict) -> dict:
    """Filter config to only YouTube entries (type=youtube)."""
    return {pid: show for pid, show in config.items() if show.get('type') == 'youtube'}


def clean_filename(title: str, max_length: int = 100) -> str:
    """Clean title for use as filename."""
    safe_title = re.sub(r'[<>:"/\\|?*]', '', title)
    safe_title = re.sub(r'\s+', '_', safe_title)
    safe_title = re.sub(r'_+', '_', safe_title)
    return safe_title[:max_length].rstrip('_')


def convert_srt_to_text(srt_content: str) -> str:
    """Convert SRT subtitle format to clean plain text."""
    lines = []
    seen = set()

    for line in srt_content.split('\n'):
        line = line.strip()
        # Skip empty lines, sequence numbers, timestamps, WEBVTT header
        if not line:
            continue
        if re.match(r'^\d+$', line):
            continue
        if re.match(r'\d{2}:\d{2}', line):
            continue
        if line.startswith('WEBVTT') or line.startswith('NOTE'):
            continue
        # Remove HTML-like tags (e.g. <font>, alignment tags)
        line = re.sub(r'<[^>]+>', '', line)
        # Remove SRT positioning tags like {\\an8}
        line = re.sub(r'\{\\[^}]+\}', '', line)
        line = line.strip()
        if not line:
            continue
        # Deduplicate consecutive identical lines (common in SRT)
        if line not in seen:
            lines.append(line)
            seen.add(line)
        else:
            # Reset seen set periodically to handle repeated phrases in different contexts
            if len(seen) > 50:
                seen.clear()
                seen.add(line)

    text = '\n'.join(lines)

    # Convert ALL CAPS text to sentence case
    if text.upper() == text:
        text = _to_sentence_case(text)

    return text


def _to_sentence_case(text: str) -> str:
    """Convert ALL CAPS text to sentence case, preserving proper nouns and acronyms."""
    acronyms = {
        'US', 'U.S.', 'UK', 'U.K.', 'EU', 'GDP', 'CPI', 'PPI', 'PCE',
        'Fed', 'ECB', 'BOJ', 'AI', 'CEO', 'CFO', 'IPO', 'ETF', 'S&P',
        'NYSE', 'NASDAQ', 'OPEC', 'NATO', 'GDP', 'IMF', 'FBI', 'CIA',
        'IT', 'API', 'EV', 'PE', 'VC', 'M&A', 'ESG', 'FOMC', 'QE',
        'VIX', 'WTI', 'BTC', 'REIT', 'PMI', 'ISM', 'NFP', 'YTD',
        'QoQ', 'YoY', 'MoM', 'BP', 'BPS', 'TV', 'DC', 'NY', 'LA',
        'CNBC', 'CNN', 'FT', 'WSJ', 'IRA', 'SEC', 'DOJ', 'DNC', 'RNC',
        'GOP', 'VP', 'CHIPS', 'TSMC', 'AMD', 'ARM', 'META', 'DOGE',
        'HQ', 'PR', 'Q1', 'Q2', 'Q3', 'Q4', 'H1', 'H2', 'OK',
        'USD', 'EUR', 'GBP', 'JPY', 'CNY', 'DXY', 'FX', 'EM',
        'LNG', 'OPEC+', 'SWIFT',
    }
    acronym_set = {a.upper() for a in acronyms}
    acronym_map = {a.upper(): a for a in acronyms}

    result = []
    sentences = re.split(r'(?<=[.!?])\s+', text)

    for sentence in sentences:
        words = sentence.split()
        new_words = []
        for i, word in enumerate(words):
            # Strip punctuation for lookup
            clean = re.sub(r'[^A-Z0-9&.+]', '', word.upper())
            if clean in acronym_set:
                # Preserve acronym, keep original punctuation
                replacement = acronym_map[clean]
                leading = ''
                trailing = ''
                m = re.match(r'^([^A-Za-z0-9]*)(.*?)([^A-Za-z0-9]*)$', word)
                if m:
                    leading, _, trailing = m.groups()
                new_words.append(leading + replacement + trailing)
            elif word == '>>':
                new_words.append('>>')
            elif i == 0:
                new_words.append(word.capitalize())
            else:
                new_words.append(word.lower())
        result.append(' '.join(new_words))

    return ' '.join(result)


def _extract_date_from_title(title: str) -> str:
    """
    Extract date from video title.
    Handles formats like:
      "Real Yield 3/27/2026" -> "20260327"
      "ETF IQ 03/02/2026" -> "20260302"
      "Balance of Power: Early Edition 2/26/2026" -> "20260226"
    """
    # Match M/D/YYYY or MM/DD/YYYY
    match = re.search(r'(\d{1,2})/(\d{1,2})/(\d{4})', title)
    if match:
        month, day, year = match.groups()
        return f"{year}{int(month):02d}{int(day):02d}"

    # Match YYYY-MM-DD
    match = re.search(r'(\d{4})-(\d{2})-(\d{2})', title)
    if match:
        return match.group(1) + match.group(2) + match.group(3)

    # Match (MM/DD) pattern
    match = re.search(r'\((\d{2})/(\d{2})\)', title)
    if match:
        month, day = match.groups()
        return f"{datetime.now().year}{month}{day}"

    return ''


def fetch_playlist_videos(playlist_url: str, limit: int = None,
                          title_filter: list = None) -> list:
    """
    Fetch videos from a YouTube playlist.
    Playlists give reliable, ordered results (newest first).
    """
    cmd = [
        'yt-dlp',
        '--dump-json',
        '--flat-playlist',
        '--no-download',
        playlist_url,
    ]

    if limit:
        cmd.extend(['--playlist-end', str(limit)])

    videos = []
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            print(f"  Playlist fetch error: {result.stderr[:200]}")
            return []

        for line in result.stdout.strip().split('\n'):
            if not line:
                continue
            try:
                data = json.loads(line)
                if title_filter:
                    title = data.get('title', '')
                    if not any(f.lower() in title.lower() for f in title_filter):
                        continue
                videos.append(data)
            except json.JSONDecodeError:
                continue

    except subprocess.TimeoutExpired:
        print(f"  Playlist fetch timed out")
    except Exception as e:
        print(f"  Playlist error: {e}")

    return videos


def search_youtube_videos(search_queries: list, limit: int = 10,
                          title_filter: list = None) -> list:
    """
    Search YouTube for videos matching queries.
    Deduplicates by video ID across multiple queries.
    """
    seen_ids = set()
    all_videos = []

    for search_query in search_queries:
        search_term = f"ytsearch{limit}:{search_query}"

        cmd = [
            'yt-dlp',
            '--dump-json',
            '--flat-playlist',
            '--no-download',
            search_term,
        ]

        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if result.returncode != 0:
                print(f"  yt-dlp search error for '{search_query}': "
                      f"{result.stderr[:200]}")
                continue

            for line in result.stdout.strip().split('\n'):
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    vid = data.get('id', '')
                    if vid and vid not in seen_ids:
                        if title_filter:
                            title = data.get('title', '')
                            if not any(f.lower() in title.lower()
                                       for f in title_filter):
                                continue
                        seen_ids.add(vid)
                        all_videos.append(data)
                except json.JSONDecodeError:
                    continue

        except subprocess.TimeoutExpired:
            print(f"  Search timed out for: {search_query}")
        except Exception as e:
            print(f"  Search error: {e}")

    return all_videos


def download_captions(video_url: str, output_path: Path, browser: str = 'chrome') -> bool:
    """
    Download captions for a YouTube video.
    Tries manual subs first, falls back to auto-generated.
    Returns True if successful.
    """
    srt_path = output_path.with_suffix('.en.srt')

    # Try manual subtitles first (higher quality)
    cmd = [
        'yt-dlp',
        '--write-subs',
        '--sub-lang', 'en',
        '--sub-format', 'srt',
        '--skip-download',
        '--no-overwrites',
        '--cookies-from-browser', browser,
        '-o', str(output_path.with_suffix('')),
        video_url,
    ]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)

        # Check if srt file was created
        if srt_path.exists():
            return True

        # Try auto-generated subtitles as fallback
        cmd_auto = [
            'yt-dlp',
            '--write-auto-subs',
            '--sub-lang', 'en',
            '--sub-format', 'srt',
            '--skip-download',
            '--no-overwrites',
            '--cookies-from-browser', browser,
            '-o', str(output_path.with_suffix('')),
            video_url,
        ]

        result = subprocess.run(cmd_auto, capture_output=True, text=True, timeout=60)
        return srt_path.exists()

    except subprocess.TimeoutExpired:
        print(f"  Caption download timed out")
        return False
    except Exception as e:
        print(f"  Caption download error: {e}")
        return False


def try_import_to_db(show_id: str, filepath: str):
    """Try to auto-import transcript to database. Silent if DB module not available."""
    try:
        from podcast_db import import_transcript
        import_transcript(show_id, filepath)
    except ImportError:
        pass
    except Exception as e:
        print(f"  DB import warning: {e}")


def process_video(video_info: dict, output_dir: Path, show_config: dict,
                  show_id: str, browser: str = 'chrome') -> str:
    """
    Process a single video: download captions, convert to text, save.
    Returns: 'downloaded', 'skipped', or 'failed'
    """
    video_id = video_info.get('id', '')
    title = video_info.get('title', 'Untitled')

    # Get upload date: try metadata first, then extract from title
    upload_date = video_info.get('upload_date', '')

    if not upload_date:
        upload_date = _extract_date_from_title(title)

    # If the title-extracted date is ~1 year from today (+-5 days), fetch real upload_date to verify.
    # This catches cases where video titles have wrong year (e.g. "3/27/2025" when it's actually 2026).
    if upload_date and not video_info.get('upload_date'):
        try:
            title_date = datetime.strptime(upload_date, '%Y%m%d')
            days_diff = abs((datetime.now() - title_date).days)
            if 360 <= days_diff <= 370:
                print(f"    Date {upload_date} looks ~1 year off, checking upload_date...")
                try:
                    cmd = ['yt-dlp', '--dump-json', '--no-download',
                           '--cookies-from-browser', browser,
                           f"https://www.youtube.com/watch?v={video_id}"]
                    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
                    if r.returncode == 0:
                        real_date = json.loads(r.stdout).get('upload_date', '')
                        if real_date and real_date != upload_date:
                            print(f"    Fixed: {upload_date} -> {real_date} (from upload metadata)")
                            upload_date = real_date
                except Exception:
                    pass
        except (ValueError, TypeError):
            pass

    if not upload_date:
        # Last resort: fetch full metadata (slower, risks rate-limiting)
        full_meta = {}
        try:
            cmd = ['yt-dlp', '--dump-json', '--no-download',
                   '--cookies-from-browser', browser,
                   f"https://www.youtube.com/watch?v={video_id}"]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if r.returncode == 0:
                full_meta = json.loads(r.stdout)
        except Exception:
            pass
        upload_date = full_meta.get('upload_date', '')
        if not title or title == 'Untitled':
            title = full_meta.get('title', title)

    if not upload_date:
        print(f"  No date for: {title[:60]}")
        return 'failed'

    # Format date as YYYY-MM-DD
    try:
        date_str = f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:8]}"
    except (IndexError, TypeError):
        print(f"  Invalid date format: {upload_date}")
        return 'failed'

    safe_title = clean_filename(title)
    filename = f"{date_str}-{safe_title}.txt"
    filepath = output_dir / filename

    # Skip if already exists
    if filepath.exists():
        return 'skipped'

    # Download captions
    video_url = f"https://www.youtube.com/watch?v={video_id}"
    print(f"  Downloading captions: [{date_str}] {title[:60]}...")

    # Temporary path for SRT download
    tmp_base = output_dir / f"_tmp_{video_id}"

    if not download_captions(video_url, tmp_base, browser=browser):
        # Clean up any partial files
        for f in output_dir.glob(f"_tmp_{video_id}*"):
            f.unlink()
        print(f"  No captions available: {title[:50]}")
        return 'failed'

    # Find the downloaded SRT file
    srt_file = tmp_base.with_suffix('.en.srt')
    if not srt_file.exists():
        # Try other possible naming patterns
        for f in output_dir.glob(f"_tmp_{video_id}*.srt"):
            srt_file = f
            break

    if not srt_file.exists():
        print(f"  SRT file not found after download: {title[:50]}")
        for f in output_dir.glob(f"_tmp_{video_id}*"):
            f.unlink()
        return 'failed'

    # Convert SRT to plain text
    srt_content = srt_file.read_text(encoding='utf-8', errors='replace')
    text_content = convert_srt_to_text(srt_content)

    if len(text_content.strip()) < 100:
        print(f"  Caption text too short ({len(text_content)} chars), skipping: {title[:50]}")
        srt_file.unlink()
        for f in output_dir.glob(f"_tmp_{video_id}*"):
            f.unlink()
        return 'failed'

    # Save as plain text with YouTube URL header
    video_url = f"https://www.youtube.com/watch?v={video_id}"
    file_content = f"<!-- youtube:{video_url} -->\n{text_content}"
    filepath.write_text(file_content, encoding='utf-8')
    print(f"  Saved: {filename} ({len(text_content.split())} words)")

    # Auto-import to DB
    try_import_to_db(show_id, str(filepath))

    # Clean up SRT and temp files
    for f in output_dir.glob(f"_tmp_{video_id}*"):
        f.unlink()

    return 'downloaded'


def process_show(show_id: str, config: dict, limit: int = 10,
                 days: int = None, browser: str = 'chrome') -> dict:
    """Process a single YouTube show - search and download captions."""

    if show_id not in config:
        print(f"Unknown show: {show_id}")
        print(f"Available: {', '.join(config.keys())}")
        return {'downloaded': 0, 'skipped': 0, 'failed': 0}

    show = config[show_id]
    name = show['name']
    output_dir = get_data_dir() / 'transcripts' / show_id

    print(f"\n{'=' * 60}")
    print(f"Processing: {name}")
    print(f"{'=' * 60}")

    # Create output directory
    output_dir.mkdir(parents=True, exist_ok=True)

    # Fetch videos: prefer playlist, fall back to search
    title_filter = show.get('title_must_contain')
    playlist_url = show.get('playlist_url')

    if playlist_url:
        print(f"Fetching from playlist...")
        videos = fetch_playlist_videos(playlist_url, limit=limit)
    else:
        search_queries = show.get('search_queries', [name])
        print(f"Searching YouTube with {len(search_queries)} queries...")
        videos = search_youtube_videos(search_queries, limit=limit,
                                       title_filter=title_filter)

    if not videos:
        print("No videos found.")
        return {'downloaded': 0, 'skipped': 0, 'failed': 0}

    print(f"Found {len(videos)} videos")

    # Filter by date if days specified
    if days:
        cutoff = datetime.now() - timedelta(days=days)
        cutoff_str = cutoff.strftime('%Y%m%d')
        filtered = []
        for v in videos:
            ud = v.get('upload_date', '')
            if ud and ud >= cutoff_str:
                filtered.append(v)
            elif not ud:
                filtered.append(v)  # Keep if no date (will be resolved later)
        videos = filtered
        print(f"After date filter ({days} days): {len(videos)} videos")

    # Process each video
    downloaded = 0
    skipped = 0
    failed = 0

    for video in videos:
        status = process_video(video, output_dir, show, show_id, browser=browser)
        if status == 'downloaded':
            downloaded += 1
        elif status == 'skipped':
            skipped += 1
        else:
            failed += 1

    # Summary
    print(f"\nSummary for {name}:")
    print(f"  New transcripts: {downloaded}")
    print(f"  Skipped (exist): {skipped}")
    print(f"  Failed: {failed}")
    print(f"  Output: {output_dir}")

    return {'name': name, 'downloaded': downloaded, 'skipped': skipped, 'failed': failed}


def list_shows(config: dict):
    """List all configured YouTube shows."""
    print("\nConfigured YouTube Shows:")
    print("-" * 70)
    for sid, show in config.items():
        freq = show.get('frequency', 'unknown')
        out_dir = get_data_dir() / 'transcripts' / sid
        count = len(list(out_dir.glob('*.txt'))) if out_dir.exists() else 0
        print(f"  {sid:18} | {show['name']:30} | {freq:7} | {count} transcripts")
    print("-" * 70)
    print(f"Config file: {get_config_path()}")


def main():
    parser = argparse.ArgumentParser(
        description='Download YouTube captions for configured shows',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='''
Examples:
  python fetch_youtube.py                       # Fetch all shows (default 10 per show)
  python fetch_youtube.py --show realyield      # Fetch specific show
  python fetch_youtube.py --limit 5             # Latest 5 videos per show
  python fetch_youtube.py --days 7              # Only last 7 days
  python fetch_youtube.py --list                # Show configured shows
  python fetch_youtube.py --browser firefox     # Use Firefox cookies
'''
    )
    parser.add_argument('--show', '-s', type=str, help='Process specific show by ID')
    parser.add_argument('--list', '-l', action='store_true', help='List configured shows')
    parser.add_argument('--limit', '-n', type=int, default=10,
                        help='Max videos to search per show (default: 10)')
    parser.add_argument('--days', '-d', type=int,
                        help='Only fetch videos from last N days')
    parser.add_argument('--parallel', '-P', type=int, default=1,
                        help='Number of shows to process in parallel (default: 1)')
    parser.add_argument('--browser', '-b', type=str, default='chrome',
                        help='Browser for --cookies-from-browser (default: chrome)')

    args = parser.parse_args()

    # Load full config, filter to YouTube entries
    full_config = load_config()
    config = get_youtube_config(full_config)

    if args.list:
        list_shows(config)
        return

    if not config:
        print("No YouTube shows configured.")
        print(f"Add entries with type: youtube to {get_config_path()}")
        return

    if args.show:
        process_show(args.show, config, limit=args.limit, days=args.days,
                     browser=args.browser)
    else:
        # Process all shows
        show_ids = list(config.keys())
        total_results = {'downloaded': 0, 'skipped': 0, 'failed': 0}

        if args.parallel > 1:
            print(f"\nProcessing {len(show_ids)} shows with {args.parallel} parallel workers...")
            with ThreadPoolExecutor(max_workers=args.parallel) as executor:
                futures = {
                    executor.submit(process_show, sid, config, args.limit, args.days,
                                    args.browser): sid
                    for sid in show_ids
                }
                for future in as_completed(futures):
                    try:
                        result = future.result()
                        total_results['downloaded'] += result.get('downloaded', 0)
                        total_results['skipped'] += result.get('skipped', 0)
                        total_results['failed'] += result.get('failed', 0)
                    except Exception as e:
                        print(f"Error: {e}")
        else:
            for show_id in show_ids:
                result = process_show(show_id, config, limit=args.limit, days=args.days,
                                      browser=args.browser)
                total_results['downloaded'] += result.get('downloaded', 0)
                total_results['skipped'] += result.get('skipped', 0)
                total_results['failed'] += result.get('failed', 0)

        # Final summary
        print(f"\n{'=' * 60}")
        print("TOTAL SUMMARY")
        print(f"{'=' * 60}")
        print(f"  Shows processed: {len(show_ids)}")
        print(f"  New transcripts: {total_results['downloaded']}")
        print(f"  Skipped (exist): {total_results['skipped']}")
        print(f"  Failed: {total_results['failed']}")


if __name__ == '__main__':
    main()
