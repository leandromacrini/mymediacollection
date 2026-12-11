from threading import Lock
import re
from secrets import token_bytes
from urllib.parse import parse_qs, urlsplit

import requests
from flask import Blueprint, current_app, jsonify, request
from itsdangerous import BadData, URLSafeTimedSerializer

from api import arr_download_api as clients
from api import animeworld_api, animeworld_download_api, ddunlimited_api, ddunlimited_browser, extended_search_api, mircrew_api, mircrew_browser, remote_browser, sonarr_api
from app.extensions import db

bp = Blueprint("arr_releases", __name__)
_download_lock = Lock()
_animeworld_lock = Lock()
_animeworld_signer = URLSafeTimedSerializer(token_bytes(32), salt="arr-animeworld-release")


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
            if not animeworld_download_api.is_release_url(link):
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
                "source": "animeworld", "title_hint": title, "release_url": link, "year": year,
                "episodes": raw.get("episodes"), "language": raw.get("language"),
                "catalog_added_at": raw.get("createdAt"),
                "first_aired": raw.get("release"),
                "original_title": raw.get("jtitle"),
                "dubbed": raw.get("dub"),
                "duration_minutes": raw.get("durationEpisodes"),
                "studio": raw.get("studio"),
                "match": match,
            }
        if any(item["match"]["score"] == 100 for item in items.values()):
            break
    return sorted(items.values(), key=lambda item: -item["match"]["score"])


def _animeworld_season(title, aliases, seasons):
    title = re.sub(r"\s*\(ITA\)\s*$", "", title, flags=re.I)
    marker = re.search(
        r"\b(?:season|stagione|s)\s*(\d{1,2})\b|\b(\d{1,2})(?:st|nd|rd|th) season\b",
        title, re.I,
    )
    if marker:
        return int(marker[1] or marker[2])
    normalized = extended_search_api._cache_title(title)
    base, _, suffix = normalized.rpartition(" ")
    if suffix.isascii() and suffix.isdigit() and int(suffix) in seasons:
        known_titles = {extended_search_api._cache_title(alias) for alias in aliases}
        if normalized not in known_titles and base in known_titles:
            return int(suffix)
    return 1


def _animeworld_release_items(items, kind, aliases=(), seasons=()):
    for item in items:
        downloadable = kind == "tv" or item["episodes"] == 1
        item["release_id"] = _animeworld_signer.dumps([item["release_url"], kind, downloadable])
        item["downloadable"] = downloadable
        if kind == "tv":
            item["season"] = _animeworld_season(item["title_hint"], aliases, seasons)
    return items


def _download_animeworld(payload, session):
    try:
        url, kind, downloadable = _animeworld_signer.loads(payload["release_id"], max_age=86400)
    except (BadData, ValueError, KeyError, TypeError) as exc:
        raise clients.ClientAttention("La release AnimeWorld è scaduta. Ripeti la ricerca.") from exc
    if not downloadable or kind not in ("tv", "movie") or not animeworld_download_api.is_release_url(url):
        raise clients.ClientAttention("Release AnimeWorld incompatibile con questa pagina.")
    season = payload.get("season") if kind == "tv" else None
    if kind == "tv" and (type(season) is not int or not 0 <= season <= 99):
        raise clients.ClientAttention("Indica una stagione Sonarr tra 0 e 99.")
    client = animeworld_download_api.AnimeWorldClient(session, kind)
    try:
        return [client.download(url, season)]
    except requests.RequestException as exc:
        raise clients.ClientAttention("AnimeWorld Client non ha risposto durante la preparazione.") from exc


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
        seasons = set()
        if kind == "tv" and params["tvdbid"] and items:
            try:
                series = next((row for row in sonarr_api.sonarr_get_series_stats(db)
                               if str(row.get("tvdbId")) == params["tvdbid"]), {})
                seasons = {season.get("seasonNumber") for season in series.get("seasons") or []}
            except requests.RequestException:
                pass
    except Exception as exc:
        current_app.logger.warning("Ricerca AnimeWorld fallita (%s)", type(exc).__name__)
        return jsonify(error="AnimeWorld non ha risposto correttamente. Riprova tra poco."), 502
    finally:
        _animeworld_lock.release()
    return jsonify(items=_animeworld_release_items(items, kind, terms, seasons))


@bp.get("/api/arr/releases/animeworld-metadata")
def animeworld_metadata():
    try:
        url, kind, downloadable = _animeworld_signer.loads(request.args.get("release_id", ""), max_age=86400)
    except (BadData, ValueError, TypeError):
        return jsonify(error="La release AnimeWorld è scaduta. Ripeti la ricerca."), 400
    if not downloadable or kind not in ("tv", "movie") or not animeworld_download_api.is_release_url(url):
        return jsonify(error="Nessun file compatibile disponibile per questa release."), 400
    try:
        with requests.Session() as session:
            client = animeworld_download_api.AnimeWorldClient(session, kind)
            return jsonify(client.sample(url, kind))
    except clients.ClientAttention as exc:
        return jsonify(error=str(exc)), 502
    except requests.RequestException:
        return jsonify(error="AnimeWorld Client non ha risposto durante la lettura del file."), 502


@bp.route("/api/arr/releases/mircrew-metadata", methods=["GET", "POST"])
def mircrew_metadata():
    # Keep older tabs working. A GET reads visible details only.
    unlock = request.method == "POST"
    payload = request.get_json(silent=True) if unlock else request.args.to_dict()
    if not isinstance(payload, dict) or not isinstance(payload.get("release_id"), str):
        return jsonify(error="Release non valida."), 400
    candidate = mircrew_api.get_release_by_id(payload["release_id"])
    if not candidate or not candidate.get("release_url"):
        return jsonify(error="Release MIRCrew assente dalla cache. Ripeti la ricerca."), 404
    if unlock and not _download_lock.acquire(blocking=False):
        return jsonify(error="Un'altra release è in preparazione. Riprova tra poco."), 409
    try:
        return jsonify(mircrew_api.get_release_metadata(candidate, allow_thanks=unlock))
    except mircrew_browser.MircrewBrowserAuthRequired:
        return jsonify(error="Accedi a MIRCrew nel browser remoto per leggere il post."), 403
    except mircrew_browser.remote_browser.RemoteBrowserError as exc:
        current_app.logger.warning("Lettura metadati MIRCrew fallita (%s)", type(exc).__name__)
        return jsonify(error="Browser MIRCrew: richiesta remota fallita. Verifica sessione e disponibilità del sito."), 502
    except Exception as exc:
        current_app.logger.warning("Lettura metadati MIRCrew fallita (%s)", type(exc).__name__)
        return jsonify(error="Impossibile leggere i dettagli del post MIRCrew."), 502
    finally:
        if unlock:
            _download_lock.release()


@bp.get("/api/arr/releases/ddu-metadata")
def ddu_metadata():
    release_url = request.args.get("release_url", "")
    release_id = request.args.get("release_id", "")
    candidate = ddunlimited_api.get_cached_release(release_url)
    if not candidate or str(candidate.topic_id or "") != release_id:
        return jsonify(error="Release DDUnlimited assente dalla cache. Ripeti la ricerca."), 404
    try:
        detail = ddunlimited_api.get_release_ed2k(candidate.detail_url, db)
    except ddunlimited_browser.DDUBrowserAuthRequired:
        return jsonify(error="Accedi a DDUnlimited nel browser remoto per leggere il post."), 403
    except Exception as exc:
        current_app.logger.warning("Lettura metadati DDUnlimited fallita (%s)", type(exc).__name__)
        return jsonify(error="Impossibile leggere i dettagli del post DDUnlimited."), 502
    stats = detail["ed2k_stats"]
    return jsonify(
        created_at=detail.get("created_at") or candidate.created_at,
        size_bytes=stats.get("total_bytes"),
        file_count=len(detail["ed2k_items"]),
    )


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
    if not isinstance(payload, dict) or payload.get("source") not in ("mircrew", "ddunlimited", "animeworld"):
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
            files = (_download_animeworld(payload, session) if source == "animeworld"
                     else _download(source, release_id, release_url, session))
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


@bp.get("/api/arr/clients/qbittorrent/queue")
def qbittorrent_queue_json():
    try:
        with requests.Session() as session:
            client = clients.QBittorrent(db.get_service_config(clients.QB_SERVICE), session)
            records = client.call("GET", "torrents/info").json()
        fields = ("hash", "name", "state", "progress", "size", "total_size",
                  "downloaded", "dlspeed", "upspeed", "eta", "category")
        return jsonify(items=[{k: row[k] for k in fields if k in row} for row in records])
    except Exception:
        return jsonify(error="qBittorrent queue unavailable"), 502


@bp.get("/api/arr/clients/amule/status")
def amule_status_json():
    try:
        client = clients.AMule()
        client.command("show dl")
        return jsonify(ok=True, connected=True)
    except Exception:
        return jsonify(error="aMule unavailable"), 502


@bp.post("/api/arr/clients/authorized-transfer")
def authorized_transfer_json():
    """Submit one explicitly supplied, authorized magnet or ED2K file link."""
    payload = request.get_json(silent=True) or {}
    link = payload.get("link")
    if payload.get("authorized") is not True or not isinstance(link, str):
        return jsonify(error="authorization and link required"), 400
    if len(link) > 8192 or any(ord(c) < 32 for c in link):
        return jsonify(error="invalid link"), 400
    try:
        magnet = clients.magnet_hash(link)
        ed2k = clients.ed2k_hash(link)
    except ValueError:
        return jsonify(error="invalid link"), 400
    if not magnet and not ed2k:
        return jsonify(error="unsupported transfer link"), 400
    if not _download_lock.acquire(blocking=False):
        return jsonify(error="transfer already in progress"), 409
    try:
        with requests.Session() as session:
            client = (clients.QBittorrent(db.get_service_config(clients.QB_SERVICE), session)
                      if magnet else clients.AMule())
            result = clients.add_verified(client, "Authorized transfer", link, magnet or ed2k)
        return jsonify(result)
    except Exception:
        return jsonify(error="transfer failed; inspect client before retrying"), 502
    finally:
        _download_lock.release()
