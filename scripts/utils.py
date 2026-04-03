"""
Transcripta Utilities

Shared path helpers and config loading for the Transcripta pipeline.
"""

from pathlib import Path


def get_project_root():
    """Return the Transcripta project root directory."""
    return Path(__file__).parent.parent


def get_data_dir():
    """Return the data directory (project_root/data)."""
    return get_project_root() / 'data'


def get_config_path():
    """Return the path to podcasts.yaml config file."""
    return get_project_root() / 'config' / 'podcasts.yaml'


def load_config():
    """Load podcast configuration from podcasts.yaml.

    Returns:
        dict: Podcast configuration, or empty dict if file not found.
    """
    import yaml
    config_path = get_config_path()
    if not config_path.exists():
        return {}
    with open(config_path) as f:
        return yaml.safe_load(f) or {}
