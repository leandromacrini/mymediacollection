# MMC native MCP

The existing Gunicorn command remains unchanged. The Docker entrypoint starts
it and FastMCP under a small supervisor. FastMCP listens on port 5001 inside
Docker; do not publish this port. ContextForge can use
http://my-media-collection:5001/mcp on the shared Docker network.
No internal authentication is configured; only trusted containers should
have network access. The gateway must enforce external authentication.
The MCP server calls fixed local HTTP routes on port 5000 so process-local
release IDs and locks remain owned by the existing Gunicorn worker.

Thirty tools are exposed, including catalog management, queue inspection and explicit authorized transfer submission. Forum release download routes are not exposed through MCP. Write tools require explicit confirmation; this is a caller acknowledgement, not an independent authorization mechanism. Gateway authentication and permissions remain mandatory.
Catalog tools paginate and default to missing items; unknown Sonarr counts
and specials are excluded from missing-only results. Pagination is not a
snapshot, so changing catalog order can affect subsequent pages.

Build from the repository directory:
```sh
docker compose build my-media-collection
docker compose up -d --no-deps my-media-collection
docker compose logs --tail=100 my-media-collection
```

Check discovery from the container using an MCP client or register the URL in
ContextForge. The gateway SSRF policy must permit the resolved container IP.

FastMCP 2.14.7 is pinned. The server uses stateless HTTP because tools do not
need persistent MCP sessions. Backend HTTP errors are returned as MCP tool
errors with the application's JSON error message when available.
Shell scripts use LF via .gitattributes; the Docker build also normalizes the
entrypoint to LF as a safeguard.

Additional read tools: list_episodes (Sonarr internal series ID, paginated,
missing files regardless of air date or monitoring), list_wanted,
list_plex_media, plex_media_details and catalog_overview. Plex image URLs
and server identifiers are deliberately excluded to avoid exposing tokens.

Catalog list_movies and list_series accept compact=true to omit internal paths,
root folders, slugs and null fields. Plex API requests use an authentication
header and bounded timeouts. Plex image URLs remain available to the existing
web UI but are never included in MCP responses.

Queue tools: arr_queue, qbittorrent_queue, amule_status, cache_activity and
browser_session_status. submit_authorized_transfer accepts a single explicitly
user-supplied authorized magnet or ED2K link, with duplicate detection and no
automatic retry. It does not retrieve a release from a forum. Confirmation flags
are caller assertions, not proof of rights or independent authentication.
