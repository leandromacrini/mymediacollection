import html as html_lib
import json
import logging
import os
import re
import unicodedata
from urllib.parse import unquote, urlencode
from dataclasses import asdict, replace
from datetime import datetime, timezone
from threading import Event, RLock, Thread
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse, parse_qs, urlunparse

import requests
from bs4 import BeautifulSoup
from rapidfuzz import fuzz, process

from api import ddunlimited_browser
from core import db_core

logger = logging.getLogger(__name__)

# ===== CONFIG =====
DDU_BASE_URL = "https://ddunlimited.net"
REQUEST_TIMEOUT = 10
# ==================

_CACHE_FILE = os.path.join(os.path.abspath((os.environ.get("MMC_CACHE_DIR") or "/data/cache").strip()), "ddunlimited_cache.json")
_CACHE_LOCK = RLock()
_CACHE = {
    "items": {},
    "updated_at": None,
    "sources": 0
}

_REFRESH_LOCK = RLock()
_REFRESH_STATE = {
    "running": False,
    "total_sources": 0,
    "processed_sources": 0,
    "current_source": None,
    "items_count": 0,
    "started_at": None,
    "updated_at": None,
    "cancelled": False,
    "error": None
}
_CANCEL_EVENT = Event()
_REFRESH_THREAD: Thread | None = None


@dataclass
class DDUListSource:
    name: str
    url: str
    media_type: str
    category: str | None = None
    quality: str | None = None
    language: str | None = None


@dataclass
class DDUItem:
    title: str
    detail_url: str
    topic_id: str | None
    info: str | None = None
    quality: str | None = None
    language: str | None = None
    media_type: str | None = None
    category: str | None = None
    year: int | None = None
    created_at: str | None = None
    source_name: str | None = None
    status: str | None = None


class DDUInvalidSourcePage(RuntimeError):
    pass


def normalize_detail_url(url: str) -> str:
    if not url:
        return ""
    parsed = urlparse(url.strip())
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, parsed.query, ""))


def _get_config(db: db_core.MediaDB | None = None) -> dict:
    cfg = db.get_service_config("DDUnlimited") if db else {}
    base_url = (cfg.get("ddunlimited_url") or DDU_BASE_URL).rstrip("/")
    username = cfg.get("ddunlimited_username") or ""
    password = cfg.get("ddunlimited_password") or ""
    return {
        "base_url": base_url,
        "username": username,
        "password": password
    }


def ddu_get_sources(db: db_core.MediaDB | None = None) -> list[DDUListSource]:
    if db is None:
        return []
    rows = db.get_ddunlimited_sources(include_disabled=False)
    sources = []
    for row in rows:
        sources.append(DDUListSource(
            name=row.get("name"),
            url=row.get("url"),
            media_type=row.get("media_type"),
            category=row.get("category"),
            quality=row.get("quality"),
            language=row.get("language")
        ))
    return sources


def _build_session(db: db_core.MediaDB | None = None) -> tuple[requests.Session, dict]:
    cfg = _get_config(db)
    session = requests.Session()
    session.headers.update({"User-Agent": "MyMediaCollection/1.0"})
    username = cfg["username"]
    password = cfg["password"]
    if username and password:
        login_url = f"{cfg['base_url']}/ucp.php?mode=login"
        payload = {
            "username": username,
            "password": password,
            "login": "Login"
        }
        try:
            session.post(login_url, data=payload, timeout=REQUEST_TIMEOUT)
        except Exception:
            pass
    return session, cfg


def ddu_test_connection(
    db: db_core.MediaDB | None = None,
    url: str | None = None,
    username: str | None = None,
    password: str | None = None
) -> tuple[bool, str]:
    if db is not None:
        status = ddunlimited_browser.get_browser_status(db)
        if status.get("state") == "authenticated":
            return True, "DDUnlimited browser session attiva."
        if status.get("state") == "auth_required":
            return False, "DDUnlimited richiede login nel browser remoto."
        error = status.get("error") or status.get("label") or "Browser DDU non disponibile."
        return False, str(error)
    if url is None:
        cfg = _get_config(db)
        url = cfg["base_url"]
        username = cfg["username"]
        password = cfg["password"]
    if not url:
        return False, "DDUnlimited URL mancante."
    session = requests.Session()
    session.headers.update({"User-Agent": "MyMediaCollection/1.0"})
    if username and password:
        login_url = f"{url.rstrip('/')}/ucp.php?mode=login"
        payload = {
            "username": username,
            "password": password,
            "login": "Login"
        }
        try:
            session.post(login_url, data=payload, timeout=REQUEST_TIMEOUT)
        except Exception:
            pass
    try:
        r = session.get(url, timeout=REQUEST_TIMEOUT)
        if r.status_code in (401, 403):
            return False, "DDUnlimited: credenziali non valide."
        return (r.status_code < 400, f"DDUnlimited status: {r.status_code}")
    except Exception as exc:
        return False, f"DDUnlimited error: {exc}"


def _fetch_html(url: str, session: requests.Session | None = None, db: db_core.MediaDB | None = None) -> str:
    if db is not None:
        page = ddunlimited_browser.fetch_page(url, db=db)
        expected, actual = urlparse(url), urlparse(str(page["url"]))
        if (actual.netloc != expected.netloc or actual.path != expected.path or
                (expected.path.endswith("/viewforum.php") and
                 parse_qs(actual.query) != parse_qs(expected.query))):
            raise DDUInvalidSourcePage("Redirect inatteso o filtri modificati dal server")
        return str(page["html"])
    if session is None:
        raise RuntimeError("Missing HTTP session for DDU fetch.")
    r = session.get(url, timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    return r.text


def _validate_list_page_html(html: str, source_name: str | None = None) -> None:
    soup = BeautifulSoup(html, "html.parser")
    title = (soup.title.get_text(" ", strip=True) if soup.title else "").strip()
    title_lower = title.lower()
    body_text = soup.get_text(" ", strip=True).lower()
    label = source_name or "DDUnlimited source"
    if title.lower().startswith("informazione"):
        raise DDUInvalidSourcePage(f"{label}: pagina non valida o obsoleta (DDU 'Informazione').")
    challenge_markers = (
        "just a moment",
        "enable javascript and cookies to continue",
        "challenge-platform",
        "cf-browser-verification",
        "attention required",
        "checking if the site connection is secure",
        "cloudflare",
    )
    if any(marker in title_lower or marker in body_text for marker in challenge_markers):
        raise DDUInvalidSourcePage(f"{label}: accesso bloccato da Cloudflare o challenge page.")


def _extract_topic_id(url: str) -> str | None:
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    topic_vals = qs.get("t")
    if topic_vals:
        return str(topic_vals[0])
    return None


def _parse_year(title: str) -> int | None:
    if not title:
        return None
    match = re.search(r"\b(19\d{2}|20\d{2})\b", title)
    if match:
        try:
            return int(match.group(1))
        except ValueError:
            return None
    return None


def _parse_language(text: str | None) -> str | None:
    if not text:
        return None
    upper = text.upper()
    if "ITA" in upper and "ENG" in upper and "JPN" in upper:
        return "ITA-ENG-JPN"
    if "ITA" in upper and "JPN" in upper:
        return "ITA-JPN"
    if "ITA" in upper and "ENG" in upper:
        return "ITA-ENG"
    if "ITALIANO" in upper or "ITA" in upper:
        return "ITA"
    if "INGLESE" in upper or "ENG" in upper:
        return "ENG"
    if "JPN" in upper or "JAP" in upper:
        return "JPN"
    return None


def _parse_quality(text: str | None) -> str | None:
    if not text:
        return None
    patterns = [
        r"\b2160p\b",
        r"\b1080p\b",
        r"\b720p\b",
        r"\b480p\b",
        r"\bBDRIP\b",
        r"\bBLU[-\s]?RAY\b",
        r"\bWEBRIP\b",
        r"\bWEB\b",
        r"\bHD\b",
        r"\bSD\b",
        r"\bMUX\b",
        r"\bRIP\b",
        r"\bFOUND\b",
        r"\bDVD\b",
        r"\bHDTV\b",
        r"\bDVB\b"
    ]
    upper = text.upper()
    for pat in patterns:
        match = re.search(pat, upper)
        if match:
            return match.group(0).replace(" ", "")
    return None


def _extract_created_at(html: str) -> str | None:
    soup = BeautifulSoup(html, "html.parser")
    author = soup.select_one(".postbody .author, .post .author, .author")
    if author is None:
        return None
    text = author.get_text(" ", strip=True)
    match = re.search(
        r"\b(\d{1,2})(?:/(\d{1,2})/|\s+([a-z]{3})\.?\s+)(\d{4}),?\s+(\d{1,2}):(\d{2})(?:\s*([ap]m)\b)?",
        text, re.I,
    )
    if not match:
        return None
    day, numeric_month, month_name, year, hour, minute, meridiem = match.groups()
    italian_months = ("gen", "feb", "mar", "apr", "mag", "giu", "lug", "ago", "set", "ott", "nov", "dic")
    try:
        month = int(numeric_month) if numeric_month else italian_months.index(month_name.lower()) + 1
        hour = int(hour)
        if meridiem:
            hour = hour % 12 + (12 if meridiem.lower() == "pm" else 0)
        return datetime(int(year), month, int(day), hour, int(minute), tzinfo=timezone.utc).isoformat()
    except ValueError:
        return None


def parse_list_page(html: str, source: DDUListSource, base_url: str) -> list[DDUItem]:
    soup = BeautifulSoup(html, "html.parser")
    items: list[DDUItem] = []
    seen_topics = set()

    def _extract_info_text(anchor_tag) -> str | None:
        parts = []
        for sibling in anchor_tag.next_siblings:
            if getattr(sibling, "name", None) == "br":
                break
            if isinstance(sibling, str):
                parts.append(sibling)
                continue
            text = sibling.get_text(" ", strip=True)
            if text:
                parts.append(text)
        info = " ".join(" ".join(parts).split()).strip()
        return info or None

    for anchor in soup.find_all("a", href=True, class_="postlink-local"):
        href = anchor.get("href") or ""
        if href.startswith("#"):
            continue
        if "viewtopic.php" not in href or "t=" not in href:
            continue
        title = (anchor.get_text() or "").strip()
        if not title or len(title) < 3:
            continue
        if title.lower().startswith("lista"):
            continue

        detail_url = normalize_detail_url(urljoin(base_url + "/", href))
        topic_id = _extract_topic_id(detail_url)
        if topic_id and topic_id in seen_topics:
            continue
        if topic_id:
            seen_topics.add(topic_id)

        info_text = _extract_info_text(anchor)
        quality = source.quality or _parse_quality(info_text)
        language = source.language or _parse_language(info_text)
        year = _parse_year(title)

        items.append(DDUItem(
            title=title,
            detail_url=detail_url,
            topic_id=topic_id,
            info=info_text,
            quality=quality,
            language=language,
            media_type=source.media_type,
            category=source.category,
            year=year,
            source_name=source.name
        ))

    return items


def search_lists(query: str, db: db_core.MediaDB | None = None, max_results: int = 200) -> list[DDUItem]:
    return search_cache(query, max_results=max_results)


def _merge_item(existing: DDUItem, incoming: DDUItem) -> DDUItem:
    for field in ("category", "media_type"):
        old, new = getattr(existing, field), getattr(incoming, field)
        if old and new and old != new:
            logger.warning("DDU topic %s conflict %s: %s (%s) / %s (%s); keeping first",
                           existing.topic_id, field, old, existing.source_name, new, incoming.source_name)
    if incoming.info and incoming.info not in (existing.info or ""):
        if existing.info:
            existing.info = f"{existing.info} | {incoming.info}"
        else:
            existing.info = incoming.info
    if not existing.quality and incoming.quality:
        existing.quality = incoming.quality
    if not existing.language and incoming.language:
        existing.language = incoming.language
    if not existing.year and incoming.year:
        existing.year = incoming.year
    if incoming.source_name and incoming.source_name not in (existing.source_name or ""):
        if existing.source_name:
            existing.source_name = f"{existing.source_name}, {incoming.source_name}"
        else:
            existing.source_name = incoming.source_name
    return existing


class DDURefreshCancelled(RuntimeError):
    pass


def parse_forum_page(html: str, source: DDUListSource, base_url: str) -> list[DDUItem]:
    soup = BeautifulSoup(html, "html.parser")
    if _is_empty_forum_page(soup, source):
        return []
    if not soup.select("ul.topiclist") or not soup.select("div.pagination"):
        raise DDUInvalidSourcePage(f"{source.name}: struttura forum non riconosciuta")
    items = {}
    forum = parse_qs(urlparse(source.url).query).get("f")
    for row in soup.select("li.row"):
        if set(row.get("class", [])) & {"announce", "global-announce", "sticky"}:
            continue
        anchor = row.select_one("a.topictitle[href]")
        if anchor is None:
            continue
        url = urljoin(source.url, anchor["href"])
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        topic = _extract_topic_id(url)
        if (parsed.netloc != urlparse(source.url).netloc or
                not parsed.path.endswith("/viewtopic.php") or query.get("f") != forum or
                not topic or not topic.isdigit()):
            continue
        title = anchor.get_text(" ", strip=True)
        info_node = row.select_one("td[colspan='2']")
        info = info_node.get_text(" ", strip=True) if info_node else None
        items[topic] = DDUItem(
            title=title, detail_url=urljoin(base_url + "/", "viewtopic.php") + "?" + urlencode({"f": forum[0], "t": topic}),
            topic_id=topic, info=info, quality=source.quality or _parse_quality(info),
            language=source.language or _parse_language(info), media_type=source.media_type,
            category=source.category, year=_parse_year(title), source_name=source.name)
    return list(items.values())


def _is_empty_forum_page(soup, source: DDUListSource) -> bool:
    """Require phpBB forum identity and its explicit no-topics notice.

    Missing/unparseable topic rows alone are never evidence of an empty forum.
    phpBB may omit the topic list entirely when S_NO_TOPICS is set.
    """
    forum = parse_qs(urlparse(source.url).query).get("f")
    identity = any(
        urlparse(urljoin(source.url, anchor["href"])).path.endswith("/viewforum.php")
        and urlparse(urljoin(source.url, anchor["href"])).netloc == urlparse(source.url).netloc
        and parse_qs(urlparse(anchor["href"]).query).get("f") == forum
        for anchor in soup.select("h2.forum-title a[href]")
    )
    notices = {"non ci sono argomenti in questo forum.", "non ci sono argomenti in questo forum",
               "non ci sono argomenti o messaggi in questo forum.", "non ci sono argomenti o messaggi in questo forum",
               "there are no topics or posts in this forum.", "there are no topics or posts in this forum"}
    notice = any(node.get_text(" ", strip=True).lower() in notices
                 for node in soup.select(".panel .inner strong, ul.topiclist li.row dt"))
    # Reject contradictory topic markup, even when the parser cannot read it.
    topics = soup.select("a.topictitle, li.row dl.topic_read, li.row dl.topic_unread")
    unexpected_rows = any(row.get_text(" ", strip=True).lower() not in notices
                          for row in soup.select("li.row"))
    pagination = soup.select_one("div.pagination")
    return bool(identity and notice and pagination and not topics and not unexpected_rows)


def read_source(source, base_url, db=None, session=None, cancel=None, progress=None):
    """Read a complete source before allowing callers to publish it."""
    original = urlparse(source.url)
    forum = original.path.endswith("/viewforum.php")
    original_query = parse_qs(original.query, keep_blank_values=True)
    if forum and (len(original_query.get("f", [])) != 1 or not original_query["f"][0].isdigit()):
        raise DDUInvalidSourcePage("Forum ID mancante o non valido")
    pending, visited, fingerprints, items = [0] if forum else [None], set(), set(), {}
    expected_pages = None
    while pending:
        if cancel and cancel.is_set():
            raise DDURefreshCancelled("Refresh interrotto; cache precedente conservata")
        offset = min(pending) if forum else pending[0]
        pending.remove(offset)
        if offset in visited:
            continue
        query = {**original_query, "start": [str(offset)]}
        url = urlunparse(original._replace(query=urlencode(query, doseq=True), fragment="")) if forum else source.url
        html = _fetch_html(url, session=session, db=db)
        _validate_list_page_html(html, source.name)
        soup = BeautifulSoup(html, "html.parser")
        if soup.select_one('form[action*="mode=login"], input[type="password"]'):
            raise ddunlimited_browser.DDUBrowserAuthRequired("DDUnlimited richiede login")
        if forum:
            counters = soup.select("div.pagination a[onclick*='jumpto'] strong")
            if len(counters) >= 2 and counters[1].get_text(strip=True).isdigit():
                declared = int(counters[1].get_text(strip=True))
                if expected_pages is not None and declared != expected_pages:
                    raise DDUInvalidSourcePage("Numero pagine cambiato durante il refresh; riprovare")
                expected_pages = declared
        parsed_items = parse_forum_page(html, source, base_url) if forum else parse_list_page(html, source, base_url)
        if not parsed_items and not (forum and offset == 0 and _is_empty_forum_page(soup, source)):
            raise DDUInvalidSourcePage(f"{source.name}: nessuna release; cache precedente conservata")
        fingerprint = tuple(sorted(item.topic_id for item in parsed_items))
        if fingerprint in fingerprints:
            raise DDUInvalidSourcePage(f"{source.name}: pagina ripetuta a start={offset}")
        fingerprints.add(fingerprint)
        visited.add(offset)
        for item in parsed_items:
            items.setdefault(item.topic_id or item.detail_url, item)
        if forum:
            for anchor in soup.select("div.pagination a[href]"):
                target = urlparse(urljoin(url, anchor["href"]))
                values = parse_qs(target.query, keep_blank_values=True)
                if (target.netloc != original.netloc or target.path != original.path or
                        values.get("f") != original_query.get("f") or "start" not in values or
                        set(values) - set(original_query) - {"start", "sid"}):
                    continue
                if any(key in values and values[key] != value for key, value in original_query.items() if key not in {"start", "sid"}):
                    continue
                starts = values["start"]
                if len(starts) != 1 or not starts[0].isdigit():
                    continue
                next_offset = int(starts[0])
                if next_offset not in visited and next_offset not in pending:
                    pending.append(next_offset)
            if len(visited) + len(pending) > 10000:
                raise DDUInvalidSourcePage("Limite pagine superato")
            if not parsed_items and pending:
                raise DDUInvalidSourcePage("Forum vuoto con paginazione incoerente; cache precedente conservata")
        if progress:
            progress(len(visited), len(items))
        if cancel and cancel.is_set():
            raise DDURefreshCancelled("Refresh interrotto; cache precedente conservata")
    if expected_pages is not None and len(visited) != expected_pages:
        raise DDUInvalidSourcePage(f"Paginazione incompleta: {len(visited)}/{expected_pages}")
    return list(items.values()), len(visited)


def _copy_cache_items() -> dict[str, DDUItem]:
    _load_cache_from_disk()
    with _CACHE_LOCK:
        return dict(_CACHE["items"])


def _save_cache_snapshot(items: dict[str, DDUItem], sources_count: int | None = None) -> None:
    with _CACHE_LOCK:
        previous = dict(_CACHE)
        _CACHE["items"] = dict(items)
        if sources_count is not None:
            _CACHE["sources"] = int(sources_count)
        _CACHE["updated_at"] = datetime.now(timezone.utc)
        try:
            _save_cache_to_disk()
        except Exception:
            _CACHE.update(previous)
            raise
    logger.info("ddu refresh checkpoint sources=%s items=%s", sources_count, len(items))


def _source_names_set(value: str | None) -> set[str]:
    if not value:
        return set()
    return {part.strip() for part in str(value).split(",") if part.strip()}


def enrich_sources_with_cache_counts(sources: list[dict]) -> list[dict]:
    if not sources:
        return []
    _load_cache_from_disk()
    with _CACHE_LOCK:
        cached_items = list(_CACHE["items"].values())
    counts_by_source: dict[str, int] = {}
    for item in cached_items:
        for source_name in _source_names_set(item.source_name):
            counts_by_source[source_name] = counts_by_source.get(source_name, 0) + 1
    enriched = []
    for source in sources:
        row = dict(source)
        row["last_count"] = counts_by_source.get(str(row.get("name") or "").strip(), 0)
        enriched.append(row)
    return enriched


def refresh_source_cache(source_row: dict, db: db_core.MediaDB | None = None) -> dict:
    if db is None:
        return {"ok": False, "error": "missing_db"}
    logger.info("ddu source refresh start id=%s name=%s url=%s", source_row.get("id"), source_row.get("name"), source_row.get("url"))
    cfg = _get_config(db)
    source_obj = DDUListSource(
        name=source_row["name"],
        url=source_row["url"],
        media_type=source_row["media_type"],
        category=source_row.get("category"),
        quality=source_row.get("quality"),
        language=source_row.get("language"),
    )
    items, pages = read_source(source_obj, cfg["base_url"], db=db)
    cached = _copy_cache_items()
    source_name = source_obj.name
    filtered_cache = {}
    for key, item in cached.items():
        names = _source_names_set(item.source_name)
        if source_name in names:
            names.remove(source_name)
            if not names:
                continue
            item = replace(item, source_name=", ".join(sorted(names)))
        filtered_cache[key] = item
    source_count = 0
    topic_keys = {item.topic_id: key for key, item in filtered_cache.items() if item.topic_id}
    for item in items:
        key = normalize_detail_url(item.detail_url) or (item.topic_id or "")
        if not key:
            continue
        key = topic_keys.setdefault(item.topic_id, key) if item.topic_id else key
        existing = filtered_cache.get(key)
        if existing:
            filtered_cache[key] = _merge_item(existing, item)
        else:
            filtered_cache[key] = item
        source_count += 1
    sources = ddu_get_sources(db)
    _save_cache_snapshot(filtered_cache, len(sources))
    db.set_ddunlimited_source_stats(int(source_row["id"]), source_count)
    logger.info(
        "ddu source refresh done id=%s name=%s source_count=%s cache_items=%s",
        source_row.get("id"),
        source_row.get("name"),
        source_count,
        len(filtered_cache),
    )
    return {"ok": True, "count": source_count, "items_count": len(filtered_cache), "pages_read": pages}

def start_refresh(db: db_core.MediaDB | None = None) -> dict:
    if db is None:
        return {"ok": False, "error": "missing_db"}
    global _REFRESH_THREAD
    with _REFRESH_LOCK:
        if _REFRESH_STATE["running"]:
            return {"ok": True, **get_refresh_status()}
        _CANCEL_EVENT.clear()
        _REFRESH_STATE.update({
            "running": True,
            "total_sources": 0,
            "processed_sources": 0,
            "current_source": None,
            "items_count": 0,
            "started_at": datetime.now(timezone.utc),
            "updated_at": None,
            "cancelled": False,
            "error": None,
            "pages_read": 0, "source_pages": 0, "source_items": 0
        })

    def _run():
        merged = {}
        topic_keys = {}
        try:
            sources = ddu_get_sources(db)
            cfg = _get_config(db)
            with _REFRESH_LOCK:
                _REFRESH_STATE.update(total_sources=len(sources), pages_read=0, source_pages=0, source_items=0)
            for source in sources:
                with _REFRESH_LOCK:
                    _REFRESH_STATE.update(current_source=source.name, source_pages=0, source_items=0)
                def progress(pages, count):
                    with _REFRESH_LOCK:
                        _REFRESH_STATE["pages_read"] += pages - _REFRESH_STATE["source_pages"]
                        _REFRESH_STATE.update(source_pages=pages, source_items=count)
                    logger.info("DDU %s: pages=%s unique releases=%s", source.name, pages, count)
                items, pages = read_source(source, cfg["base_url"], db=db, cancel=_CANCEL_EVENT, progress=progress)
                for item in items:
                    key = normalize_detail_url(item.detail_url) or item.topic_id
                    key = topic_keys.setdefault(item.topic_id, key) if item.topic_id else key
                    merged[key] = _merge_item(merged[key], item) if key in merged else item
                with _REFRESH_LOCK:
                    _REFRESH_STATE["processed_sources"] += 1
                    _REFRESH_STATE["items_count"] = len(merged)
            if _CANCEL_EVENT.is_set():
                raise DDURefreshCancelled("Refresh interrotto; cache precedente conservata")
            _save_cache_snapshot(merged, len(sources))
            with _REFRESH_LOCK:
                _REFRESH_STATE["updated_at"] = _CACHE["updated_at"]
        except DDURefreshCancelled:
            with _REFRESH_LOCK:
                _REFRESH_STATE["cancelled"] = True
        except Exception as exc:
            logger.exception("DDU refresh failed; previous cache retained")
            with _REFRESH_LOCK:
                _REFRESH_STATE["error"] = str(exc)
        finally:
            with _REFRESH_LOCK:
                _REFRESH_STATE["running"] = False
            logger.info("DDU refresh summary: %s", get_refresh_status())

    _REFRESH_THREAD = Thread(target=_run, daemon=True)
    _REFRESH_THREAD.start()
    return {"ok": True, **get_refresh_status()}


def cancel_refresh() -> dict:
    _CANCEL_EVENT.set()
    logger.warning("ddu refresh cancel requested")
    with _REFRESH_LOCK:
        if _REFRESH_STATE["running"]:
            _REFRESH_STATE["cancelled"] = True
        return get_refresh_status()


def get_refresh_status() -> dict:
    with _REFRESH_LOCK:
        started = _REFRESH_STATE["started_at"]
        updated = _REFRESH_STATE["updated_at"]
        return {
            "running": _REFRESH_STATE["running"],
            "total_sources": _REFRESH_STATE["total_sources"],
            "processed_sources": _REFRESH_STATE["processed_sources"],
            "current_source": _REFRESH_STATE["current_source"],
            "items_count": _REFRESH_STATE["items_count"],
            "started_at": started.isoformat() if started else None,
            "updated_at": updated.isoformat() if updated else None,
            "cancelled": _REFRESH_STATE["cancelled"],
            "pages_read": _REFRESH_STATE.get("pages_read", 0),
            "source_pages": _REFRESH_STATE.get("source_pages", 0),
            "source_items": _REFRESH_STATE.get("source_items", 0),
            "error": _REFRESH_STATE["error"]
        }


def get_cache_status() -> dict:
    _load_cache_from_disk()
    with _CACHE_LOCK:
        updated = _CACHE["updated_at"]
        return {
            "count": len(_CACHE["items"]),
            "sources": _CACHE["sources"],
            "updated_at": updated.isoformat() if updated else None
        }


def get_cached_releases() -> dict[str, DDUItem]:
    """Return the cache snapshot for read-only indexing."""
    _load_cache_from_disk()
    with _CACHE_LOCK:
        return _CACHE["items"]


def get_cached_release(detail_url: str) -> DDUItem | None:
    return get_cached_releases().get(normalize_detail_url(detail_url))


def search_cache(query: str, max_results: int = 200) -> list[DDUItem]:
    if not query:
        return []
    _load_cache_from_disk()
    def _normalize(value: str) -> str:
        if not value:
            return ""
        value = unicodedata.normalize("NFKD", value)
        value = "".join(ch for ch in value.lower() if ch.isalnum() or ch.isspace())
        return " ".join(value.split())

    normalized_query = _normalize(query)
    stopwords = {
        "il", "lo", "la", "i", "gli", "le", "un", "una", "uno",
        "di", "da", "del", "della", "dello", "dei", "degli", "delle",
        "the", "a", "an", "and", "of"
    }
    query_tokens = [t for t in normalized_query.split() if t and t not in stopwords]
    with _CACHE_LOCK:
        items = list(_CACHE["items"].values())
    candidates = []
    filtered_items = []
    for item in items:
        base = _normalize(item.title or "")
        if item.info:
            base = f"{base} {_normalize(item.info[:200])}"
        if query_tokens and not all(token in base for token in query_tokens):
            continue
        candidates.append(base)
        filtered_items.append(item)

    if not candidates:
        return []

    matches = process.extract(
        normalized_query,
        candidates,
        scorer=fuzz.token_set_ratio,
        limit=max_results
    )
    results = []
    for _, score, idx in matches:
        if score < 78:
            continue
        results.append(filtered_items[idx])
    return results


def extract_ed2k_links(html: str) -> list[str]:
    links = []
    raw_html = html_lib.unescape(html)
    soup = BeautifulSoup(raw_html, "html.parser")
    content_nodes = soup.select(".postbody .content")
    content = None
    for node in content_nodes:
        node_html = str(node)
        if "ed2k://|file|" in node_html or "filearray" in node_html:
            content = node_html
            break
    if content is None and content_nodes:
        content = str(content_nodes[0])
    if content is None:
        content = raw_html
    html = html_lib.unescape(content).replace("\r", "").replace("\n", "")

    href_pattern = r"""href=(['"])(ed2k://\|file\|.*?\|/)\1"""
    href_matches = re.findall(href_pattern, html, flags=re.IGNORECASE)

    filearray_pattern = r"""filearray\d+\[\d+\]\s*=\s*(['"])(ed2k://\|file\|.*?\|/)\1"""
    filearray_matches = re.findall(filearray_pattern, html, flags=re.IGNORECASE)

    loose_pattern = r"""ed2k://\|file\|[^|<>"]+\|\d+\|[0-9A-Fa-f]+\|[^"<>]*?\|/"""
    loose_matches = re.findall(loose_pattern, html, flags=re.IGNORECASE)

    if raw_html and "filearray" in raw_html and len(filearray_matches) < 5:
        fallback_html = raw_html.replace("\r", "").replace("\n", "")
        filearray_matches = re.findall(filearray_pattern, fallback_html, flags=re.IGNORECASE)

    ordered_links = []
    if filearray_matches:
        ordered_links.extend(filearray_matches)
        ordered_links.extend(href_matches)
        ordered_links.extend(loose_matches)
    else:
        ordered_links.extend(href_matches)
        ordered_links.extend(loose_matches)
        if raw_html and "ed2k://|file|" in raw_html and not ordered_links:
            fallback_html = raw_html.replace("\r", "").replace("\n", "")
            ordered_links.extend(re.findall(href_pattern, fallback_html, flags=re.IGNORECASE))
            ordered_links.extend(re.findall(loose_pattern, fallback_html, flags=re.IGNORECASE))
    links.extend(ordered_links)

    cleaned = []
    seen = set()
    for link in links:
        if isinstance(link, tuple):
            link = link[1]
        link = link.replace("\n", "").replace("\r", "")
        link = re.sub(r"\\s+", "", link)
        if not link.startswith("ed2k://|file|"):
            continue
        if "|/" not in link:
            continue
        if "<" in link or ">" in link:
            continue
        dedupe_key = link
        parts = link.split("|")
        if len(parts) >= 5 and parts[1] == "file" and parts[4]:
            dedupe_key = parts[4].lower()
        if link and dedupe_key not in seen:
            seen.add(dedupe_key)
            cleaned.append(link)
    return cleaned


def _parse_ed2k_link(link: str) -> dict:
    # ed2k://|file|NAME|SIZE|HASH|/
    name = link
    size = None
    ed2k_hash = None
    parts = link.split("|")
    if len(parts) >= 5 and parts[1] == "file":
        name = unquote(parts[2]) if parts[2] else name
        size = parts[3] or None
        ed2k_hash = parts[4] or None
    else:
        match = re.search(r"ed2k://\\|file\\|(.*?)\\|(\\d+)\\|([0-9A-Fa-f]+)\\|", link, flags=re.IGNORECASE)
        if match:
            name = unquote(match.group(1)) if match.group(1) else name
            size = match.group(2) or None
            ed2k_hash = match.group(3) or None
    return {
        "link": link,
        "name": name,
        "size": size,
        "hash": ed2k_hash
    }


def _get_ed2k_stats(items: list[dict]) -> dict:
    total_bytes = 0
    for item in items:
        try:
            total_bytes += int(item.get("size") or 0)
        except (TypeError, ValueError):
            continue
    return {
        "count": len(items),
        "total_bytes": total_bytes
    }


def _extract_detail_lines(info_text: str | None, max_lines: int = 6) -> list[str]:
    if not info_text:
        return []
    keywords = [
        "2160p", "1080p", "720p", "480p", "x264", "x265", "hevc", "avc",
        "ac3", "e-ac3", "dts", "aac", "flac", "mp3", "opus",
        "web", "webrip", "bluray", "blu-ray", "bdrip", "dvd", "hdtv", "mux",
        "ita", "eng", "jpn", "sub"
    ]
    lines = [line.strip() for line in info_text.splitlines() if line.strip()]
    matches = []
    for line in lines:
        lower = line.lower()
        if any(key in lower for key in keywords) and len(line) <= 160:
            matches.append(line)
        if len(matches) >= max_lines:
            break
    if matches:
        return matches
    short_lines = [line for line in lines if len(line) <= 140]
    return short_lines[:max_lines]


def _save_cache_to_disk() -> None:
    with _CACHE_LOCK:
        items = [asdict(item) for item in _CACHE["items"].values()]
        payload = {
            "updated_at": _CACHE["updated_at"].isoformat() if _CACHE["updated_at"] else None,
            "sources": _CACHE["sources"],
            "items": items
        }
    os.makedirs(os.path.dirname(_CACHE_FILE), exist_ok=True)
    try:
        with open(_CACHE_FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=True)
        os.replace(_CACHE_FILE + ".tmp", _CACHE_FILE)
    except OSError:
        raise


def _load_cache_from_disk() -> None:
    with _CACHE_LOCK:
        if _CACHE["items"] or _CACHE["updated_at"]:
            return
    if not os.path.exists(_CACHE_FILE):
        return
    logger.info("ddu cache load start path=%s", _CACHE_FILE)
    try:
        with open(_CACHE_FILE, "r", encoding="utf-8") as f:
            payload = json.load(f)
    except (OSError, json.JSONDecodeError):
        logger.exception("ddu cache load failed path=%s", _CACHE_FILE)
        return
    items = {}
    for raw in payload.get("items", []):
        try:
            item = DDUItem(**raw)
        except TypeError:
            continue
        key = normalize_detail_url(item.detail_url) or (item.topic_id or "")
        if key:
            items[key] = item
    updated_at = payload.get("updated_at")
    try:
        updated_dt = datetime.fromisoformat(updated_at) if updated_at else None
    except ValueError:
        updated_dt = None
    with _CACHE_LOCK:
        if not _CACHE["items"] and not _CACHE["updated_at"]:
            _CACHE["items"] = items
            _CACHE["sources"] = payload.get("sources", 0)
            _CACHE["updated_at"] = updated_dt
    logger.info("ddu cache load done path=%s items=%s", _CACHE_FILE, len(items))


def get_release_ed2k(detail_url: str, db: db_core.MediaDB | None = None) -> dict:
    cfg = _get_config(db)
    detail_url = normalize_detail_url(detail_url)
    html = _fetch_html(detail_url, db=db)
    _validate_list_page_html(html, "DDUnlimited release")
    created_at = _extract_created_at(html)
    ed2k_links = extract_ed2k_links(html)
    parsed_links = [_parse_ed2k_link(link) for link in ed2k_links]
    stats = _get_ed2k_stats(parsed_links)
    return {
        "ed2k_links": ed2k_links,
        "ed2k_items": parsed_links,
        "ed2k_stats": stats,
        "created_at": created_at,
        "base_url": cfg["base_url"]
    }
