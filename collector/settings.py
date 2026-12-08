"""Project paths and options.

The defaults work on the user's PC with no config at all. To change them, copy
config.example.json (project root) to config.json and edit it. Relative paths in
config.json are taken from the project root. The environment variable STONKS_ARCHIVE
overrides the archive path for every tool. STONKS_PROJECT overrides the project root
(the updater sets it, so a frozen exe finds config.json next to its folder).
"""
import json
import os

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_NAME = "config.json"
PRICECHART_DEFAULT = r"C:\PriceChart_development"
ARCHIVE_ENV = "STONKS_ARCHIVE"
PROJECT_ENV = "STONKS_PROJECT"
COLD_DEFAULT = r"C:\StormwindStonks_cold" if os.name == "nt" else "~/stormwindstonks_cold"
COLD_REMOTE_DEFAULT = "/srv/stormwindstonks/data/archive"
WOW_DEFAULT = r"C:\Program Files (x86)\World of Warcraft\_forever_"


def project():
    return os.environ.get(PROJECT_ENV) or PROJECT


def load(root=None):
    path = os.path.join(root or project(), CONFIG_NAME)
    try:
        with open(path, encoding="utf-8") as f:
            config = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise SystemExit(f"Could not read {path}: {e}")
    if not isinstance(config, dict):
        raise SystemExit(f"{path} must hold one JSON object.")
    return config


def _path(value, root):
    value = os.path.expandvars(os.path.expanduser(value))
    return os.path.normpath(value if os.path.isabs(value) else os.path.join(root, value))


def archive_root(root=None, config=None, env=None):
    root = root or project()
    env = os.environ if env is None else env
    if env.get(ARCHIVE_ENV):
        return _path(env[ARCHIVE_ENV], root)
    config = load(root) if config is None else config
    return _path(config.get("archive") or os.path.join("data", "archive"), root)


def logs_dir(root=None, config=None):
    root = root or project()
    config = load(root) if config is None else config
    return _path(config.get("logs") or os.path.join("data", "logs"), root)


def public_dir(root=None, config=None):
    root = root or project()
    config = load(root) if config is None else config
    return _path(config.get("public") or os.path.join("data", "public"), root)


def pricechart_root(root=None, config=None):
    root = root or project()
    config = load(root) if config is None else config
    return _path(config.get("pricechart") or PRICECHART_DEFAULT, root)


def cold_dir(root=None, config=None):
    """Cold storage folder on the PC (hourly files older than 90 days, collector/cold.py)."""
    root = root or project()
    config = load(root) if config is None else config
    return _path(config.get("cold_dir") or COLD_DEFAULT, root)


def wow_dir(root=None, config=None):
    """WoW Forever client folder (holds WTF/), for the Stonks Reader tooltip import. Missing on a server: fine."""
    root = root or project()
    config = load(root) if config is None else config
    return _path(config.get("wow_dir") or WOW_DEFAULT, root)


def regions(known, root=None, config=None):
    """Regions to fetch for --region ALL: config "regions" (in markets.json order), else every known region."""
    config = load(root) if config is None else config
    wanted = [r.upper() for r in config.get("regions") or []]
    unknown = [r for r in wanted if r not in known]
    if unknown:
        raise SystemExit(f"config.json names unknown region {', '.join(unknown)}. Known: {', '.join(known)}.")
    return [r for r in known if r in wanted] if wanted else list(known)
