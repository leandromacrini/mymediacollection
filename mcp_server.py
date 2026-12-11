"""Native MCP interface to MMC's existing local HTTP API."""
from typing import Annotated
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field
import requests

mcp = FastMCP("MMC")
BASE = "http://127.0.0.1:5000"
READ = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True}
Page = Annotated[int, Field(ge=1)]
Limit = Annotated[int, Field(ge=1, le=200)]


def _get(path, **params):
    try:
        response = requests.get(BASE + path, params=params, timeout=(5, 170))
    except requests.Timeout:
        raise ToolError("MMC request timed out") from None
    except requests.RequestException:
        raise ToolError("MMC local API unavailable") from None
    if not response.ok:
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        detail = payload.get("error") if isinstance(payload, dict) else None
        raise ToolError(f"MMC HTTP {response.status_code}: {detail or 'Request failed'}")
    return response.json()


def _page(data, page, limit, missing_only, kind, compact=False):
    items = data["items"]
    if missing_only:
        if kind == "movie":
            items = [x for x in items if not x.get("has_file")]
        else:
            items = [x for x in items if (x.get("missing_episodes") or 0) > 0]
    if compact:
        items = [{k: v for k, v in x.items() if k not in ("path", "root_folder", "slug") and v is not None} for x in items]
    start = (page - 1) * limit
    return {"items": items[start:start + limit], "total": len(items),
            "page": page, "limit": limit, "counts": data.get("counts"),
            "has_more": start + limit < len(items)}


@mcp.tool(annotations=READ)
def list_movies(page: Page = 1, limit: Limit = 50, missing_only: bool = True, compact: bool = False) -> dict:
    """List Radarr movies, optionally only those without a file."""
    return _page(_get("/api/radarr/list"), page, limit, missing_only, "movie", compact)


@mcp.tool(annotations=READ)
def list_series(page: Page = 1, limit: Limit = 50, missing_only: bool = True, compact: bool = False) -> dict:
    """List Sonarr series. Missing-only includes known missing regular episodes, not specials or unknown counts."""
    return _page(_get("/api/sonarr/list"), page, limit, missing_only, "tv", compact)


@mcp.tool(annotations=READ)
def search_movie(q: str, year: str = "", tmdbid: str = "", imdbid: str = "") -> dict:
    """Search cached movie release candidates using title and optional identifiers."""
    return _get("/api/arr/releases/search/movie", q=q, year=year, tmdbid=tmdbid, imdbid=imdbid)


@mcp.tool(annotations=READ)
def search_series(q: str, year: str = "", tvdbid: str = "", imdbid: str = "") -> dict:
    """Search cached TV release candidates using title and optional identifiers."""
    return _get("/api/arr/releases/search/tv", q=q, year=year, tvdbid=tvdbid, imdbid=imdbid)


@mcp.tool(annotations=READ)
def search_anime_movie(q: str, year: str = "", tmdbid: str = "", imdbid: str = "") -> dict:
    """Search AnimeWorld for movie candidates."""
    return _get("/api/arr/releases/animeworld/movie", q=q, year=year, tmdbid=tmdbid, imdbid=imdbid)


@mcp.tool(annotations=READ)
def search_anime_series(q: str, year: str = "", tvdbid: str = "", imdbid: str = "") -> dict:
    """Search AnimeWorld for TV candidates."""
    return _get("/api/arr/releases/animeworld/tv", q=q, year=year, tvdbid=tvdbid, imdbid=imdbid)


@mcp.tool(annotations=READ)
def mircrew_metadata(release_id: str) -> dict:
    """Read visible metadata for a previously returned MIRCrew release."""
    return _get("/api/arr/releases/mircrew-metadata", release_id=release_id)


@mcp.tool(annotations=READ)
def ddu_metadata(release_id: str, release_url: str) -> dict:
    """Read metadata for a previously returned DDUnlimited release."""
    return _get("/api/arr/releases/ddu-metadata", release_id=release_id, release_url=release_url)


@mcp.tool(annotations=READ)
def animeworld_metadata(release_id: str) -> dict:
    """Read sample metadata for a previously returned AnimeWorld release."""
    return _get("/api/arr/releases/animeworld-metadata", release_id=release_id)


PositiveId = Annotated[int, Field(gt=0)]


def _inventory_page(items, page, limit):
    start = (page - 1) * limit
    return {"items": items[start:start + limit], "total": len(items),
            "page": page, "limit": limit, "has_more": start + limit < len(items)}


def _episode_page(data, page, limit, missing_only, include_specials, season):
    items = [e for e in data["items"]
             if (include_specials or e["season"] != 0)
             and (season is None or e["season"] == season)
             and (not missing_only or e["has_file"] is False)]
    result = _inventory_page(items, page, limit)
    result.update(series_id=data["series_id"], title=data["title"])
    return result


@mcp.tool(annotations=READ)
def list_episodes(series_id: PositiveId, page: Page = 1, limit: Limit = 50,
                  missing_only: bool = True, include_specials: bool = False,
                  season: Annotated[int, Field(ge=0)] | None = None) -> dict:
    """List Sonarr episode inventory by Sonarr internal series ID (not TVDB ID).
    Missing means has_file is false, regardless of monitored or air date.
    Specials are excluded unless include_specials is true.
    """
    data = _get(f"/api/sonarr/series/{series_id}/episodes")
    return _episode_page(data, page, limit, missing_only, include_specials, season)


@mcp.tool(annotations=READ)
def list_wanted(page: Page = 1, limit: Limit = 50,
                query: str = "", media_type: str = "") -> dict:
    """Read Wanted inventory; optionally filter by title and movie/series."""
    if media_type not in ("", "movie", "series"):
        raise ToolError("media_type must be movie or series")
    items = _get("/api/wanted/items")["items"]
    q = query.casefold().strip()
    items = [x for x in items if
             (not media_type or x["media_type"] == media_type)
             and (not q or q in (x.get("title") or "").casefold()
                  or q in (x.get("original_title") or "").casefold())]
    return _inventory_page(items, page, limit)


@mcp.tool(annotations=READ)
def list_plex_media(page: Page = 1, limit: Limit = 50,
                    query: str = "", library: str = "") -> dict:
    """Read Plex catalog and its existing Radarr/Sonarr/Wanted links."""
    data = _get("/api/plex/media")
    q = query.casefold().strip()
    items = [x for x in data["items"] if
             (not library or (x.get("library") or "").casefold() == library.casefold())
             and (not q or q in (x.get("title") or "").casefold())]
    # Do not expose server identifiers or credential-bearing image URLs.
    fields = ("title", "year", "media_type", "library", "rating_key",
              "tmdb_id", "imdb_id", "tvdb_id", "in_radarr", "in_sonarr", "in_wanted")
    items = [{k: x.get(k) for k in fields} for x in items]
    return _inventory_page(items, page, limit)


@mcp.tool(annotations=READ)
def plex_media_details(rating_key: PositiveId) -> dict:
    """Read descriptive Plex metadata without credential-bearing image URLs."""
    data = _get(f"/api/plex/media/{rating_key}")["details"]
    fields = ("title", "original_title", "summary", "year", "type", "studio",
              "content_rating", "duration", "rating", "audience_rating", "genres",
              "tmdb_id", "imdb_id", "tvdb_id")
    return {k: data.get(k) for k in fields}


@mcp.tool(annotations=READ)
def catalog_overview() -> dict:
    """Return dashboard catalog counts, without browser settings or secrets."""
    data = _get("/api/dashboard/data")
    return {k: data.get(k) for k in ("counts", "radarr_info", "sonarr_info", "wanted_sources")}


WRITE = {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True}
ADD = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True}


def _mutate(path, payload=None, method="POST"):
    try:
        response = requests.request(method, BASE + path, json=payload, timeout=(5, 170))
    except requests.RequestException:
        raise ToolError("MMC write request failed; verify state before retrying") from None
    try:
        data = response.json()
    except ValueError:
        raise ToolError(f"MMC HTTP {response.status_code}: invalid response") from None
    if not response.ok or data.get("ok") is False:
        raise ToolError(f"MMC HTTP {response.status_code}: {data.get('error', 'Request failed')}")
    return data


def _confirmed(confirm):
    if not confirm:
        raise ToolError("Explicit user confirmation required before this operation")


def _arr_service(service):
    if service not in ("radarr", "sonarr"):
        raise ToolError("service must be radarr or sonarr")
    return service


@mcp.tool(annotations=READ)
def arr_options(service: str) -> dict:
    """List configured root folders and quality profiles."""
    return _get(f"/api/{_arr_service(service)}/options")


@mcp.tool(annotations=READ)
def lookup_wanted(media_item_id: PositiveId, source: str, query: str = "") -> dict:
    """Find external catalog identifiers for a Wanted item."""
    if source not in ("tmdb", "tvdb", "anilist"):
        raise ToolError("Unsupported catalog source")
    return _get(f"/api/wanted/{media_item_id}/lookup/{source}", q=query)


@mcp.tool(annotations=ADD)
def create_wanted(title: str, media_type: str, year: int | None = None,
                  confirm: bool = False) -> dict:
    """Create a Wanted catalog record; no files are acquired."""
    _confirmed(confirm)
    return _mutate("/api/wanted/items", dict(title=title, media_type=media_type, year=year))


@mcp.tool(annotations=WRITE)
def remove_wanted(media_item_id: PositiveId, confirm: bool = False) -> dict:
    """Remove a Wanted record from MMC, not media files."""
    _confirmed(confirm)
    return _mutate(f"/api/wanted/items/{media_item_id}", method="DELETE")


@mcp.tool(annotations=WRITE)
def set_wanted_external_id(media_item_id: PositiveId, source: str,
                           external_id: str, confirm: bool = False) -> dict:
    """Associate a verified external catalog identifier with a Wanted record."""
    _confirmed(confirm)
    if source not in ("tmdb", "tvdb", "anilist", "imdb"):
        raise ToolError("Unsupported external ID source")
    digits = external_id[2:] if source == "imdb" and external_id.startswith("tt") else external_id
    if not digits.isascii() or not digits.isdigit() or int(digits) <= 0 or (source == "imdb" and not external_id.startswith("tt")):
        raise ToolError("Invalid external ID")
    return _mutate(f"/api/wanted/{media_item_id}/external",
                   dict(source=source, external_id=external_id))


@mcp.tool(annotations=WRITE)
def configure_wanted_arr(media_item_id: PositiveId, service: str, root_folder: str,
                         profile_id: PositiveId, update_existing: bool = False,
                         monitor_specials: bool = False, confirm: bool = False) -> dict:
    """Add a Wanted record to Radarr/Sonarr or update its configuration.
    Updating may move existing files. Automatic release search is disabled.
    """
    _confirmed(confirm)
    service = _arr_service(service)
    options = _get(f"/api/{service}/options")
    roots = options.get("root_folders") or []
    profiles = options.get("profiles") or []
    if root_folder not in [r.get("path") if isinstance(r, dict) else r for r in roots]:
        raise ToolError("Select an existing root folder from arr_options")
    if profile_id not in [p.get("id") for p in profiles if isinstance(p, dict)]:
        raise ToolError("Select an existing quality profile from arr_options")
    action = "update" if update_existing else "add"
    return _mutate(f"/api/wanted/{media_item_id}/{service}/{action}",
                   dict(root_folder=root_folder, profile_id=profile_id,
                        enable_search=False, monitor_specials=monitor_specials))


@mcp.tool(annotations=WRITE)
def set_movie_monitor(tmdb_id: PositiveId, monitored: bool, confirm: bool = False) -> dict:
    """Set Radarr movie monitoring using its TMDB identifier."""
    _confirmed(confirm)
    return _mutate(f"/api/radarr/movie/{tmdb_id}/monitor", dict(monitored=monitored))


@mcp.tool(annotations=WRITE)
def set_series_monitor(series_id: PositiveId, monitored: bool, confirm: bool = False) -> dict:
    """Set Sonarr series monitoring using its internal ID."""
    _confirmed(confirm)
    return _mutate(f"/api/sonarr/series/{series_id}/monitor", dict(monitored=monitored))


@mcp.tool(annotations=WRITE)
def set_episode_monitor(series_id: PositiveId, episode_ids: list[PositiveId],
                        monitored: bool, confirm: bool = False) -> dict:
    """Set monitoring of selected episodes belonging to the specified series."""
    _confirmed(confirm)
    return _mutate(f"/api/sonarr/series/{series_id}/episodes/monitor",
                   dict(episode_ids=episode_ids, monitored=monitored))


@mcp.tool(annotations=READ)
def plex_job_status(job_id: str, comparison: bool = False) -> dict:
    """Check the progress of a previously started Plex import or comparison."""
    path = "/compare/plex/status" if comparison else "/import/plex/status"
    data = _get(path, job_id=job_id)
    return {k: data.get(k) for k in ("status", "stage", "processed", "total")}


@mcp.tool(annotations=READ)
def arr_queue(service: str, page: Page = 1, limit: Limit = 50) -> dict:
    """Read Radarr or Sonarr queue and transfer progress."""
    return _get(f"/api/{_arr_service(service)}/queue", page=page, limit=limit)


@mcp.tool(annotations=READ)
def qbittorrent_queue(page: Page = 1, limit: Limit = 50) -> dict:
    """Read qBittorrent transfers without tracker URLs or local paths."""
    items = _get("/api/arr/clients/qbittorrent/queue")["items"]
    return _inventory_page(items, page, limit)


@mcp.tool(annotations=READ)
def amule_status() -> dict:
    """Check connectivity to the configured aMule client."""
    return _get("/api/arr/clients/amule/status")


@mcp.tool(annotations=READ)
def cache_activity(source: str) -> dict:
    """Read cache refresh progress for MIRCrew or DDUnlimited."""
    if source not in ("mircrew", "ddunlimited"):
        raise ToolError("Unsupported cache source")
    data = _get(f"/api/{source}/cache/progress")
    fields = ("running", "total_sources", "processed_sources", "items_count",
              "started_at", "updated_at", "cancelled", "pages_scanned", "pages_read")
    result = {k: data[k] for k in fields if k in data}
    result["has_error"] = bool(data.get("error"))
    return result


@mcp.tool(annotations=READ)
def browser_session_status(source: str) -> dict:
    """Check the existing browser session without exposing internal URLs."""
    if source not in ("mircrew", "ddunlimited"):
        raise ToolError("Unsupported browser source")
    data = _get(f"/api/{source}/browser/status")
    return {k: data[k] for k in ("ok", "state", "label") if k in data}


@mcp.tool(annotations=ADD)
def submit_authorized_transfer(link: str, authorized: bool = False,
                               confirm: bool = False) -> dict:
    """Submit a user-supplied magnet or ED2K file link for content the user
    has permission to download. Do not select or obtain a release on behalf
    of the user. Requires explicit authorization and confirmation.
    """
    _confirmed(confirm)
    if not authorized:
        raise ToolError("User must confirm permission to download this content")
    data = _mutate("/api/arr/clients/authorized-transfer",
                   dict(link=link, authorized=True))
    if data.get("status") not in ("added", "present"):
        raise ToolError(data.get("message") or "Transfer not confirmed; inspect client before retrying")
    return data


if __name__ == "__main__":
    mcp.run(transport="http", host="0.0.0.0", port=5001, stateless_http=True)
