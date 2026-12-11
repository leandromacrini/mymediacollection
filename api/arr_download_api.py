import base64
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import parse_qs, urlsplit

import requests

QB_SERVICE = "qBittorrent Docker"
QB_SETTINGS = (
    ("qbittorrent_url", "URL WebUI", "http://qbittorrent-docker:8082", "string"),
    ("qbittorrent_username", "Utente", "", "string"),
    ("qbittorrent_password", "Password", "", "password"),
)


class ClientAttention(Exception):
    pass


def magnet_hash(link):
    url = urlsplit(link)
    if url.scheme != "magnet":
        return None
    for value in parse_qs(url.query).get("xt", []):
        if not value.lower().startswith("urn:btih:"):
            continue
        value = value[9:]
        if re.fullmatch(r"[a-fA-F0-9]{40}", value):
            return value.lower()
        if re.fullmatch(r"[a-zA-Z2-7]{32}", value):
            return base64.b32decode(value.upper()).hex()
    return None


def ed2k_hash(link):
    match = re.fullmatch(r"ed2k://\|file\|[^|\r\n]+\|\d+\|([a-f0-9]{32})\|(?:h=[a-z2-7]{32}\|)?/(?:\|[^\r\n]*)?", link, re.I)
    return match[1].lower() if match else None


class QBittorrent:
    def __init__(self, cfg, session, *, category=None):
        self.session = session
        self.category = category
        self.url = (cfg.get("qbittorrent_url") or QB_SETTINGS[0][2]).rstrip("/")
        parsed = urlsplit(self.url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment:
            raise ClientAttention("Controlla l'URL di qBittorrent Docker nei Settings.")
        self.session.headers["Referer"] = self.url + "/"
        username = cfg.get("qbittorrent_username")
        password = cfg.get("qbittorrent_password")
        if username or password:
            login = self.call("POST", "auth/login", data={"username": username or "", "password": password or ""})
            if login.status_code != 204 and login.text.strip() != "Ok.":
                raise ClientAttention("Accesso a qBittorrent Docker rifiutato. Controlla i Settings.")

    def call(self, method, path, **kwargs):
        response = self.session.request(method, f"{self.url}/api/v2/{path}", timeout=8, allow_redirects=False, **kwargs)
        if response.status_code in (401, 403):
            raise ClientAttention("Accesso a qBittorrent Docker rifiutato. Controlla i Settings.")
        if not response.ok or response.is_redirect:
            raise requests.RequestException("Risposta inattesa di qBittorrent Docker.")
        return response

    def contains(self, file_hash):
        items = self.call("GET", "torrents/info", params={"hashes": file_hash}).json()
        return any(str(item.get("hash") or "").lower() == file_hash for item in items)

    def add(self, link):
        data = {"urls": link}
        if self.category:
            data["category"] = self.category
        response = self.call("POST", "torrents/add", data=data)
        if response.status_code != 204 and response.text.strip() != "Ok.":
            raise requests.RequestException("qBittorrent Docker ha rifiutato il magnet.")


class AMule:
    def __init__(self):
        if not (Path.home() / ".aMule" / "remote.conf").is_file():
            raise ClientAttention("Configurazione aMule Docker assente.")

    def command(self, command):
        result = subprocess.run(
            ["amulecmd", "-l", "C", "-c", command],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=10,
        )
        if result.returncode or "Connection established" not in result.stdout:
            raise ClientAttention("Connessione ad aMule Docker non riuscita.")
        return result.stdout

    def contains(self, file_hash):
        for command in ("show dl", "show shared"):
            hashes = re.findall(r"^\s*>\s*([0-9A-Fa-f]{32})(?=\s)", self.command(command), re.M)
            if file_hash in {value.lower() for value in hashes}:
                return True
        return False

    def add(self, link):
        self.command("add " + link)


def add_verified(client, name, link, file_hash):
    result = {"name": name, "hash": file_hash}
    if not file_hash:
        return {**result, "status": "attention", "message": "Identificatore assente o non supportato."}
    try:
        if client.contains(file_hash):
            return {**result, "status": "present"}
    except ClientAttention as exc:
        return {**result, "status": "attention", "message": str(exc)}
    except (requests.RequestException, OSError, subprocess.SubprocessError, ValueError):
        return {**result, "status": "error", "message": "Impossibile controllare i doppioni nel client."}

    add_error = False
    try:
        client.add(link)
    except (ClientAttention, requests.RequestException, OSError, subprocess.SubprocessError):
        add_error = True

    # A timeout can follow a successful submission. Always recheck, without resending.
    for delay in (0, 0.5, 1):
        time.sleep(delay)
        try:
            if client.contains(file_hash):
                return {**result, "status": "added"}
        except (ClientAttention, requests.RequestException, OSError, subprocess.SubprocessError, ValueError):
            break
    return {
        **result,
        "status": "error" if add_error else "attention",
        "message": "Aggiunta non confermata nel client. Nessun reinvio automatico.",
    }


def test_connection(cfg):
    try:
        with requests.Session() as session:
            version = QBittorrent(cfg, session).call("GET", "app/version").text.strip()
        if not re.fullmatch(r"v?\d+\.\d+[^\s<]{0,40}", version):
            return False, "Risposta inattesa da qBittorrent Docker."
        return True, f"Connessione a qBittorrent Docker riuscita ({version})."
    except ClientAttention as exc:
        return False, str(exc)
    except (requests.RequestException, ValueError):
        return False, "Connessione a qBittorrent Docker non riuscita."
