import requests

from flask import Blueprint, jsonify, render_template, request

from api import sonarr_api
from app.extensions import db
from core.db_core import Media

bp = Blueprint("sonarr", __name__)


@bp.route("/sonarr")
def sonarr_view():
    sonarr_url = sonarr_api.sonarr_get_client(db)["url"]
    return render_template(
        "sonarr.html",
        sonarr_url=sonarr_url
    )


def _missing_episodes(seasons):
    counts = {"missing_episodes": 0, "missing_specials": 0}
    for season in seasons:
        stats = season.get("statistics") or {}
        total = stats.get("totalEpisodeCount")
        present = stats.get("episodeFileCount")
        key = "missing_specials" if season.get("seasonNumber") == 0 else "missing_episodes"
        if total is None or present is None:
            counts[key] = None
        elif counts[key] is not None:
            # Sonarr counts episode rows with EpisodeFileId, including shared files.
            counts[key] += max(0, total - present)
    return counts


@bp.route("/api/sonarr/list")
def sonarr_list():
    items = [{
        "id": series.get("id"),
        "title": sonarr_api._sonarr_pick_display_title(series),
        "year": series.get("year"),
        "tvdb_id": series.get("tvdbId"),
        "imdb_id": series.get("imdbId"),
        "monitored": series.get("monitored", True),
        "slug": series.get("titleSlug"),
        "path": series.get("path"),
        "root_folder": series.get("rootFolderPath"),
        **_missing_episodes(series.get("seasons") or []),
    } for series in sonarr_api.sonarr_get_series_stats(db)]
    monitored = sum(item["monitored"] for item in items)
    return jsonify({
        "ok": True,
        "items": items,
        "counts": {"total": len(items), "monitored": monitored, "unmonitored": len(items) - monitored},
    })


@bp.route("/api/sonarr/options")
def sonarr_options():
    roots = sonarr_api.sonarr_get_root_folders(db)
    profiles = sonarr_api.sonarr_get_quality_profiles(db)
    return jsonify({"root_folders": roots, "profiles": profiles})


@bp.route("/api/sonarr/sync/preview")
def sonarr_sync_preview():
    series = sonarr_api.sonarr_get_all_series(db)
    wanted_items = db.get_wanted_items(limit=1000000)
    wanted_by_tvdb = set()
    for item in wanted_items:
        tvdb_id = item.external_ids.get("tvdb") or item.external_ids.get("sonarr")
        if tvdb_id:
            wanted_by_tvdb.add(str(tvdb_id))

    missing = []
    present = []
    for s in series:
        tvdb_id = str(s.tvdb_id) if s.tvdb_id else None
        in_wanted = False
        match_type = None
        if tvdb_id and tvdb_id in wanted_by_tvdb:
            in_wanted = True
            match_type = "tvdb"

        payload = {
            "title": s.title,
            "year": s.year,
            "tvdb_id": s.tvdb_id,
            "imdb_id": s.imdb_id,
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
            "total": len(series)
        }
    })


@bp.route("/api/sonarr/sync/import", methods=["POST"])
def sonarr_sync_import():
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
        tvdb_id = item.get("tvdb_id")
        imdb_id = item.get("imdb_id")
        if not title:
            skipped += 1
            continue
        try:
            media = Media(
                id=None,
                title=title,
                year=year,
                media_type="series",
                category=None,
                source="sonarr",
                source_ref=str(tvdb_id) if tvdb_id else None
            )
            media_id, inserted = db.add_media(media)
            if inserted:
                if tvdb_id:
                    db.add_external_id(media_id, "tvdb", str(tvdb_id))
                    db.add_external_id(media_id, "sonarr", str(tvdb_id))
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


@bp.get("/api/sonarr/series/<int:series_id>/episodes")
def sonarr_series_episodes(series_id):
    """Return episode inventory without exposing Sonarr credentials."""
    try:
        series = sonarr_api.sonarr_get_by_id(series_id, db)
        if series is None:
            return jsonify(error="Series unavailable in Sonarr"), 404
        episodes = sonarr_api.sonarr_get_episodes(series_id, db, strict=True)
    except Exception:
        return jsonify(error="Unable to read Sonarr episode inventory"), 502
    items = [{
        "id": e.get("id"),
        "season": e.get("seasonNumber"),
        "episode": e.get("episodeNumber"),
        "title": e.get("title"),
        "air_date_utc": e.get("airDateUtc"),
        "monitored": e.get("monitored"),
        "has_file": e.get("hasFile"),
    } for e in episodes]
    items.sort(key=lambda e: (e["season"] or 0, e["episode"] or 0, e["id"] or 0))
    return jsonify(items=items, series_id=series_id,
                   title=sonarr_api._sonarr_pick_display_title(series))


@bp.post("/api/sonarr/series/<int:series_id>/monitor")
def sonarr_monitor_json(series_id):
    data = request.get_json(silent=True) or {}
    if type(data.get("monitored")) is not bool:
        return jsonify(error="invalid_monitored"), 400
    series = sonarr_api.sonarr_get_by_id(series_id, db)
    if not series:
        return jsonify(error="series_not_found"), 404
    series["monitored"] = data["monitored"]
    if not sonarr_api.sonarr_update_series(series, db, move_files=False):
        return jsonify(error="sonarr_update_failed"), 502
    return jsonify(ok=True, series_id=series_id, monitored=data["monitored"])


@bp.post("/api/sonarr/series/<int:series_id>/episodes/monitor")
def sonarr_episode_monitor_json(series_id):
    data = request.get_json(silent=True) or {}
    ids = data.get("episode_ids")
    if (type(data.get("monitored")) is not bool or not isinstance(ids, list)
            or not 1 <= len(ids) <= 200 or any(type(i) is not int or i <= 0 for i in ids)):
        return jsonify(error="invalid_episode_ids_or_monitored"), 400
    try:
        episodes = sonarr_api.sonarr_get_episodes(series_id, db, strict=True)
    except Exception:
        return jsonify(error="sonarr_inventory_unavailable"), 502
    if not set(ids).issubset({e.get("id") for e in episodes}):
        return jsonify(error="episode_not_in_series"), 400
    if not sonarr_api.sonarr_set_episode_monitor(list(dict.fromkeys(ids)), data["monitored"], db):
        return jsonify(error="sonarr_update_failed"), 502
    return jsonify(ok=True, episode_ids=list(dict.fromkeys(ids)), monitored=data["monitored"])


@bp.get("/api/sonarr/queue")
def sonarr_queue_json():
    page = request.args.get("page", 1, type=int)
    limit = request.args.get("limit", 50, type=int)
    if not 1 <= page or not 1 <= limit <= 200:
        return jsonify(error="invalid_pagination"), 400
    cfg = sonarr_api.sonarr_get_client(db)
    try:
        response = requests.get(cfg["url"].rstrip("/") + "/api/v3/queue",
                                headers=cfg["headers"],
                                params={"page": page, "pageSize": limit,
                                        "includeUnknownSeriesItems": "true"},
                                timeout=(5, 30), allow_redirects=False)
        if response.status_code != 200:
            return jsonify(error="sonarr queue unavailable"), 502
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
        return jsonify(error="sonarr queue unavailable"), 502
