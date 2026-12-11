from threading import Lock
import re
from urllib.parse import parse_qs, urlsplit

import requests
from flask import Blueprint, current_app, jsonify, request

from api import arr_download_api as clients
from api import animeworld_api, ddunlimited_api, ddunlimited_browser, extended_search_api, mircrew_api, mircrew_browser, remote_browser
from app.extensions import db

bp = Blueprint("arr_releases", __name__)
_download_lock = Lock()
_animeworld_lock = Lock()


def _search_params(kind):
    params = {key: request.args.get(key, "") for key in ("q", "year", "tvdbid", "tmdbid", "imdbid")}
    return {**params, "kind": kind, "cache_only": True}


@bp.get("/api/arr/releases/search/<kind>")
def search(kind):
    if kind not in ("tv", "movie"):
        return jsonify(error="Tipo di contenuto non valido."), 404
    params = _search_params(kind)
    context = extended_search_api._build_resolver_context(kind, params)
    resolved = extended_search_api._resolver_items(context)
    items = []
    errors = []
    searches = {
        "mircrew": lambda: extended_search_api._mircrew_candidates(params, context, resolved),
        "ddunlimited": lambda: extended_search_api._ddu_candidates(params, context, resolved, db),
    }
    for source, find in searches.items():
        try:
            items.extend({**item, "source": source} for item in find())
        except Exception:
            errors.append(f"{source}: ricerca nella cache non riuscita.")
    items.sort(key=lambda item: -item["match"]["score"])
    if not resolved:
        errors.append("Alias del resolver non disponibili. Ricerca eseguita con il titolo del catalogo.")
    return jsonify(items=items, errors=errors)


def _animeworld_candidates(terms, expected_year):
    aliases = [(term, extended_search_api._cache_title(term)) for term in terms]
    queries = {}
    for term, normalized in aliases:
        if normalized:
            queries.setdefault(normalized, term)
    items = {}
    for query in list(queries.values())[:2]:
        for raw in animeworld_api.find_releases(query):
            link = raw.get("link") or ""
            parsed = urlsplit(link)
            if parsed.scheme != "https" or not parsed.hostname or not parsed.path.startswith("/play/"):
                continue
            title = raw.get("name") or ""
            title_for_match = re.sub(r"\s*\(ITA\)\s*$", "", title, flags=re.I)
            item = {"title_hint": title_for_match, "clean_title": raw.get("jtitle")}
            extended_search_api._cache_match(item, None, None, None, aliases)
            year = extended_search_api._extract_year(raw.get("year"))
            match = item["match"]
            match["matched_year"] = year
            if expected_year and year and expected_year != year:
                match["score"] = max(0, match["score"] - 10)
                match["notes"].append("Anno diverso")
            if match["score"] < 35:
                continue
            items[link] = {
                "title": title, "url": link, "year": year,
                "episodes": raw.get("episodes"), "language": raw.get("language"),
                "match": match,
            }
        if any(item["match"]["score"] == 100 for item in items.values()):
            break
    return sorted(items.values(), key=lambda item: -item["match"]["score"])


@bp.get("/api/arr/releases/animeworld/<kind>")
def animeworld_search(kind):
    if kind not in ("tv", "movie"):
        return jsonify(error="Tipo di contenuto non valido."), 404
    if not _animeworld_lock.acquire(blocking=False):
        return jsonify(error="AnimeWorld sta già cercando un altro titolo. Riprova tra poco."), 429
    try:
        params = _search_params(kind)
        context = extended_search_api._build_resolver_context(kind, params)
        resolved = extended_search_api._resolver_items(context)
        terms = extended_search_api._search_terms(params, resolved)
        items = _animeworld_candidates(terms, extended_search_api._resolved_year(resolved, params))
    except Exception as exc:
        current_app.logger.warning("Ricerca AnimeWorld fallita (%s)", type(exc).__name__)
        return jsonify(error="AnimeWorld non ha risposto correttamente. Riprova tra poco."), 502
    finally:
        _animeworld_lock.release()
    return jsonify(items=items)


def _download(source, release_id, release_url, session):
    if source == "mircrew":
        if not mircrew_api.get_release_by_id(release_id):
            raise clients.ClientAttention("Release MIRCrew assente dalla cache. Ripeti la ricerca.")
        try:
            client = clients.QBittorrent(db.get_service_config(clients.QB_SERVICE), session)
            client.call("GET", "app/version")
        except (requests.RequestException, ValueError) as exc:
            raise clients.ClientAttention("Connessione a qBittorrent Docker non riuscita. Controlla i Settings.") from exc
        detail = mircrew_api.get_release_detail(release_id=release_id)
        files = [{
            "name": parse_qs(urlsplit(link).query).get("dn", ["Magnet"])[0],
            "link": link,
        } for link in detail.get("magnet_links") or []]
        hash_of = clients.magnet_hash
    else:
        candidate = ddunlimited_api.get_cached_release(release_url)
        if not candidate or str(candidate.topic_id or "") != release_id:
            raise clients.ClientAttention("Release DDUnlimited assente dalla cache. Ripeti la ricerca.")
        client = clients.AMule()
        detail = ddunlimited_api.get_release_ed2k(candidate.detail_url, db)
        files = detail.get("ed2k_items") or []
        hash_of = clients.ed2k_hash

    if not files:
        raise clients.ClientAttention("Nessun link compatibile trovato. Apri la release per controllare.")
    return [clients.add_verified(client, item["name"], item["link"], hash_of(item["link"])) for item in files]


@bp.post("/api/arr/releases/download")
def download():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or payload.get("source") not in ("mircrew", "ddunlimited"):
        return jsonify(error="Sorgente non valida."), 400
    source = payload["source"]
    release_id = payload.get("release_id", "")
    release_url = payload.get("release_url", "")
    if not isinstance(release_id, str) or not isinstance(release_url, str):
        return jsonify(error="Release non valida."), 400
    if not _download_lock.acquire(blocking=False):
        return jsonify(error="Un'altra release è in invio. Riprova dopo la verifica."), 409
    try:
        with requests.Session() as session:
            files = _download(source, release_id, release_url, session)
    except (ddunlimited_browser.DDUBrowserAuthRequired, mircrew_browser.MircrewBrowserAuthRequired):
        files = [{"status": "attention", "message": "Accedi al forum nel browser remoto e riprova."}]
    except clients.ClientAttention as exc:
        files = [{"status": "attention", "message": str(exc)}]
    except remote_browser.RemoteBrowserError as exc:
        files = [{"status": "attention", "message": str(exc)}]
    except Exception as exc:
        current_app.logger.error("Preparazione release %s fallita (%s)", source, type(exc).__name__)
        files = [{"status": "error", "message": f"Impossibile leggere o preparare i link da {source}."}]
    finally:
        _download_lock.release()
    return jsonify(files=files)
