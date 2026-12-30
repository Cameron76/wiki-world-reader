"""Price anchor extraction, Ministry classification routing (X-XXX vs XXXX-XXXXX Black Market), and shop overlay export (v0.11)."""
import hashlib
import json
import re
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Tuple

import yaml

from engine.db import DEFAULT_DB_PATH, get_conn, upsert_price_anchor

try:
    import mwparserfromhell
except ImportError:
    mwparserfromhell = None

KNUTS_PER_GALLEON = 493
KNUTS_PER_SICKLE = 29

_WORD_NUMS = {
    "a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
    "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30,
    "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80,
    "ninety": 90, "hundred": 100, "thousand": 1000,
}

_NUM_TOKEN = (
    r"(?:\d+|(?:a\s+hundred|one\s+hundred|two\s+hundred|five\s+hundred|"
    r"(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:[-\s](?:one|two|three|four|five|six|seven|eight|nine))?|"
    r"ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|"
    r"one|two|three|four|five|six|seven|eight|nine|a|an))"
)

PRICE_PATTERN = re.compile(
    rf"\b(?:(?P<g>{_NUM_TOKEN})\s*Galleons?)?"
    rf"(?:[\s,]*(?:and\s+)?(?P<s>{_NUM_TOKEN})\s*Sickles?)?"
    rf"(?:[\s,]*(?:and\s+)?(?P<k>{_NUM_TOKEN})\s*Knuts?)?\b",
    re.IGNORECASE,
)

MINISTRY_RANK_PATTERN = re.compile(r"\b(XXXXX|XXXX|XXX|XX)\b")
_TRAILING_SECTIONS_RE = re.compile(
    r"==+\s*(?:Appearances|Behind the scenes|Notes and references|See also|External links|Translations)\s*==+.*",
    re.IGNORECASE | re.DOTALL,
)


def _parse_num_token(tok: str) -> int:
    if not tok:
        return 0
    t = tok.strip().lower()
    if t.isdigit():
        return int(t)
    parts = re.split(r"[-\s]+", t)
    if parts == ["a", "hundred"] or parts == ["one", "hundred"]:
        return 100
    if len(parts) == 2 and parts[1] == "hundred" and parts[0] in _WORD_NUMS:
        return _WORD_NUMS[parts[0]] * 100
    total = 0
    for p in parts:
        if p in _WORD_NUMS:
            total += _WORD_NUMS[p]
    return total


def _clean_excerpt(text: str, max_len: int = 215) -> str:
    t = (text or "").strip()
    if len(t) <= max_len:
        return t
    cut = t[:max_len].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return f"{cut}…"


def _unwrap_wikitext_for_prices(raw: str) -> str:
    if not raw:
        return ""
    pre = re.sub(r"<!--.*?-->", " ", raw, flags=re.DOTALL)
    pre = re.sub(r"<ref\b[^>/]*/>", " ", pre, flags=re.IGNORECASE)
    pre = re.sub(r"<ref\b[^>]*>.*?</ref>", " ", pre, flags=re.IGNORECASE | re.DOTALL)
    pre = re.sub(r"\[\[(?:[^|\]]*\|)?([^\]]+)\]\]", r"\1", pre)
    pre = re.sub(r"'{2,5}", "", pre)
    return re.sub(r"\s+", " ", pre).strip()


def strip_wikitext(raw: str) -> str:
    if not raw:
        return ""
    # Trim trailing boilerplate sections and strip comments, <ref>, galleries, File/Category/interwiki links
    pre = _TRAILING_SECTIONS_RE.sub(" ", raw)
    pre = re.sub(r"<!--.*?-->", " ", pre, flags=re.DOTALL)
    pre = re.sub(r"<ref\b[^>/]*/>", " ", pre, flags=re.IGNORECASE)
    pre = re.sub(r"<ref\b[^>]*>.*?</ref>", " ", pre, flags=re.IGNORECASE | re.DOTALL)
    pre = re.sub(r"<(gallery|aside|infobox)\b[^>]*>.*?</\1>", " ", pre, flags=re.IGNORECASE | re.DOTALL)
    for _ in range(2):
        pre = re.sub(r"\[\[\s*(?:File|Image)\s*:[^\[\]]*(?:\[\[[^\[\]]*\]\][^\[\]]*)*\]\]", " ", pre, flags=re.IGNORECASE)
    pre = re.sub(r"\[\[\s*Category\s*:[^\]]+\]\]", " ", pre, flags=re.IGNORECASE)
    pre = re.sub(r"\[\[\s*[a-z]{2,3}(?:-[a-z]+)*\s*:[^\]]+\]\]", " ", pre)

    if mwparserfromhell is not None:
        try:
            code = mwparserfromhell.parse(pre)
            for tpl in list(code.filter_templates(recursive=True)):
                try:
                    code.remove(tpl)
                except ValueError:
                    pass
            text = code.strip_code()
            text = re.sub(r"<[^>]+>", " ", text)
            return re.sub(r"\s+", " ", text).strip()
        except Exception:
            pass
    cleaned = re.sub(r"\{\{.*?\}\}", " ", pre, flags=re.DOTALL)
    cleaned = re.sub(r"\[\[(?:[^|\]]*\|)?([^\]]+)\]\]", r"\1", cleaned)
    cleaned = re.sub(r"'{2,5}", "", cleaned)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def extract_prices_from_text(text: str) -> List[Tuple[str, int, str]]:
    results: List[Tuple[str, int, str]] = []
    seen = set()
    for match in PRICE_PATTERN.finditer(text):
        if not (match.group("g") or match.group("s") or match.group("k")):
            continue
        g = _parse_num_token(match.group("g") or "")
        s = _parse_num_token(match.group("s") or "")
        k = _parse_num_token(match.group("k") or "")
        total = g * KNUTS_PER_GALLEON + s * KNUTS_PER_SICKLE + k
        if total <= 0 or total > 500 * KNUTS_PER_GALLEON:
            continue
        raw_str = match.group(0).strip(" ,")
        if not raw_str or raw_str.lower() in seen:
            continue
        seen.add(raw_str.lower())
        start = max(0, match.start() - 40)
        end = min(len(text), match.end() + 50)
        results.append((raw_str, total, text[start:end].strip()))
    return results


def detect_ministry_rank(wikitext: str, plain: str) -> str:
    m = MINISTRY_RANK_PATTERN.search(wikitext[:1600]) or MINISTRY_RANK_PATTERN.search(plain[:600])
    if m:
        return m.group(1)
    if re.search(r"dragon|basilisk|acromantula|lethifold|manticore|nundu|chimaera", plain[:500], re.I):
        return "XXXXX"
    if re.search(r"thestral|phoenix|unicorn|centaur|werewolf|occamy|demiguise|erumpent", plain[:500], re.I):
        return "XXXX"
    if re.search(r"hippogriff|niffler|kneazle|billywig|doxy|pixie|salamander|fwooper", plain[:500], re.I):
        return "XXX"
    return "XX"


def rebuild_price_anchors(db_path: Path = DEFAULT_DB_PATH) -> int:
    count = 0
    with get_conn(db_path) as conn:
        rows = conn.execute("SELECT title, wikitext, plain_excerpt FROM wiki_pages").fetchall()
    for row in rows:
        search_blob = _unwrap_wikitext_for_prices(row["wikitext"]) or row["plain_excerpt"] or ""
        for raw_str, knuts_val, snippet in extract_prices_from_text(search_blob):
            upsert_price_anchor(
                page_title=row["title"],
                item_label=row["title"],
                raw_price_text=raw_str,
                knuts_value=knuts_val,
                context_snippet=snippet,
                source_type="canon",
                db_path=db_path,
            )
            count += 1
    return count


def _stable_estimate(title: str, min_sickles: int, max_sickles: int) -> int:
    h = int(hashlib.md5(title.encode("utf-8")).hexdigest()[:6], 16)
    span = max(1, max_sickles - min_sickles + 1)
    return (min_sickles + (h % span)) * KNUTS_PER_SICKLE


def _load_builtin_frontend_catalog(frontend_html: Path) -> Tuple[Dict[str, Tuple[str, str, int]], set]:
    """Read built-in ing_* ingredients (keyed by lowercase wikiSlug & name) and built-in recipe names from frontend/index.html."""
    ing_lookup: Dict[str, Tuple[str, str, int]] = {}
    builtin_recipes: set = set()
    if not frontend_html.exists():
        return ing_lookup, builtin_recipes
    raw = frontend_html.read_text(encoding="utf-8", errors="ignore")
    import urllib.parse

    for m in re.finditer(
        r'\{\s*id:\s*"(ing_[^"]+)",\s*name:\s*"([^"]+)",\s*type:\s*"ingredient"[^}]*?wikiSlug:\s*"([^"]+)"',
        raw,
    ):
        iid, name, slug = m.group(1), m.group(2), m.group(3)
        decoded_slug = urllib.parse.unquote(slug).replace("_", " ").strip().lower()
        clean_name = re.sub(r"\s*\([^)]*\)", "", name).strip().lower()
        entry = (iid, name, 4 * KNUTS_PER_SICKLE)
        ing_lookup[decoded_slug] = entry
        ing_lookup[name.lower()] = entry
        if clean_name:
            ing_lookup[clean_name] = entry

    for m in re.finditer(r'id:\s*"rec_[^"]+",\s*name:\s*"([^"]+)"', raw):
        builtin_recipes.add(m.group(1).strip().lower())
    return ing_lookup, builtin_recipes


def _build_dynamic_potion_steps(title: str, ing_names: List[str]) -> List[Dict[str, Any]]:
    if len(ing_names) == 1:
        a = ing_names[0]
        return [
            {"title": f"Prepare {a}", "mins": 20, "instruction": f"Measure and prepare {a} carefully over a low simmering cauldron."},
            {"title": f"Infuse & Reduce {title}", "mins": 30, "instruction": f"Stir clockwise until the essence of {a} binds cleanly into the draught."},
            {"title": f"Bottle {title}", "mins": 20, "instruction": f"Allow the finished {title} to settle off the flame, then decant into stoppered phials."},
        ]
    first_half = ", ".join(ing_names[: max(1, len(ing_names) // 2)])
    second_half = ", ".join(ing_names[max(1, len(ing_names) // 2) :])
    return [
        {"title": f"Prepare {ing_names[0]}", "mins": 20, "instruction": f"Prepare {first_half} on your brass scales and dissolve gently into warm cauldron water."},
        {"title": f"Infuse {ing_names[-1]}", "mins": 35, "instruction": f"Fold in {second_half} while maintaining a steady simmer until a luminous vapour rises."},
        {"title": f"Settle & Bottle {title}", "mins": 25, "instruction": f"Remove from the fire, let {title} clear to its proper hue, and seal tightly into phials."},
    ]


def export_synced_overlay(pack_yaml_path: Path, output_json_path: Path, db_path: Path = DEFAULT_DB_PATH) -> Dict[str, Any]:
    """Export SQLite wiki_pages into structured English storefront items, brewable Wiki recipes, and Wiki thumbnails."""
    pack_cfg = yaml.safe_load(pack_yaml_path.read_text(encoding="utf-8"))
    project_root = pack_yaml_path.resolve().parent.parent.parent
    builtin_ing_lookup, builtin_recipe_names = _load_builtin_frontend_catalog(project_root / "frontend" / "index.html")

    with get_conn(db_path) as conn:
        pages = conn.execute(
            "SELECT page_id, title, revid, bucket, wikitext, plain_excerpt, categories_json, wiki_url, image_url, updated_at FROM wiki_pages ORDER BY title"
        ).fetchall()
        anchors = conn.execute(
            "SELECT page_title, raw_price_text, knuts_value, source_type FROM price_anchors"
        ).fetchall()

    price_by_title: Dict[str, int] = {}
    for a in anchors:
        if a["page_title"] not in price_by_title:
            price_by_title[a["page_title"]] = int(a["knuts_value"])

    dynamic_items: List[Dict[str, Any]] = []
    item_by_id: Dict[str, Dict[str, Any]] = {}
    synced_herb_lookup: Dict[str, Tuple[str, str, int]] = {}
    potion_candidates: List[Any] = []

    for p in pages:
        title = p["title"]
        bucket = p["bucket"] or "books"
        if bucket == "reference" or title.lower().startswith(("list of ", "category:")):
            continue
        cleaned_plain = strip_wikitext(p["wikitext"]) if p["wikitext"] else (p["plain_excerpt"] or "")
        excerpt = _clean_excerpt(cleaned_plain, 215)
        if not excerpt:
            excerpt = f"Synced Harry Potter Wiki entry for {title}."
        slug = urllib.parse.quote(title.replace(" ", "_"), safe=":/'(),&!")
        item_id = f"sync_{p['page_id']}"
        has_canon_price = title in price_by_title
        img_url = p["image_url"] or ""

        if bucket == "creatures":
            rank = detect_ministry_rank(p["wikitext"], excerpt)
            banned = rank in ("XXXX", "XXXXX")
            if banned:
                price_k = price_by_title[title] if has_canon_price else _stable_estimate(title, 300, 900)
                obj = {
                    "id": item_id,
                    "bucket": "blackmarket",
                    "name": f"{title} ({rank})",
                    "en": title,
                    "type": "dark",
                    "ministryRank": rank,
                    "priceKnuts": price_k,
                    "wikiSlug": slug,
                    "wikiUrl": p["wiki_url"],
                    "imageUrl": img_url,
                    "excerpt": excerpt,
                }
            else:
                req_skill = "creatures" if rank == "XXX" else None
                price_k = price_by_title[title] if has_canon_price else _stable_estimate(title, 40, 160)
                obj = {
                    "id": item_id,
                    "bucket": "creatures",
                    "name": f"{title} ({rank})",
                    "en": title,
                    "type": "pet",
                    "ministryRank": rank,
                    "requiresSkill": req_skill,
                    "priceKnuts": price_k,
                    "dailyIncomeKnuts": 29 * (4 if rank == "XXX" else 2),
                    "wikiSlug": slug,
                    "wikiUrl": p["wiki_url"],
                    "imageUrl": img_url,
                    "excerpt": excerpt,
                }
            dynamic_items.append(obj)
            item_by_id[item_id] = obj
        elif bucket == "blackmarket":
            price_k = price_by_title[title] if has_canon_price else _stable_estimate(title, 180, 680)
            obj = {
                "id": item_id,
                "bucket": "blackmarket",
                "name": title,
                "en": title,
                "type": "dark",
                "priceKnuts": price_k,
                "wikiSlug": slug,
                "wikiUrl": p["wiki_url"],
                "imageUrl": img_url,
                "excerpt": excerpt,
            }
            dynamic_items.append(obj)
            item_by_id[item_id] = obj
        elif bucket == "herbs":
            price_k = price_by_title[title] if has_canon_price else _stable_estimate(title, 2, 14)
            obj = {
                "id": item_id,
                "bucket": "herbs",
                "name": title,
                "en": title,
                "type": "ingredient",
                "priceKnuts": price_k,
                "wikiSlug": slug,
                "wikiUrl": p["wiki_url"],
                "imageUrl": img_url,
                "excerpt": excerpt,
            }
            dynamic_items.append(obj)
            item_by_id[item_id] = obj
            synced_herb_lookup[title.lower()] = (item_id, title, price_k)
        else:
            price_k = price_by_title[title] if has_canon_price else _stable_estimate(title, 6, 26)
            obj = {
                "id": item_id,
                "bucket": "books",
                "name": title,
                "en": title,
                "type": "book",
                "priceKnuts": price_k,
                "wikiSlug": slug,
                "wikiUrl": p["wiki_url"],
                "imageUrl": img_url,
                "excerpt": excerpt,
                "pages": [
                    {"heading": title, "body": _clean_excerpt(cleaned_plain or excerpt, 650)},
                    {"heading": "Wiki Source", "body": f"Synced from Harry Potter Wiki (revision {p['revid']}). Open the Wiki link below for full text and references."},
                ],
            }
            dynamic_items.append(obj)
            item_by_id[item_id] = obj
            cats = json.loads(p["categories_json"] or "[]")
            if any("Category:Potions" in c for c in cats) or "{{Potion infobox" in (p["wikitext"] or ""):
                potion_candidates.append(p)

    # Pass 2: Extract brewable Wiki potion recipes whose ingredients are 100% stocked in shops
    dynamic_recipes: List[Dict[str, Any]] = []
    skip_titles = {"potion", "potions", "antidote", "poison", "elixir"} | builtin_recipe_names

    for p in potion_candidates:
        title = p["title"]
        if title.lower() in skip_titles:
            continue
        wt = p["wikitext"] or ""
        m = re.search(r"\|\s*ingredients?\s*=\s*(.+?)(?:\n\s*\||\n\s*\}\})", wt, re.I | re.S)
        if not m:
            continue
        links = [
            l.strip()
            for l in re.findall(r"\[\[([^|\]]+)(?:\|[^\]]+)?\]\]", m.group(1))
            if l.strip() and not l.strip().lower().startswith(("file:", "image:", "category:"))
        ]
        if not links or len(links) > 6:
            continue

        matched_ings: List[Tuple[str, str, int]] = []
        seen_ing_ids = set()
        all_matched = True
        for l in links:
            ll = l.lower()
            hit = builtin_ing_lookup.get(ll) or synced_herb_lookup.get(ll)
            if not hit and ll.endswith("s"):
                hit = builtin_ing_lookup.get(ll[:-1]) or synced_herb_lookup.get(ll[:-1])
            if not hit:
                all_matched = False
                break
            if hit[0] not in seen_ing_ids:
                seen_ing_ids.add(hit[0])
                matched_ings.append(hit)

        if not all_matched or not matched_ings:
            continue

        rec_id = f"rec_sync_{p['page_id']}"
        ing_cost = sum(x[2] for x in matched_ings)
        base_sell = max(
            price_by_title.get(title, 0),
            int(round(ing_cost * 1.45)),
            18 * KNUTS_PER_SICKLE,
        )
        low_blob = f"{title} {wt[:800]}".lower()
        is_unregulated = bool(re.search(r"poison|dark|amortentia|veritaserum|love potion|curse|deadly|banned|unregulated|bane", low_blob))
        is_healing = bool(re.search(r"heal|cure|antidote|blood|restor|burn|pain|calm|sleep", low_blob))
        cleaned_plain = strip_wikitext(wt)
        rec_desc = _clean_excerpt(cleaned_plain, 150) or f"Canonical Wiki potion brewed from {', '.join(x[1] for x in matched_ings)}."

        dynamic_recipes.append(
            {
                "id": rec_id,
                "name": title,
                "wikiSlug": urllib.parse.quote(title.replace(" ", "_"), safe=":/'(),&!"),
                "baseSellKnuts": base_sell,
                "legalApothecaryBuy": not is_unregulated,
                "healthRestore": 4 if is_healing else 2,
                "desc": rec_desc,
                "ingredients": [{"id": x[0], "qty": 1} for x in matched_ings],
                "steps": _build_dynamic_potion_steps(title, [x[1] for x in matched_ings]),
            }
        )

        # Link the matching Second-Hand Bookshop Wiki entry so buying it unlocks this recipe!
        book_item = item_by_id.get(f"sync_{p['page_id']}")
        if book_item:
            book_item["unlocksRecipes"] = [rec_id]
            book_item["excerpt"] = f"✦ Unlocks {title} recipe! {book_item['excerpt']}"

    payload = {
        "pack_id": pack_cfg["pack_id"],
        "wiki_base_url": pack_cfg["wiki_base_url"],
        "synced_pages_count": len(pages),
        "price_anchors_count": len(anchors),
        "dynamic_recipes_count": len(dynamic_recipes),
        "dynamic_items": dynamic_items,
        "dynamic_recipes": dynamic_recipes,
    }
    output_json_path.parent.mkdir(parents=True, exist_ok=True)
    output_json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload
