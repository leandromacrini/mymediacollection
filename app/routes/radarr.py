import requests

from flask import Blueprint, jsonify, render_template, request

from api import radarr_api
from app.extensions import db
from core.db_core import Media

bp = Blueprint("radarr", __name__)


@bp.route("/radarr")
def radarr_view():
    radarr_url = radarr_api.radarr_get_client(db)["url"]
    return render_template("radarr.html", radarr_url=radarr_url)


@bp.route("/api/radarr/options")
def radarr_options():
    roots = radarr_api.radarr_get_root_folders(db)
    profiles = radarr_api.radarr_get_quality_profiles(db)
    return jsonify({"root_folders": roots, "profiles": profiles})


@bp.route("/api/radarr/list")
def radarr_list():
    movies = radarr_api.radarr_get_all_movies(db)
    items = []
    monitored = 0
    downloaded = 0
    for m in movies:
        if m.monitored:
            monitored += 1
        if m.has_file:
            downloaded += 1
        items.append({
            "title": m.title,
            "year": m.year,
            "tmdb_id": m.tmdb_id,
            "imdb_id": m.imdb_id,
            "path": m.path,
            "root_folder": m.root_folder,
            "monitored": m.monitored,
            "has_file": m.has_file
        })
    return jsonify({
        "ok": True,
        "items": items,
        "counts": {
            "total": len(items),
            "monitored": monitored,
            "downloaded": downloaded
        }
    })


@bp.route("/api/radarr/sync/preview")
def radarr_sync_preview():
    movies = radarr_api.radarr_get_all_movies(db)
    wanted_items = db.get_wanted_items(limit=1000000)
    wanted_by_tmdb = set()
    wanted_by_title_year = set()
    for item in wanted_items:
        tmdb_id = item.external_ids.get("tmdb") or item.external_ids.get("radarr")
        if tmdb_id:
            wanted_by_tmdb.add(str(tmdb_id))
        title_key = (item.title or "").strip().lower()
        wanted_by_title_year.add((title_key, item.year))

    missing = []
    present = []
    for movie in movies:
        tmdb_id = str(movie.tmdb_id) if movie.tmdb_id else None
        title_key = (movie.title or "").strip().lower()
        in_wanted = False
        match_type = None
        if tmdb_id and tmdb_id in wanted_by_tmdb:
            in_wanted = True
            match_type = "tmdb"
        elif (title_key, movie.year) in wanted_by_title_year:
            in_wanted = True
            match_type = "title_year"

        payload = {
            "title": movie.title,
            "year": movie.year,
            "tmdb_id": movie.tmdb_id,
            "imdb_id": movie.imdb_id,
            "match_type": match_type
        }
        if in_wanted:
            present.append(payload)
        else:
            missing.append(payload)

    return jsonify({
        "ok": True,
        "missing": missing,
        "present": present,
        "counts": {
            "missing": len(missing),
            "present": len(present),
            "total": len(movies)
        }
    })


@bp.route("/api/radarr/sync/import", methods=["POST"])
def radarr_sync_import():
    data = request.get_json(silent=True) or {}
    items = data.get("items") or []
    if not isinstance(items, list) or not items:
        return jsonify({"ok": False, "error": "missing_items"}), 400

    imported = 0
    skipped = 0
    errors = 0
    for item in items:
        title = (item.get("title") or "").strip()
        year = item.get("year")
        tmdb_id = item.get("tmdb_id")
        imdb_id = item.get("imdb_id")
        if not title:
            skipped += 1
            continue
        try:
            media = Media(
                id=None,
                title=title,
                year=year,
                media_type="movie",
                category=None,
                source="radarr",
                source_ref=str(tmdb_id) if tmdb_id else None
            )
            media_id, inserted = db.add_media(media)
            if inserted:
                if tmdb_id:
                    db.add_external_id(media_id, "tmdb", str(tmdb_id))
                    db.add_external_id(media_id, "radarr", str(tmdb_id))
                if imdb_id:
                    db.add_external_id(media_id, "imdb", str(imdb_id))
                imported += 1
            else:
                skipped += 1
        except Exception:
            errors += 1

    return jsonify({
        "ok": True,
        "imported": imported,
        "skipped": skipped,
        "errors": errors
    })


@bp.post("/api/radarr/movie/<int:tmdb_id>/monitor")
def radarr_monitor_json(tmdb_id):
    data = request.get_json(silent=True) or {}
    if type(data.get("monitored")) is not bool:
        return jsonify(error="invalid_monitored"), 400
    movie = radarr_api.radarr_get_by_tmdb_raw(tmdb_id, db)
    if not movie:
        return jsonify(error="movie_not_found"), 404
    movie["monitored"] = data["monitored"]
    if not radarr_api.radarr_update_movie(movie, db, move_files=False):
        return jsonify(error="radarr_update_failed"), 502
    return jsonify(ok=True, tmdb_id=tmdb_id, monitored=data["monitored"])


@bp.get("/api/radarr/queue")
def radarr_queue_json():
    page = request.args.get("page", 1, type=int)
    limit = request.args.get("limit", 50, type=int)
    if not 1 <= page or not 1 <= limit <= 200:
        return jsonify(error="invalid_pagination"), 400
    cfg = radarr_api.radarr_get_client(db)
    try:
        response = requests.get(cfg["url"].rstrip("/") + "/api/v3/queue",
                                headers=cfg["headers"],
                                params={"page": page, "pageSize": limit,
                                        "includeUnknownMovieItems": "true"},
                                timeout=(5, 30), allow_redirects=False)
        if response.status_code != 200:
            return jsonify(error="radarr queue unavailable"), 502
        data = response.json()
        fields = ("id", "title", "status", "trackedDownloadStatus",
                  "trackedDownloadState", "size", "sizeleft",
                  "timeleft", "estimatedCompletionTime", "protocol",
                  "movieId", "seriesId", "episodeId", "downloadId")
        items = [{k: row[k] for k in fields if k in row}
                 for row in data.get("records", [])]
        total = data.get("totalRecords", 0)
        return jsonify(items=items, total=total, page=page, limit=limit,
                       has_more=page * limit < total)
    except (requests.RequestException, ValueError, TypeError, AttributeError):
        return jsonify(error="radarr queue unavailable"), 502
