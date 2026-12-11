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
    response = requests.get(BASE + path, params=params, timeout=(5, 170))
    if not response.ok:
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        detail = payload.get("error") if isinstance(payload, dict) else None
        raise ToolError(f"MMC HTTP {response.status_code}: {detail or 'Request failed'}")
    return response.json()


def _page(data, page, limit, missing_only, kind):
    items = data["items"]
    if missing_only:
        if kind == "movie":
            items = [x for x in items if not x.get("has_file")]
        else:
            items = [x for x in items if (x.get("missing_episodes") or 0) > 0]
    start = (page - 1) * limit
    return {"items": items[start:start + limit], "total": len(items),
            "page": page, "limit": limit, "counts": data.get("counts"),
            "has_more": start + limit < len(items)}


@mcp.tool(annotations=READ)
def list_movies(page: Page = 1, limit: Limit = 50, missing_only: bool = True) -> dict:
    """List Radarr movies, optionally only those without a file."""
    return _page(_get("/api/radarr/list"), page, limit, missing_only, "movie")


@mcp.tool(annotations=READ)
def list_series(page: Page = 1, limit: Limit = 50, missing_only: bool = True) -> dict:
    """List Sonarr series. Missing-only includes known missing regular episodes, not specials or unknown counts."""
    return _page(_get("/api/sonarr/list"), page, limit, missing_only, "tv")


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


if __name__ == "__main__":
    mcp.run(transport="http", host="0.0.0.0", port=5001, stateless_http=True)
