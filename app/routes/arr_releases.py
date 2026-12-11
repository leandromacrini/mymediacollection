from threading import Lock
from urllib.parse import parse_qs, urlsplit

import requests
from flask import Blueprint, current_app, jsonify, request

from api import arr_download_api as clients
from api import ddunlimited_api, ddunlimited_browser, extended_search_api, mircrew_api, mircrew_browser
from app.extensions import db

bp = Blueprint("arr_releases", __name__)
_download_lock = Lock()


@bp.get("/api/arr/releases/search/<kind>")
def search(kind):
    if kind not in ("tv", "movie"):
        return jsonify(error="Tipo di contenuto non valido."), 404
    params = {key: request.args.get(key, "") for key in ("q", "year", "tvdbid", "tmdbid", "imdbid")}
    params.update(kind=kind, cache_only=True)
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
    except Exception as exc:
        current_app.logger.error("Preparazione release %s fallita (%s)", source, type(exc).__name__)
        files = [{"status": "error", "message": f"Impossibile leggere o preparare i link da {source}."}]
    finally:
        _download_lock.release()
    return jsonify(files=files)
