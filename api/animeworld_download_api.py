import base64
import hashlib
import os
import re
from urllib.parse import urlsplit

import bencodepy

from api.arr_download_api import ClientAttention, add_verified


def is_release_url(url):
    try:
        parts = urlsplit(url)
        return bool(
            parts.scheme == "https"
            and re.fullmatch(r"(?:www\.)?animeworld\.[a-z]{2,6}", parts.hostname or "")
            and parts.netloc == parts.hostname
            and re.fullmatch(r"/play/[a-zA-Z0-9._-]+", parts.path)
            and not parts.query and not parts.fragment
        )
    except ValueError:
        return False


class AnimeWorldClient:
    def __init__(self, session, kind):
        self.session = session
        self.url = (os.environ.get("MMC_ANIMEWORLD_CLIENT_URL") or "http://animeworld-client:8787").rstrip("/")
        self.category = "sonarr" if kind == "tv" else "radarr"

    def prepare(self, url, season, *, episode=None):
        params = {"t": "download", "id": base64.urlsafe_b64encode(url.encode()).decode()}
        if season is not None:
            params["season"] = season
        if episode is not None:
            params["ep"] = episode
        response = self.session.get(self.url + "/api", params=params, timeout=60, allow_redirects=False)
        if response.status_code != 200 or "application/x-bittorrent" not in response.headers.get("Content-Type", ""):
            raise ClientAttention("AnimeWorld Client non ha potuto preparare il file o il pacchetto della stagione.")
        data = response.content
        try:
            info = bencodepy.decode(data)[b"info"]
            digest = hashlib.sha1(bencodepy.encode(info)).hexdigest()
            name = info[b"name"].decode("utf-8")
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            raise ClientAttention("AnimeWorld Client ha restituito metadati non validi.") from exc
        return name, data, digest

    def sample(self, url, kind):
        is_tv = kind == "tv"
        name, data, _ = self.prepare(url, 1 if is_tv else None, episode=1 if is_tv else None)
        info = bencodepy.decode(data)[b"info"]
        # The bridge uses 1 byte as a placeholder when the file size is unknown.
        length = info.get(b"length", 0)
        return {
            "sample_file": name,
            "sample_size": length if length > 1 else None,
            "sample_kind": "episode" if is_tv else "movie",
        }

    def contains(self, digest):
        response = self.session.get(self.url + "/api/v2/torrents/info", params={"hashes": digest}, timeout=8)
        response.raise_for_status()
        return any(item.get("hash") == digest for item in response.json())

    def add(self, data):
        response = self.session.post(
            self.url + "/api/v2/torrents/add",
            data={"category": self.category},
            files={"torrents": ("animeworld.torrent", data, "application/x-bittorrent")},
            timeout=12,
            allow_redirects=False,
        )
        response.raise_for_status()

    def download(self, url, season):
        name, data, digest = self.prepare(url, season)
        return add_verified(self, name, data, digest)
