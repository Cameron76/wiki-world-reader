"""MediaWiki Action API full category & canonical slug sync + persistent local disk image pre-cacher (v0.11)."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import re
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Set, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import httpx
import yaml

from engine.calibrator import export_synced_overlay, rebuild_price_anchors, strip_wikitext
from engine.db import (
    DATA_DIR,
    DEFAULT_DB_PATH,
    get_conn,
    get_stored_revids,
    has_disk_cached_image,
    init_db,
    now_iso,
    set_sync_value,
    upsert_page,
    upsert_thumb_mappings,
    write_disk_cached_image,
)

BUNDLE_ROOT = Path(getattr(sys, "_MEIPASS", PROJECT_ROOT))
DEFAULT_PACK_YAML = BUNDLE_ROOT / "packs" / "harry_potter" / "pack.yaml"
DEFAULT_OVERLAY_JSON = DATA_DIR / "synced_overlay.json"
FRONTEND_HTML = BUNDLE_ROOT / "frontend" / "index.html"


def _request_with_backoff(client: httpx.Client, url: str, params: Dict[str, str], max_retries: int = 4) -> Dict:
    for attempt in range(max_retries):
        resp = client.get(url, params=params, timeout=30.0)
        if resp.status_code in (429, 503):
            wait_sec = int(resp.headers.get("Retry-After", 4 * (attempt + 1)))
            print(f"[Rate-Limit Backoff] HTTP {resp.status_code}, waiting {wait_sec}s...")
            time.sleep(wait_sec)
            continue
        resp.raise_for_status()
        return resp.json()
    raise RuntimeError("MediaWiki API request failed after retries")


def extract_frontend_canonical_titles(html_path: Path = FRONTEND_HTML) -> List[str]:
    """Extract every canonical wikiSlug referenced by built-in shops, goods, and recipes in frontend/index.html."""
    if not html_path.exists():
        return []
    raw = html_path.read_text(encoding="utf-8", errors="ignore")
    slugs = re.findall(r'wikiSlug\s*:\s*"([^"]+)"', raw)
    titles: List[str] = []
    seen: Set[str] = set()
    for slug in slugs:
        decoded = urllib.parse.unquote(slug).replace("_", " ").strip()
        if decoded and decoded.lower() not in seen:
            seen.add(decoded.lower())
            titles.append(decoded)
    return titles


def discover_category_pages(
    api_url: str,
    user_agent: str,
    category_routes: Dict[str, str],
    max_per_category: int = 500,
) -> Dict[str, str]:
    title_to_bucket: Dict[str, str] = {}
    headers = {"User-Agent": user_agent}
    with httpx.Client(headers=headers, follow_redirects=True) as client:
        for cat_name, bucket in category_routes.items():
            cmcontinue = None
            fetched = 0
            scanned = 0
            max_scan = max(250, max_per_category * 4)
            while fetched < max_per_category and scanned < max_scan:
                params = {
                    "action": "query",
                    "list": "categorymembers",
                    "cmtitle": cat_name,
                    "cmnamespace": "0",
                    "cmlimit": str(min(500, max_per_category - fetched + 50)),
                    "format": "json",
                    "formatversion": "2",
                }
                if cmcontinue:
                    params["cmcontinue"] = cmcontinue
                data = _request_with_backoff(client, api_url, params)
                members = data.get("query", {}).get("categorymembers", [])
                scanned += len(members)
                for m in members:
                    title = m.get("title", "")
                    if title and title not in title_to_bucket:
                        title_to_bucket[title] = bucket
                        fetched += 1
                        if fetched >= max_per_category:
                            break
                cmcontinue = data.get("continue", {}).get("cmcontinue")
                if not cmcontinue or not members:
                    break
                time.sleep(0.15)
    return title_to_bucket


def fetch_pages_by_map(
    api_url: str,
    wiki_base_url: str,
    user_agent: str,
    title_to_bucket: Dict[str, str],
    db_path: Path = DEFAULT_DB_PATH,
) -> Tuple[int, int]:
    stored = get_stored_revids(db_path)
    lower_bucket_map = {k.lower(): v for k, v in title_to_bucket.items()}
    titles = list(title_to_bucket.keys())
    updated = 0
    skipped = 0
    headers = {"User-Agent": user_agent}
    batch_size = 50

    with httpx.Client(headers=headers, follow_redirects=True) as client:
        for i in range(0, len(titles), batch_size):
            batch = titles[i : i + batch_size]
            meta_json = _request_with_backoff(
                client,
                api_url,
                {
                    "action": "query",
                    "prop": "revisions",
                    "rvprop": "ids",
                    "redirects": "1",
                    "titles": "|".join(batch),
                    "format": "json",
                    "formatversion": "2",
                },
            )
            m_query = meta_json.get("query", {})
            norm_to_orig = {n["to"]: n["from"] for n in m_query.get("normalized", [])}
            redir_to_orig = {r["to"]: r["from"] for r in m_query.get("redirects", [])}

            to_fetch: List[str] = []
            for page in m_query.get("pages", []):
                if page.get("missing"):
                    continue
                title = page["title"]
                orig = redir_to_orig.get(title, title)
                orig = norm_to_orig.get(orig, orig)
                if orig.lower() in lower_bucket_map and title.lower() not in lower_bucket_map:
                    lower_bucket_map[title.lower()] = lower_bucket_map[orig.lower()]
                revs = page.get("revisions", [])
                latest_rev = revs[0]["revid"] if revs else 0
                if stored.get(title) == latest_rev and latest_rev > 0:
                    skipped += 1
                else:
                    to_fetch.append(title)

            if not to_fetch:
                continue

            content_json = _request_with_backoff(
                client,
                api_url,
                {
                    "action": "query",
                    "prop": "revisions|categories|pageimages",
                    "rvprop": "ids|content",
                    "rvslots": "main",
                    "cllimit": "max",
                    "piprop": "thumbnail",
                    "pilicense": "any",
                    "pilimit": "50",
                    "pithumbsize": "240",
                    "redirects": "1",
                    "titles": "|".join(to_fetch),
                    "format": "json",
                    "formatversion": "2",
                },
            )
            c_query = content_json.get("query", {})
            c_norm = {n["to"]: n["from"] for n in c_query.get("normalized", [])}
            c_redir = {r["to"]: r["from"] for r in c_query.get("redirects", [])}
            thumb_aliases: Dict[str, str] = {}

            for page in c_query.get("pages", []):
                if page.get("missing"):
                    continue
                title = page["title"]
                page_id = int(page["pageid"])
                revs = page.get("revisions", [])
                if not revs:
                    continue
                revid = int(revs[0]["revid"])
                wikitext = revs[0].get("slots", {}).get("main", {}).get("content", "")
                plain = strip_wikitext(wikitext)[:1200]
                cats = [c["title"] for c in page.get("categories", [])]
                url = wiki_base_url + urllib.parse.quote(title.replace(" ", "_"))
                image_url = page.get("thumbnail", {}).get("source", "")
                bucket = lower_bucket_map.get(title.lower(), "books")
                upsert_page(page_id, title, revid, bucket, wikitext, plain, cats, url, image_url, db_path)
                thumb_aliases[title] = image_url
                if title in redir_to_orig:
                    thumb_aliases[redir_to_orig[title]] = image_url
                    orig2 = norm_to_orig.get(redir_to_orig[title])
                    if orig2:
                        thumb_aliases[orig2] = image_url
                if title in norm_to_orig:
                    thumb_aliases[norm_to_orig[title]] = image_url
                if title in c_redir:
                    thumb_aliases[c_redir[title]] = image_url
                if title in c_norm:
                    thumb_aliases[c_norm[title]] = image_url
                updated += 1

            upsert_thumb_mappings(thumb_aliases, db_path)
            time.sleep(0.15)

    return updated, skipped


def prewarm_disk_images(user_agent: str, db_path: Path = DEFAULT_DB_PATH, workers: int = 10) -> Tuple[int, int]:
    """Download all known Wiki thumbnail URLs to local disk (data/cache/images/) so zero external requests are needed."""
    with get_conn(db_path) as conn:
        urls: Set[str] = {
            r["image_url"]
            for r in conn.execute(
                "SELECT DISTINCT image_url FROM wiki_pages WHERE image_url != '' "
                "UNION SELECT DISTINCT image_url FROM thumb_cache WHERE image_url != ''"
            ).fetchall()
            if r["image_url"]
        }

    missing_urls = [u for u in urls if not has_disk_cached_image(u)]
    already_cached = len(urls) - len(missing_urls)
    if not missing_urls:
        return 0, already_cached

    downloaded = 0
    headers = {"User-Agent": user_agent}
    limits = httpx.Limits(max_connections=workers, max_keepalive_connections=workers)
    with httpx.Client(headers=headers, follow_redirects=True, timeout=20.0, limits=limits) as client:
        def _dl(u: str) -> bool:
            try:
                r = client.get(u)
                r.raise_for_status()
                mt = r.headers.get("content-type", "image/jpeg").split(";")[0].strip()
                if mt.startswith("image/") and r.content:
                    write_disk_cached_image(u, r.content, mt)
                    return True
            except Exception:
                pass
            return False

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_dl, u) for u in missing_urls]
            for f in as_completed(futs):
                if f.result():
                    downloaded += 1

    return downloaded, already_cached


def import_from_xml_dump(xml_path: Path, pack_cfg: Dict, db_path: Path = DEFAULT_DB_PATH) -> int:
    imported = 0
    for _, elem in ET.iterparse(str(xml_path), events=("end",)):
        if not elem.tag.endswith("page"):
            continue
        title_el = elem.find("./{*}title")
        id_el = elem.find("./{*}id")
        rev_el = elem.find("./{*}revision")
        if title_el is not None and id_el is not None and rev_el is not None:
            title = title_el.text or ""
            rev_id_el = rev_el.find("./{*}id")
            text_el = rev_el.find("./{*}text")
            wikitext = (text_el.text or "") if text_el is not None else ""
            plain = strip_wikitext(wikitext)[:1200]
            low = wikitext[:600].lower()
            bucket = "creatures" if "species" in low or "creature" in low else "herbs" if "ingredient" in low or "plant" in low else "books"
            url = pack_cfg["wiki_base_url"] + urllib.parse.quote(title.replace(" ", "_"))
            upsert_page(
                int(id_el.text),
                title,
                int(rev_id_el.text) if rev_id_el is not None else 1,
                bucket,
                wikitext,
                plain,
                [],
                url,
                "",
                db_path,
            )
            imported += 1
        elem.clear()
    return imported


def run_sync(
    mode: str = "categories",
    pack_yaml: Path = DEFAULT_PACK_YAML,
    xml_path: Path = None,
    limit_per_cat: int = None,
    cache_images: bool = True,
) -> Dict:
    init_db(DEFAULT_DB_PATH)
    pack_cfg = yaml.safe_load(pack_yaml.read_text(encoding="utf-8"))
    max_per_cat = limit_per_cat or int(pack_cfg.get("max_pages_per_category", 500))

    if xml_path is not None:
        updated = import_from_xml_dump(xml_path, pack_cfg, DEFAULT_DB_PATH)
        skipped = 0
    elif mode == "seed":
        seeds = list(pack_cfg.get("seed_pages", [])) + extract_frontend_canonical_titles(FRONTEND_HTML)
        title_map = {t: "reference" for t in seeds}
        updated, skipped = fetch_pages_by_map(
            pack_cfg["wiki_api_url"], pack_cfg["wiki_base_url"], pack_cfg["user_agent"], title_map, DEFAULT_DB_PATH
        )
    else:
        title_map = discover_category_pages(
            pack_cfg["wiki_api_url"],
            pack_cfg["user_agent"],
            pack_cfg.get("category_routes", {}),
            max_per_category=max_per_cat,
        )
        # Also include every seed_page and built-in frontend wikiSlug so 100% of game entries are cached locally
        existing_lower = {k.lower() for k in title_map}
        for extra in list(pack_cfg.get("seed_pages", [])) + extract_frontend_canonical_titles(FRONTEND_HTML):
            if extra and extra.lower() not in existing_lower:
                title_map[extra] = "reference"
                existing_lower.add(extra.lower())

        updated, skipped = fetch_pages_by_map(
            pack_cfg["wiki_api_url"], pack_cfg["wiki_base_url"], pack_cfg["user_agent"], title_map, DEFAULT_DB_PATH
        )

    anchors = rebuild_price_anchors(DEFAULT_DB_PATH)
    img_dl, img_cached = (0, 0)
    if cache_images:
        img_dl, img_cached = prewarm_disk_images(pack_cfg["user_agent"], DEFAULT_DB_PATH)

    set_sync_value("last_sync_at", now_iso(), DEFAULT_DB_PATH)
    overlay = export_synced_overlay(pack_yaml, DEFAULT_OVERLAY_JSON, DEFAULT_DB_PATH)
    return {
        "mode": mode,
        "updated_pages": updated,
        "skipped_pages": skipped,
        "price_anchors": anchors,
        "images_downloaded": img_dl,
        "images_on_disk": img_dl + img_cached,
        "synced_pages_total": overlay["synced_pages_count"],
        "dynamic_items_count": len(overlay.get("dynamic_items", [])),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Wiki World Reader v0.11 Full Category & Disk Cache Sync CLI")
    parser.add_argument("--mode", choices=["categories", "seed"], default="categories")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--pack", type=Path, default=DEFAULT_PACK_YAML)
    parser.add_argument("--from-xml", type=Path, default=None)
    parser.add_argument("--no-images", action="store_true", help="Skip pre-downloading thumbnail files to disk")
    args = parser.parse_args()
    res = run_sync(
        mode=args.mode,
        pack_yaml=args.pack,
        xml_path=args.from_xml,
        limit_per_cat=args.limit,
        cache_images=not args.no_images,
    )
    print("[Sync Complete]", res)
