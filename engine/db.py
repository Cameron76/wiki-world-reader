"""Local SQLite storage & persistent disk cache layer (data/world.db & data/cache/images, v0.11)."""
import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_env_data_dir = os.environ.get("WIKI_WORLD_DATA_DIR", "").strip()
DATA_DIR = Path(_env_data_dir).expanduser().resolve() if _env_data_dir else (Path(__file__).resolve().parent.parent / "data")
DEFAULT_DB_PATH = DATA_DIR / "world.db"
IMAGE_CACHE_DIR = DATA_DIR / "cache" / "images"


def get_conn(db_path: Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db(db_path: Path = DEFAULT_DB_PATH) -> None:
    IMAGE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with get_conn(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS wiki_pages (
                page_id INTEGER PRIMARY KEY,
                title TEXT UNIQUE NOT NULL,
                revid INTEGER NOT NULL,
                bucket TEXT DEFAULT 'books',
                wikitext TEXT NOT NULL,
                plain_excerpt TEXT DEFAULT '',
                categories_json TEXT DEFAULT '[]',
                wiki_url TEXT DEFAULT '',
                image_url TEXT DEFAULT '',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS price_anchors (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                page_title TEXT NOT NULL,
                item_label TEXT NOT NULL,
                raw_price_text TEXT NOT NULL,
                knuts_value INTEGER NOT NULL,
                source_type TEXT NOT NULL DEFAULT 'canon',
                context_snippet TEXT DEFAULT '',
                updated_at TEXT NOT NULL,
                UNIQUE(page_title, item_label, raw_price_text)
            );

            CREATE TABLE IF NOT EXISTS sync_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS thumb_cache (
                norm_title TEXT PRIMARY KEY,
                image_url TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS player_saves (
                slot TEXT PRIMARY KEY,
                state_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        # Safe forward migration for legacy world.db files (pre-v0.4 -> v0.11)
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(wiki_pages)").fetchall()}
        if "bucket" not in cols:
            conn.execute("ALTER TABLE wiki_pages ADD COLUMN bucket TEXT DEFAULT 'books'")
        if "image_url" not in cols:
            conn.execute("ALTER TABLE wiki_pages ADD COLUMN image_url TEXT DEFAULT ''")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_title_key(title: str) -> str:
    return (title or "").replace("_", " ").strip().lower()


def get_sync_value(key: str, db_path: Path = DEFAULT_DB_PATH) -> Optional[str]:
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT value FROM sync_state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None


def set_sync_value(key: str, value: str, db_path: Path = DEFAULT_DB_PATH) -> None:
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO sync_state(key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, value, now_iso()),
        )


def get_stored_revids(db_path: Path = DEFAULT_DB_PATH) -> Dict[str, int]:
    with get_conn(db_path) as conn:
        rows = conn.execute("SELECT title, revid FROM wiki_pages").fetchall()
        return {r["title"]: r["revid"] for r in rows}


def upsert_thumb_mappings(mappings: Dict[str, str], db_path: Path = DEFAULT_DB_PATH) -> None:
    if not mappings:
        return
    ts = now_iso()
    rows = [(normalize_title_key(k), v or "", ts) for k, v in mappings.items() if normalize_title_key(k)]
    if not rows:
        return
    with get_conn(db_path) as conn:
        conn.executemany(
            """
            INSERT INTO thumb_cache(norm_title, image_url, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(norm_title) DO UPDATE SET
                image_url = CASE WHEN excluded.image_url != '' THEN excluded.image_url ELSE thumb_cache.image_url END,
                updated_at = excluded.updated_at
            """,
            rows,
        )


def lookup_cached_thumbs(titles: List[str], db_path: Path = DEFAULT_DB_PATH) -> Tuple[Dict[str, str], List[str]]:
    """Return (known_map_by_norm_title, missing_original_titles) from local SQLite thumb_cache & wiki_pages."""
    norm_to_orig: Dict[str, str] = {}
    for t in titles:
        nk = normalize_title_key(t)
        if nk and nk not in norm_to_orig:
            norm_to_orig[nk] = t.replace("_", " ").strip()
    if not norm_to_orig:
        return {}, []

    found: Dict[str, str] = {}
    placeholders = ",".join("?" for _ in norm_to_orig)
    keys = list(norm_to_orig.keys())

    with get_conn(db_path) as conn:
        for row in conn.execute(
            f"SELECT norm_title, image_url FROM thumb_cache WHERE norm_title IN ({placeholders})",
            keys,
        ).fetchall():
            found[row["norm_title"]] = row["image_url"]

        still_needed = [k for k in keys if k not in found]
        if still_needed:
            ph2 = ",".join("?" for _ in still_needed)
            for row in conn.execute(
                f"SELECT LOWER(title) AS nk, image_url FROM wiki_pages WHERE LOWER(title) IN ({ph2})",
                still_needed,
            ).fetchall():
                if row["image_url"]:
                    found[row["nk"]] = row["image_url"]

    missing_orig = [orig for nk, orig in norm_to_orig.items() if nk not in found]
    return found, missing_orig


def _image_cache_paths(url: str, cache_dir: Path = IMAGE_CACHE_DIR) -> Tuple[Path, Path]:
    digest = hashlib.sha256(url.strip().encode("utf-8")).hexdigest()[:28]
    return cache_dir / f"{digest}.bin", cache_dir / f"{digest}.meta"


def read_disk_cached_image(url: str, cache_dir: Path = IMAGE_CACHE_DIR) -> Optional[Tuple[bytes, str]]:
    bin_path, meta_path = _image_cache_paths(url, cache_dir)
    if bin_path.exists():
        media_type = "image/jpeg"
        if meta_path.exists():
            media_type = meta_path.read_text(encoding="utf-8").strip() or "image/jpeg"
        return bin_path.read_bytes(), media_type
    return None


def write_disk_cached_image(url: str, content: bytes, media_type: str, cache_dir: Path = IMAGE_CACHE_DIR) -> None:
    if not content:
        return
    cache_dir.mkdir(parents=True, exist_ok=True)
    bin_path, meta_path = _image_cache_paths(url, cache_dir)
    tmp_bin = bin_path.with_suffix(".tmp")
    tmp_bin.write_bytes(content)
    tmp_bin.replace(bin_path)
    meta_path.write_text(media_type or "image/jpeg", encoding="utf-8")


def has_disk_cached_image(url: str, cache_dir: Path = IMAGE_CACHE_DIR) -> bool:
    bin_path, _ = _image_cache_paths(url, cache_dir)
    return bin_path.exists()


def load_player_save(slot: str = "default", db_path: Path = DEFAULT_DB_PATH) -> Optional[Dict[str, Any]]:
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT state_json FROM player_saves WHERE slot = ?", (slot,)).fetchone()
        if not row:
            return None
        try:
            return json.loads(row["state_json"])
        except Exception:
            return None


def save_player_save(state_obj: Dict[str, Any], slot: str = "default", db_path: Path = DEFAULT_DB_PATH) -> None:
    payload = json.dumps(state_obj, ensure_ascii=False)
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO player_saves(slot, state_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(slot) DO UPDATE SET
                state_json = excluded.state_json,
                updated_at = excluded.updated_at
            """,
            (slot, payload, now_iso()),
        )


def upsert_page(
    page_id: int,
    title: str,
    revid: int,
    bucket: str,
    wikitext: str,
    plain_excerpt: str,
    categories: List[str],
    wiki_url: str,
    image_url: str = "",
    db_path: Path = DEFAULT_DB_PATH,
) -> None:
    ts = now_iso()
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO wiki_pages(page_id, title, revid, bucket, wikitext, plain_excerpt, categories_json, wiki_url, image_url, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(page_id) DO UPDATE SET
                title = excluded.title,
                revid = excluded.revid,
                bucket = CASE WHEN excluded.bucket = 'reference' AND wiki_pages.bucket != 'reference' THEN wiki_pages.bucket ELSE excluded.bucket END,
                wikitext = excluded.wikitext,
                plain_excerpt = excluded.plain_excerpt,
                categories_json = excluded.categories_json,
                wiki_url = excluded.wiki_url,
                image_url = CASE WHEN excluded.image_url != '' THEN excluded.image_url ELSE wiki_pages.image_url END,
                updated_at = excluded.updated_at
            """,
            (
                page_id,
                title,
                revid,
                bucket,
                wikitext,
                plain_excerpt,
                json.dumps(categories, ensure_ascii=False),
                wiki_url,
                image_url or "",
                ts,
            ),
        )
        if image_url:
            conn.execute(
                """
                INSERT INTO thumb_cache(norm_title, image_url, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(norm_title) DO UPDATE SET image_url = excluded.image_url, updated_at = excluded.updated_at
                """,
                (normalize_title_key(title), image_url, ts),
            )


def upsert_price_anchor(
    page_title: str,
    item_label: str,
    raw_price_text: str,
    knuts_value: int,
    context_snippet: str,
    source_type: str = "canon",
    db_path: Path = DEFAULT_DB_PATH,
) -> None:
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO price_anchors(page_title, item_label, raw_price_text, knuts_value, source_type, context_snippet, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(page_title, item_label, raw_price_text) DO UPDATE SET
                knuts_value = excluded.knuts_value,
                source_type = excluded.source_type,
                context_snippet = excluded.context_snippet,
                updated_at = excluded.updated_at
            """,
            (page_title, item_label, raw_price_text, knuts_value, source_type, context_snippet, now_iso()),
        )


def get_db_summary(db_path: Path = DEFAULT_DB_PATH, cache_dir: Path = IMAGE_CACHE_DIR) -> Dict[str, Any]:
    cached_files = sum(1 for _ in cache_dir.glob("*.bin")) if cache_dir.exists() else 0
    with get_conn(db_path) as conn:
        pages_count = conn.execute("SELECT COUNT(*) AS c FROM wiki_pages").fetchone()["c"]
        anchors_count = conn.execute("SELECT COUNT(*) AS c FROM price_anchors").fetchone()["c"]
        thumbs_count = conn.execute("SELECT COUNT(*) AS c FROM thumb_cache WHERE image_url != ''").fetchone()["c"]
        has_save = conn.execute("SELECT COUNT(*) AS c FROM player_saves WHERE slot = 'default'").fetchone()["c"] > 0
        last_sync = get_sync_value("last_sync_at", db_path)
        return {
            "pages_count": pages_count,
            "anchors_count": anchors_count,
            "thumbs_cached_count": thumbs_count,
            "disk_images_count": cached_files,
            "has_local_save": has_save,
            "last_sync_at": last_sync,
        }
