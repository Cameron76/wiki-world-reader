"""Lightweight FastAPI local server with SQLite + persistent disk image/save caching (v0.11)."""
from collections import OrderedDict
from contextlib import asynccontextmanager
import json
from pathlib import Path
import sys
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from engine import __version__
from engine.db import (
    DEFAULT_DB_PATH,
    get_db_summary,
    init_db,
    load_player_save,
    lookup_cached_thumbs,
    read_disk_cached_image,
    save_player_save,
    upsert_thumb_mappings,
    write_disk_cached_image,
)
from engine.sync_wiki import DEFAULT_OVERLAY_JSON, DEFAULT_PACK_YAML, run_sync

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BUNDLE_ROOT = Path(getattr(sys, "_MEIPASS", PROJECT_ROOT))
FRONTEND_HTML = BUNDLE_ROOT / "frontend" / "index.html"
MAPS_DIR = BUNDLE_ROOT / "frontend" / "maps"

ALLOWED_IMAGE_HOSTS = {"static.wikia.nocookie.net", "vignette.wikia.nocookie.net"}
MAX_HOT_IMAGE_CACHE = 300
_HOT_IMAGE_CACHE: "OrderedDict[str, tuple[bytes, str]]" = OrderedDict()

FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<circle cx="32" cy="32" r="30" fill="#efe0be" stroke="#704e2d" stroke-width="4"/>'
    '<ellipse cx="25" cy="24" rx="5.5" ry="8" transform="rotate(-14 25 24)" fill="#5c3d24"/>'
    '<ellipse cx="27" cy="37" rx="4" ry="5" transform="rotate(-14 27 37)" fill="#5c3d24"/>'
    '<ellipse cx="39" cy="28" rx="5.5" ry="8" transform="rotate(14 39 28)" fill="#7f352c"/>'
    '<ellipse cx="37" cy="41" rx="4" ry="5" transform="rotate(14 37 41)" fill="#7f352c"/>'
    '</svg>'
)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    init_db(DEFAULT_DB_PATH)
    yield


app = FastAPI(title="Wiki World Reader Local Engine", version=__version__, lifespan=_lifespan)


@app.get("/")
def serve_index() -> FileResponse:
    return FileResponse(
        str(FRONTEND_HTML),
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"},
    )


@app.get("/favicon.ico")
def serve_favicon() -> Response:
    return Response(content=FAVICON_SVG, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/maps/{filename}")
def serve_map_art(filename: str) -> Response:
    safe_name = Path(filename).name
    target = (MAPS_DIR / safe_name).resolve()
    if not target.is_file() or target.parent != MAPS_DIR.resolve():
        return Response(status_code=404)
    media = "image/jpeg" if target.suffix.lower() in (".jpg", ".jpeg") else "image/png"
    return FileResponse(str(target), media_type=media, headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/status")
def api_status() -> JSONResponse:
    return JSONResponse({"ok": True, "version": __version__, **get_db_summary(DEFAULT_DB_PATH)})


@app.get("/api/state")
def api_get_state() -> JSONResponse:
    """Load player save state from local SQLite (replaces browser localStorage)."""
    return JSONResponse({"ok": True, "state": load_player_save("default", DEFAULT_DB_PATH)})


@app.post("/api/state")
async def api_save_state(request: Request) -> JSONResponse:
    """Persist player save state to local SQLite (supports fetch JSON and sendBeacon)."""
    try:
        raw = await request.body()
        if not raw:
            return JSONResponse({"ok": False, "error": "empty payload"}, status_code=400)
        state_obj = json.loads(raw.decode("utf-8"))
        if not isinstance(state_obj, dict):
            return JSONResponse({"ok": False, "error": "invalid state object"}, status_code=400)
        save_player_save(state_obj, "default", DEFAULT_DB_PATH)
        return JSONResponse({"ok": True})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@app.get("/api/img")
def api_img(url: str = "") -> Response:
    """Persistent local disk + hot memory proxy for Fandom Wiki thumbnails."""
    clean_url = url.strip()
    parsed = urlparse(clean_url)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_IMAGE_HOSTS:
        return Response(status_code=400)

    # 1. Hot memory LRU cache
    hot = _HOT_IMAGE_CACHE.get(clean_url)
    if hot is not None:
        _HOT_IMAGE_CACHE.move_to_end(clean_url)
        data, media_type = hot
        return Response(content=data, media_type=media_type, headers={"Cache-Control": "public, max-age=604800"})

    # 2. Persistent local disk cache (data/cache/images/)
    disk_hit = read_disk_cached_image(clean_url)
    if disk_hit is not None:
        data, media_type = disk_hit
        _HOT_IMAGE_CACHE[clean_url] = (data, media_type)
        if len(_HOT_IMAGE_CACHE) > MAX_HOT_IMAGE_CACHE:
            _HOT_IMAGE_CACHE.popitem(last=False)
        return Response(content=data, media_type=media_type, headers={"Cache-Control": "public, max-age=604800"})

    # 3. Network fetch fallback -> persist to local disk immediately
    try:
        resp = httpx.get(
            clean_url,
            headers={"User-Agent": f"WikiWorldReader/{__version__} (Personal Non-Commercial Reader)"},
            timeout=15.0,
            follow_redirects=True,
        )
        resp.raise_for_status()
        media_type = resp.headers.get("content-type", "image/jpeg").split(";")[0].strip()
        if not media_type.startswith("image/"):
            return Response(status_code=502)
        content = resp.content
        write_disk_cached_image(clean_url, content, media_type)
        _HOT_IMAGE_CACHE[clean_url] = (content, media_type)
        if len(_HOT_IMAGE_CACHE) > MAX_HOT_IMAGE_CACHE:
            _HOT_IMAGE_CACHE.popitem(last=False)
        return Response(content=content, media_type=media_type, headers={"Cache-Control": "public, max-age=604800"})
    except Exception:
        return Response(status_code=502)


@app.get("/api/thumbs")
def api_thumbs(titles: str = "") -> JSONResponse:
    """SQLite-first MediaWiki pageimages resolver (serves from local thumb_cache/wiki_pages before touching network)."""
    raw_list = [t.strip() for t in titles.split("|") if t.strip()]
    if not raw_list:
        return JSONResponse({"thumbs": {}})

    cached_map, missing_titles = lookup_cached_thumbs(raw_list, DEFAULT_DB_PATH)
    thumbs = {k: v for k, v in cached_map.items() if v}

    if not missing_titles:
        return JSONResponse({"thumbs": thumbs, "source": "local_sqlite"})

    try:
        resp = httpx.get(
            "https://harrypotter.fandom.com/api.php",
            params={
                "action": "query",
                "prop": "pageimages",
                "piprop": "thumbnail",
                "pilicense": "any",
                "pilimit": "50",
                "pithumbsize": "240",
                "redirects": "1",
                "format": "json",
                "formatversion": "2",
                "titles": "|".join(missing_titles[:50]),
            },
            headers={"User-Agent": f"WikiWorldReader/{__version__} (Personal Non-Commercial Reader)"},
            timeout=15.0,
            follow_redirects=True,
        )
        resp.raise_for_status()
        data = resp.json()
        query = data.get("query", {})
        norm_map = {n["to"]: n["from"] for n in query.get("normalized", [])}
        redir_map = {r["to"]: r["from"] for r in query.get("redirects", [])}
        new_mappings = {t: "" for t in missing_titles}
        for page in query.get("pages", []):
            src = page.get("thumbnail", {}).get("source", "")
            t = page.get("title", "")
            if t:
                new_mappings[t] = src
            if src:
                thumbs[t.lower()] = src
                if t in redir_map:
                    orig = redir_map[t]
                    thumbs[orig.lower()] = src
                    new_mappings[orig] = src
                    if orig in norm_map:
                        thumbs[norm_map[orig].lower()] = src
                        new_mappings[norm_map[orig]] = src
                if t in norm_map:
                    thumbs[norm_map[t].lower()] = src
                    new_mappings[norm_map[t]] = src
        upsert_thumb_mappings(new_mappings, DEFAULT_DB_PATH)
        return JSONResponse({"thumbs": thumbs, "source": "fandom_and_cached"})
    except Exception:
        return JSONResponse({"thumbs": thumbs, "source": "local_fallback"})


@app.get("/api/overlay")
def api_overlay() -> JSONResponse:
    if not DEFAULT_OVERLAY_JSON.exists():
        return JSONResponse({"synced_pages_count": 0, "dynamic_items": []})
    return JSONResponse(json.loads(DEFAULT_OVERLAY_JSON.read_text(encoding="utf-8")))


@app.post("/api/sync")
def api_sync(mode: str = "categories", limit: int = 500) -> JSONResponse:
    try:
        result = run_sync(mode=mode, pack_yaml=DEFAULT_PACK_YAML, limit_per_cat=limit, cache_images=True)
        return JSONResponse({"ok": True, **result})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
