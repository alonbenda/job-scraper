"""
Paths, tunables, logging setup and config.json / DB keyword helpers.
"""

import json
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

import db

logger = logging.getLogger(__name__)


SCRIPT_DIR = Path(__file__).parent


CONFIG_FILE = SCRIPT_DIR / "config.json"


SEEN_JOBS_FILE = SCRIPT_DIR / "seen_jobs.json"


MIN_DESC_CHARS = 300  # Shorter page text is a JS app's nav/header, not a job description


DESC_FETCH_DELAY = (0.5, 1.5)  # random pause (seconds) between description fetches, to look less robotic


MAX_DESC_FETCHES_PER_RUN = 100  # Cap on description fetches for jobs without a role keyword in the title


LOG_FILE = SCRIPT_DIR / "scraper.log"


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        RotatingFileHandler(LOG_FILE, maxBytes=2_000_000, backupCount=3, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)


def load_config() -> dict:
    if CONFIG_FILE.exists():
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    logger.error(f"Config file not found: {CONFIG_FILE}")
    sys.exit(1)


_KEYWORD_CONFIG_KEYS = {
    "role": "role_keywords",
    "field": "field_keywords",
    "exclude": "exclude_keywords",
    "location": "location_filter",
}


def apply_db_keywords(config: dict) -> dict:
    """
    Overlay the combined users' filter keywords (Supabase `keywords` table, see
    db.combine_keyword_rows) onto config, so the scraper stores every job that
    could match at least one user. config.json's lists are only the fallback:
    used when Supabase isn't configured, the table is unreachable, or nobody
    has any keywords yet.
    """
    if not db.is_configured():
        return config
    rows = db.get_keyword_rows()
    combined = db.combine_keyword_rows(rows) if rows is not None else None
    if combined is None:
        logger.warning("No usable keywords in Supabase — using config.json's lists.")
        return config
    for kind, key in _KEYWORD_CONFIG_KEYS.items():
        config[key] = combined[kind]
    logger.info(f"Using combined user keywords from Supabase "
                f"({len(combined['role'])} role, {len(combined['field'])} field, "
                f"{len(combined['exclude'])} exclude, {len(combined['location'])} location).")
    return config


def save_config(config: dict):
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
    logger.info(f"Config saved to {CONFIG_FILE}")
