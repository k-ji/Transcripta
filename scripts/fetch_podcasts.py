#!/usr/bin/env python3
"""
Podcast RSS Fetcher & Transcriber

Downloads and transcribes podcasts from multiple RSS feeds.
- Downloads transcripts if available in RSS feed
- Transcribes audio using Whisper if no transcript available
- Supports Apple Podcast URLs (auto-converts to RSS)

Usage:
    python fetch_podcasts.py                       # Process all RSS podcasts
    python fetch_podcasts.py --podcast oddlots     # Process specific podcast
    python fetch_podcasts.py --list                # List configured podcasts
    python fetch_podcasts.py --add-url "https://podcasts.apple.com/..."
    python fetch_podcasts.py --days 7 --limit 5    # Recent episodes only

Config file: config/podcasts.yaml (entries with type=rss or no type field)
"""

import requests
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
import re
import os
import sys
import json
import argparse
from pathlib import Path
from typing import Optional
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading

# Add scripts dir to path for local imports
sys.path.insert(0, str(Path(__file__).parent))
from utils import get_project_root, get_data_dir, get_config_path, load_config

# MLX Whisper is not thread-safe (concurrent GPU access causes SIGSEGV)
_mlx_lock = threading.Lock()

# MLX Whisper model mapping (Apple Silicon optimized)
MLX_WHISPER_MODELS = {
    'tiny': 'mlx-community/whisper-tiny-mlx',
    'base': 'mlx-community/whisper-base-mlx',
    'small': 'mlx-community/whisper-small-mlx',
    'medium': 'mlx-community/whisper-medium-mlx',
    'large': 'mlx-community/whisper-large-v3-mlx',
    'large-v3': 'mlx-community/whisper-large-v3-mlx',
}


def save_config(config: dict):
    """Save podcast configuration to YAML."""
    config_path = get_config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        import yaml
        with open(config_path, 'w') as f:
            yaml.dump(config, f, default_flow_style=False, sort_keys=False)
    except ImportError:
        # Fallback to JSON
        json_path = config_path.with_suffix('.json')
        with open(json_path, 'w') as f:
            json.dump(config, f, indent=2)


def get_rss_from_apple_url(apple_url: str) -> Optional[dict]:
    """
    Convert Apple Podcast URL to RSS feed URL using iTunes Lookup API.

    Supports formats:
    - https://podcasts.apple.com/us/podcast/macro-voices/id1079172742
    - https://podcasts.apple.com/podcast/id1079172742
    - https://itunes.apple.com/podcast/id1079172742

    Returns dict with 'name', 'rss_url', 'artwork' or None if failed.
    """
    match = re.search(r'/id(\d+)', apple_url)
    if not match:
        print(f"Could not extract podcast ID from URL: {apple_url}")
        return None

    podcast_id = match.group(1)
    lookup_url = f"https://itunes.apple.com/lookup?id={podcast_id}&entity=podcast"

    try:
        response = requests.get(lookup_url, timeout=10)
        response.raise_for_status()
        data = response.json()

        if data.get('resultCount', 0) == 0:
            print(f"No podcast found for ID: {podcast_id}")
            return None

        result = data['results'][0]
        return {
            'name': result.get('collectionName', 'Unknown Podcast'),
            'rss_url': result.get('feedUrl'),
            'artwork': result.get('artworkUrl600'),
            'artist': result.get('artistName', ''),
        }

    except Exception as e:
        print(f"Error looking up podcast: {e}")
        return None


def resolve_podcast_url(url: str) -> Optional[dict]:
    """
    Resolve any podcast URL to RSS feed info.
    Supports: Apple Podcasts, direct RSS URLs.

    Returns dict with 'name', 'rss_url' or None.
    """
    url = url.strip()

    # Apple Podcasts
    if 'podcasts.apple.com' in url or 'itunes.apple.com' in url:
        return get_rss_from_apple_url(url)

    # Direct RSS URL
    if url.endswith('.rss') or url.endswith('.xml') or 'feed' in url.lower():
        try:
            response = requests.get(url, timeout=10)
            root = ET.fromstring(response.content)
            title = root.find('.//channel/title')
            name = title.text if title is not None else 'Unknown Podcast'
            return {'name': name, 'rss_url': url}
        except:
            return {'name': 'Unknown Podcast', 'rss_url': url}

    # Try as direct RSS URL anyway
    try:
        response = requests.get(url, timeout=10)
        if '<rss' in response.text or '<feed' in response.text:
            root = ET.fromstring(response.content)
            title = (root.find('.//channel/title')
                     or root.find('.//{http://www.w3.org/2005/Atom}title'))
            name = title.text if title is not None else 'Unknown Podcast'
            return {'name': name, 'rss_url': url}
    except:
        pass

    print(f"Could not resolve URL: {url}")
    print("Supported: Apple Podcasts URLs, RSS feed URLs")
    return None


def parse_rss_feed(rss_url: str) -> list:
    """Parse podcast RSS feed and extract episode information."""
    try:
        headers = {
            'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36'
        }
        response = requests.get(rss_url, headers=headers, timeout=30)
        response.raise_for_status()

        root = ET.fromstring(response.content)
        episodes = []

        for item in root.findall('.//item'):
            episode = {}

            # Publication date
            pub_date_elem = item.find('pubDate')
            if pub_date_elem is not None and pub_date_elem.text:
                episode['date'] = pub_date_elem.text
                try:
                    dt = datetime.strptime(pub_date_elem.text, '%a, %d %b %Y %H:%M:%S %z')
                    episode['formatted_date'] = dt.strftime('%Y-%m-%d')
                except:
                    try:
                        dt = datetime.strptime(pub_date_elem.text, '%a, %d %b %Y %H:%M:%S %Z')
                        episode['formatted_date'] = dt.strftime('%Y-%m-%d')
                    except:
                        episode['formatted_date'] = pub_date_elem.text[:10]

            # Title
            title_elem = item.find('title')
            if title_elem is not None:
                episode['title'] = title_elem.text or 'Untitled'

            # Description
            desc_elem = item.find('description')
            if desc_elem is not None and desc_elem.text:
                description = re.sub(r'<[^>]+>', '', desc_elem.text)
                description = re.sub(r'\s+', ' ', description).strip()
                episode['description'] = description[:500]

            # Episode link (webpage URL)
            link_elem = item.find('link')
            if link_elem is not None and link_elem.text:
                episode['episode_url'] = link_elem.text.strip()

            # Audio URL (enclosure)
            enclosure = item.find('enclosure')
            if enclosure is not None:
                episode['audio_url'] = enclosure.get('url')
                episode['audio_type'] = enclosure.get('type', 'audio/mpeg')

            # Transcript link (multiple methods)
            transcript_link = None

            # Method 1: podcast:transcript namespace
            namespaces = [
                '{http://podcastindex.org/namespace/1.0}transcript',
                '{https://podcastindex.org/namespace/1.0}transcript',
            ]
            for ns in namespaces:
                transcripts = item.findall(f'.//{ns}')
                if transcripts:
                    for t in transcripts:
                        url = t.get('url')
                        if url and url.endswith(('.txt', '.srt', '.vtt', '.json')):
                            transcript_link = url
                            break
                    if transcript_link:
                        break

            # Method 2: Search for transcript in any element
            if not transcript_link:
                for elem in item.iter():
                    if elem.tag and 'transcript' in elem.tag.lower():
                        transcript_link = elem.get('url')
                        if transcript_link:
                            break

            episode['transcript_link'] = transcript_link
            episodes.append(episode)

        return episodes

    except Exception as e:
        print(f"Error parsing RSS feed: {e}")
        return []


def clean_filename(title: str, max_length: int = 100) -> str:
    """Clean title for use as filename."""
    safe_title = re.sub(r'[<>:"/\\|?*]', '', title)
    safe_title = re.sub(r'\s+', '_', safe_title)
    safe_title = re.sub(r'_+', '_', safe_title)
    return safe_title[:max_length].rstrip('_')


def download_transcript(episode: dict, output_dir: Path) -> Optional[str]:
    """Download transcript from URL if available."""
    transcript_url = episode.get('transcript_link')
    if not transcript_url:
        return None

    date = episode.get('formatted_date', 'unknown')
    title = episode.get('title', 'untitled')
    safe_title = clean_filename(title)
    filename = f"{date}-{safe_title}.txt"
    filepath = output_dir / filename

    if filepath.exists():
        return str(filepath)

    try:
        print(f"  Downloading transcript: {title[:50]}...")
        response = requests.get(transcript_url, timeout=30)
        response.raise_for_status()

        content = response.text

        # Handle SRT/VTT format - convert to plain text
        if transcript_url.endswith(('.srt', '.vtt')):
            content = convert_subtitle_to_text(content)

        filepath.write_text(content, encoding='utf-8')
        return str(filepath)

    except Exception as e:
        print(f"  Error downloading transcript: {e}")
        return None


def convert_subtitle_to_text(content: str) -> str:
    """Convert SRT/VTT subtitle format to plain text."""
    lines = []
    for line in content.split('\n'):
        line = line.strip()
        # Skip timestamp lines, sequence numbers, and WEBVTT header
        if not line:
            continue
        if re.match(r'^\d+$', line):  # Sequence number
            continue
        if re.match(r'\d{2}:\d{2}', line):  # Timestamp
            continue
        if line.startswith('WEBVTT') or line.startswith('NOTE'):
            continue
        lines.append(line)

    return '\n\n'.join(lines)


def transcribe_audio(episode: dict, output_dir: Path, model: str = 'base') -> Optional[str]:
    """Transcribe audio using MLX Whisper (Apple Silicon) or fallback to OpenAI Whisper."""
    audio_url = episode.get('audio_url')
    if not audio_url:
        print(f"  No audio URL for: {episode.get('title', 'unknown')}")
        return None

    date = episode.get('formatted_date', 'unknown')
    title = episode.get('title', 'untitled')
    safe_title = clean_filename(title)
    filename = f"{date}-{safe_title}.txt"
    filepath = output_dir / filename

    if filepath.exists():
        return str(filepath)

    # Try MLX Whisper first (Apple Silicon optimized, 10-15x faster)
    use_mlx = False
    try:
        import mlx_whisper
        use_mlx = True
    except ImportError:
        pass

    if not use_mlx:
        try:
            import whisper
        except ImportError:
            print("  No Whisper installed. Install with:")
            print("    pip install mlx-whisper   (recommended for Apple Silicon)")
            print("    pip install openai-whisper (CPU fallback)")
            return None

    tmp_path = None
    try:
        print(f"  Downloading audio: {title[:50]}...")

        # Download audio to temp file with timeout protection
        with tempfile.NamedTemporaryFile(suffix='.mp3', delete=False) as tmp:
            response = requests.get(audio_url, stream=True, timeout=(30, 60))
            response.raise_for_status()

            downloaded = 0
            max_size = 500 * 1024 * 1024  # 500MB max
            for chunk in response.iter_content(chunk_size=8192):
                tmp.write(chunk)
                downloaded += len(chunk)
                if downloaded > max_size:
                    raise Exception(f"File too large (>{max_size // 1024 // 1024}MB)")
            tmp_path = tmp.name

        if use_mlx:
            mlx_model = MLX_WHISPER_MODELS.get(model, MLX_WHISPER_MODELS['base'])
            print(f"  Transcribing with MLX Whisper ({model})...")
            with _mlx_lock:
                result = mlx_whisper.transcribe(tmp_path, path_or_hf_repo=mlx_model)
        else:
            print(f"  Transcribing with Whisper ({model}) [CPU - consider installing mlx-whisper for 10x speed]...")
            whisper_model = whisper.load_model(model)
            result = whisper_model.transcribe(tmp_path)

        # Clean up temp file
        os.unlink(tmp_path)
        tmp_path = None

        # Save transcript
        filepath.write_text(result['text'], encoding='utf-8')
        print(f"  Saved: {filename}")
        return str(filepath)

    except Exception as e:
        print(f"  Error transcribing: {e}")
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)
        return None


def try_import_to_db(podcast_id: str, filepath: str):
    """Try to auto-import transcript to database. Silent if DB module not available."""
    try:
        from podcast_db import import_transcript
        import_transcript(podcast_id, filepath)
    except ImportError:
        pass
    except Exception as e:
        print(f"  DB import warning: {e}")


def process_episode(args):
    """Process a single episode - for parallel execution."""
    episode, output_dir, has_transcripts, whisper_model, force_transcribe, podcast_id = args

    date = episode.get('formatted_date', 'unknown')
    title = episode.get('title', 'untitled')
    safe_title = clean_filename(title)
    expected_file = output_dir / f"{date}-{safe_title}.txt"

    if expected_file.exists() and not force_transcribe:
        return ('skipped', title)

    result = None

    # Try downloading transcript first
    if has_transcripts and episode.get('transcript_link'):
        result = download_transcript(episode, output_dir)

    # If no transcript, try transcribing audio
    if not result and (force_transcribe or not has_transcripts):
        result = transcribe_audio(episode, output_dir, whisper_model)

    if result:
        try_import_to_db(podcast_id, result)
        return ('downloaded', title)
    else:
        return ('failed', title)


def get_rss_config(config: dict) -> dict:
    """Filter config to only RSS podcast entries (type=rss, or no type field with rss_url present)."""
    rss_config = {}
    for pid, podcast in config.items():
        ptype = podcast.get('type', '')
        has_rss = 'rss_url' in podcast
        if ptype == 'rss' or (not ptype and has_rss) or (ptype == '' and has_rss):
            rss_config[pid] = podcast
    return rss_config


def process_podcast(podcast_id: str, config: dict, limit: int = None,
                    force_transcribe: bool = False, whisper_model: str = 'base',
                    workers: int = 1, days_back: int = None):
    """Process a single podcast - download transcripts or transcribe audio."""

    if podcast_id not in config:
        print(f"Unknown podcast: {podcast_id}")
        print(f"Available: {', '.join(config.keys())}")
        return {'downloaded': 0, 'skipped': 0, 'failed': 0}

    podcast = config[podcast_id]
    name = podcast['name']
    rss_url = podcast['rss_url']
    transcript_dir = get_data_dir() / 'transcripts' / podcast_id
    has_transcripts = podcast.get('has_transcripts', False)

    print(f"\n{'=' * 60}")
    print(f"Processing: {name}")
    print(f"{'=' * 60}")

    # Create output directory
    transcript_dir.mkdir(parents=True, exist_ok=True)

    # Parse RSS feed
    print(f"Fetching RSS feed...")
    episodes = parse_rss_feed(rss_url)

    if not episodes:
        print("No episodes found.")
        return {'downloaded': 0, 'skipped': 0, 'failed': 0}

    print(f"Found {len(episodes)} episodes")

    # Filter by title if configured
    title_filter = podcast.get('title_filter')
    if title_filter:
        before = len(episodes)
        episodes = [ep for ep in episodes if title_filter in ep.get('title', '')]
        print(f"Title filter '{title_filter}': {before} -> {len(episodes)} episodes")

    # Filter by date if --days specified
    if days_back:
        cutoff = (datetime.now() - timedelta(days=days_back)).strftime('%Y-%m-%d')
        before = len(episodes)
        episodes = [ep for ep in episodes if ep.get('formatted_date', '') >= cutoff]
        print(f"Date filter (last {days_back} days, >= {cutoff}): {before} -> {len(episodes)} episodes")

    # Limit episodes if specified
    if limit:
        episodes = episodes[:limit]
        print(f"Processing first {limit} episodes")

    # Process episodes
    downloaded = 0
    skipped = 0
    failed = 0

    # Prepare args for parallel processing
    episode_args = [
        (ep, transcript_dir, has_transcripts, whisper_model, force_transcribe, podcast_id)
        for ep in episodes
    ]

    # Use ThreadPool for downloads (I/O bound), but limit workers for Whisper (CPU bound)
    effective_workers = workers if has_transcripts else min(workers, 2)

    if effective_workers > 1 and has_transcripts:
        # Parallel download for podcasts with transcripts
        print(f"Processing with {effective_workers} workers...")
        with ThreadPoolExecutor(max_workers=effective_workers) as executor:
            futures = {executor.submit(process_episode, args): args[0] for args in episode_args}
            for future in as_completed(futures):
                try:
                    status, title = future.result()
                    if status == 'downloaded':
                        downloaded += 1
                    elif status == 'skipped':
                        skipped += 1
                    else:
                        failed += 1
                except Exception as e:
                    print(f"  Error: {e}")
                    failed += 1
    else:
        # Sequential processing (for Whisper or single worker)
        for args in episode_args:
            episode = args[0]
            date = episode.get('formatted_date', 'unknown')
            title = episode.get('title', 'untitled')
            safe_title = clean_filename(title)
            expected_file = transcript_dir / f"{date}-{safe_title}.txt"

            if expected_file.exists() and not force_transcribe:
                skipped += 1
                continue

            result = None

            # Try downloading transcript first
            if has_transcripts and episode.get('transcript_link'):
                result = download_transcript(episode, transcript_dir)

            # If no transcript, try transcribing audio
            if not result and (force_transcribe or not has_transcripts):
                result = transcribe_audio(episode, transcript_dir, whisper_model)

            if result:
                try_import_to_db(podcast_id, result)
                downloaded += 1
            else:
                failed += 1

    # Summary
    print(f"\nSummary for {name}:")
    print(f"  New transcripts: {downloaded}")
    print(f"  Skipped (exist): {skipped}")
    print(f"  Failed: {failed}")
    print(f"  Output: {transcript_dir}")

    return {'name': name, 'downloaded': downloaded, 'skipped': skipped, 'failed': failed}


def list_podcasts(config: dict):
    """List all configured RSS podcasts."""
    print("\nConfigured RSS Podcasts:")
    print("-" * 60)
    for pid, podcast in config.items():
        status = "transcripts in RSS" if podcast.get('has_transcripts') else "needs Whisper"
        print(f"  {pid:20} - {podcast['name']:25} ({status})")
    print("-" * 60)
    print(f"Config file: {get_config_path()}")


def add_podcast_interactive(config: dict):
    """Add a new podcast interactively."""
    print("\nAdd New Podcast")
    print("-" * 40)
    print("You can paste an Apple Podcast URL or RSS feed URL.")
    print("Example: https://podcasts.apple.com/us/podcast/macro-voices/id1079172742\n")

    url = input("Podcast URL (Apple Podcasts or RSS): ").strip()
    if not url:
        print("Cancelled.")
        return

    print("Looking up podcast...")
    info = resolve_podcast_url(url)

    if not info or not info.get('rss_url'):
        print("Could not find RSS feed for this podcast.")
        return

    name = info['name']
    rss_url = info['rss_url']

    print(f"\nFound: {name}")
    print(f"RSS: {rss_url}")

    # Generate podcast ID from name
    default_id = re.sub(r'[^a-z0-9]+', '', name.lower())[:20]
    podcast_id = input(f"Podcast ID [{default_id}]: ").strip().lower() or default_id

    if podcast_id in config:
        print(f"Podcast '{podcast_id}' already exists.")
        return

    # Check if RSS has transcripts
    print("Checking if RSS includes transcripts...")
    episodes = parse_rss_feed(rss_url)
    has_transcripts = any(ep.get('transcript_link') for ep in episodes[:10])

    if has_transcripts:
        print("  Found transcript links in RSS feed!")
    else:
        print("  No transcripts in RSS - will need Whisper to transcribe audio.")

    config[podcast_id] = {
        'name': name,
        'type': 'rss',
        'rss_url': rss_url,
        'has_transcripts': has_transcripts,
    }

    save_config(config)
    transcript_dir = get_data_dir() / 'transcripts' / podcast_id
    print(f"\nAdded '{name}' to config.")
    print(f"Transcripts will be saved to: {transcript_dir}")


def add_podcast_from_url(url: str, config: dict):
    """Add a podcast from URL (non-interactive)."""
    print(f"\nLooking up: {url}")

    info = resolve_podcast_url(url)

    if not info or not info.get('rss_url'):
        print("Could not find RSS feed for this podcast.")
        return False

    name = info['name']
    rss_url = info['rss_url']

    # Generate podcast ID
    podcast_id = re.sub(r'[^a-z0-9]+', '', name.lower())[:20]

    if podcast_id in config:
        print(f"Podcast '{name}' already exists as '{podcast_id}'")
        return False

    # Check for transcripts
    episodes = parse_rss_feed(rss_url)
    has_transcripts = any(ep.get('transcript_link') for ep in episodes[:10])

    config[podcast_id] = {
        'name': name,
        'type': 'rss',
        'rss_url': rss_url,
        'has_transcripts': has_transcripts,
    }

    save_config(config)

    status = "has transcripts" if has_transcripts else "needs Whisper"
    transcript_dir = get_data_dir() / 'transcripts' / podcast_id
    print(f"Added: {name} ({status})")
    print(f"  ID: {podcast_id}")
    print(f"  RSS: {rss_url}")
    print(f"  Output: {transcript_dir}")
    return True


def process_podcast_wrapper(args):
    """Wrapper for parallel podcast processing."""
    podcast_id, config, limit, force, model, workers, days_back = args
    try:
        return process_podcast(podcast_id, config, limit, force, model, workers, days_back)
    except Exception as e:
        print(f"Error processing {podcast_id}: {e}")
        return {'name': podcast_id, 'downloaded': 0, 'skipped': 0, 'failed': 0, 'error': str(e)}


def main():
    parser = argparse.ArgumentParser(
        description='Download and transcribe podcasts from RSS feeds',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='''
Examples:
  python fetch_podcasts.py                         # Process ALL RSS podcasts
  python fetch_podcasts.py --limit 10              # Latest 10 episodes each
  python fetch_podcasts.py --podcast oddlots       # Single podcast
  python fetch_podcasts.py --list                  # Show configured podcasts
  python fetch_podcasts.py --add-url "https://..."  # Add from Apple Podcasts URL
  python fetch_podcasts.py --days 7                # Last 7 days only
'''
    )
    parser.add_argument('--podcast', '-p', type=str, help='Process specific podcast by ID')
    parser.add_argument('--list', '-l', action='store_true', help='List configured podcasts')
    parser.add_argument('--add', '-a', action='store_true', help='Add new podcast interactively')
    parser.add_argument('--add-url', '-u', type=str, metavar='URL',
                        help='Add podcast from Apple Podcasts or RSS URL')
    parser.add_argument('--limit', '-n', type=int, help='Limit to N most recent episodes per podcast')
    parser.add_argument('--days', '-d', type=int, help='Only process episodes from the last N days')
    parser.add_argument('--force', '-f', action='store_true', help='Force re-transcribe existing files')
    parser.add_argument('--model', '-m', type=str, default='base',
                        choices=['tiny', 'base', 'small', 'medium', 'large', 'large-v3'],
                        help='Whisper model size (default: base)')
    parser.add_argument('--workers', '-w', type=int, default=4,
                        help='Number of parallel workers for episode downloads (default: 4)')
    parser.add_argument('--parallel-podcasts', '-P', type=int, default=2,
                        help='Number of podcasts to process in parallel (default: 2)')
    parser.add_argument('--transcripts-only', '-t', action='store_true',
                        help='Only process podcasts with transcripts in RSS (skip Whisper)')
    parser.add_argument('--whisper-only', '-W', action='store_true',
                        help='Only process podcasts that need Whisper transcription')

    args = parser.parse_args()

    # Load full config, then filter to RSS entries only
    full_config = load_config()
    config = get_rss_config(full_config)

    if args.list:
        list_podcasts(config)
        return

    if args.add:
        add_podcast_interactive(full_config)
        return

    if args.add_url:
        add_podcast_from_url(args.add_url, full_config)
        return

    if not config:
        print("No RSS podcasts configured. Add one with --add or --add-url")
        print(f"Config file: {get_config_path()}")
        return

    # Filter podcasts based on mode
    if args.transcripts_only:
        config = {k: v for k, v in config.items() if v.get('has_transcripts', False)}
        print(f"Transcripts-only mode: {len(config)} podcasts with RSS transcripts")
    elif args.whisper_only:
        config = {k: v for k, v in config.items() if not v.get('has_transcripts', False)}
        print(f"Whisper-only mode: {len(config)} podcasts needing transcription")

    # Process single podcast or all
    if args.podcast:
        process_podcast(args.podcast, config, args.limit, args.force, args.model,
                        args.workers, args.days)
    else:
        # Process all podcasts
        podcast_ids = list(config.keys())
        total_results = {'downloaded': 0, 'skipped': 0, 'failed': 0}

        if args.parallel_podcasts > 1:
            print(f"\nProcessing {len(podcast_ids)} podcasts with {args.parallel_podcasts} parallel workers...")
            podcast_args = [
                (pid, config, args.limit, args.force, args.model, args.workers, args.days)
                for pid in podcast_ids
            ]

            with ThreadPoolExecutor(max_workers=args.parallel_podcasts) as executor:
                futures = {executor.submit(process_podcast_wrapper, pa): pa[0] for pa in podcast_args}
                for future in as_completed(futures):
                    result = future.result()
                    if result:
                        total_results['downloaded'] += result.get('downloaded', 0)
                        total_results['skipped'] += result.get('skipped', 0)
                        total_results['failed'] += result.get('failed', 0)
        else:
            for podcast_id in podcast_ids:
                result = process_podcast(podcast_id, config, args.limit, args.force,
                                         args.model, args.workers, args.days)
                if result:
                    total_results['downloaded'] += result.get('downloaded', 0)
                    total_results['skipped'] += result.get('skipped', 0)
                    total_results['failed'] += result.get('failed', 0)

        # Final summary
        print(f"\n{'=' * 60}")
        print("TOTAL SUMMARY")
        print(f"{'=' * 60}")
        print(f"  Podcasts processed: {len(podcast_ids)}")
        print(f"  New transcripts: {total_results['downloaded']}")
        print(f"  Skipped (exist): {total_results['skipped']}")
        print(f"  Failed: {total_results['failed']}")


if __name__ == '__main__':
    main()
