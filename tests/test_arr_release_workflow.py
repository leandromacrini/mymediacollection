import base64
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
from flask import Flask

from api import arr_download_api as clients
from api import extended_search_api as search
with patch("core.db_core.MediaDB"):
    from app.routes import arr_releases
    from app.routes.sonarr import _missing_episodes


class ArrReleaseTest(unittest.TestCase):
    def test_sonarr_counts_episode_associations_including_specials(self):
        # Four episodes are associated with files, even if a single file covers all four.
        seasons = [
            {"seasonNumber": 1, "statistics": {"totalEpisodeCount": 5, "episodeFileCount": 4}},
            {"seasonNumber": 0, "monitored": False,
             "statistics": {"totalEpisodeCount": 3, "episodeFileCount": 1}},
        ]
        self.assertEqual(_missing_episodes(seasons), {"missing_episodes": 1, "missing_specials": 2})
        self.assertIsNone(_missing_episodes([{"seasonNumber": 0}])["missing_specials"])

    def test_cache_ranks_title_and_flags_spinoff_and_category(self):
        rows = [
            SimpleNamespace(title="Avatar: La leggenda di Korra (2012)", topic_id=1, media_type="series"),
            SimpleNamespace(title="Avatar (2009)", topic_id=2, media_type="movie"),
            SimpleNamespace(title="Avatar (2005) S01", topic_id=3, media_type="series"),
        ]
        results = search._build_ddu_response(
            {"q": "Avatar", "year": 2005, "kind": "tv", "cache_only": True}, {}, [], rows, None
        )
        self.assertEqual(results[0]["release_id"], "3")
        matches = {item["release_id"]: item["match"] for item in results}
        self.assertIn("Categoria diversa", matches["2"]["notes"])
        self.assertIn("Titolo parziale o variante", matches["1"]["notes"])
        self.assertNotIn("id_match", matches["3"])

    def test_animeworld_prioritizes_title_and_year(self):
        items = [
            {"name": "Cowboy Bebop (ITA)", "link": "https://www.animeworld.ac/play/bebop", "year": "1998", "episodes": 26},
            {"name": "Cowboy Bebop: The Movie", "link": "https://www.animeworld.ac/play/movie", "year": "2001"},
        ]
        with patch.object(arr_releases.animeworld_api, "find_releases", return_value=items) as find:
            results = arr_releases._animeworld_candidates(["Cowboy Bebop", "Other title"], 1998)
        find.assert_called_once_with("Cowboy Bebop")
        self.assertEqual(results[0]["title_hint"], "Cowboy Bebop (ITA)")
        self.assertIn("Anno diverso", results[1]["match"]["notes"])

    def test_mircrew_reads_visible_magnet_without_using_thanks(self):
        url = "https://mircrew-releases.org/viewtopic.php?t=42"
        magnet = "magnet:?xt=urn:btih:" + "a" * 40
        html = f'<a href="{magnet}">Magnet</a><a href="?thanks=1">Grazie</a>'
        with patch.object(arr_releases.mircrew_browser, "fetch_release_html", return_value=html) as fetch:
            detail = arr_releases.mircrew_api._resolve_release_detail(url, "42")
        self.assertEqual(detail["magnet_links"], [magnet])
        self.assertFalse(detail["thanks_clicked"])
        fetch.assert_called_once_with(url)

    def test_animeworld_download_routes_to_its_client_with_selected_season(self):
        item = {"title_hint": "Anime Season 2", "release_url": "https://www.animeworld.ac/play/anime", "episodes": 12}
        result = arr_releases._animeworld_release_items([item], "tv")[0]
        self.assertEqual(result["season"], 2)
        with patch.object(arr_releases.animeworld_download_api, "AnimeWorldClient") as factory:
            factory.return_value.download.return_value = {"status": "present"}
            sent = arr_releases._download_animeworld({"release_id": result["release_id"], "season": 3}, Mock())
        factory.return_value.download.assert_called_once_with(item["release_url"], 3)
        self.assertEqual(sent, [{"status": "present"}])

    def test_animeworld_prepare_hashes_info_section(self):
        from api.animeworld_download_api import AnimeWorldClient
        response = Mock(status_code=200, headers={"Content-Type": "application/x-bittorrent"},
                        content=b"d4:infod4:name5:Animeee")
        session = Mock()
        session.get.return_value = response
        client = AnimeWorldClient(session, "movie")
        name, content, digest = client.prepare("https://www.animeworld.ac/play/anime", None)
        self.assertEqual(name, "Anime")
        self.assertEqual(content, response.content)
        self.assertEqual(len(digest), 40)
        self.assertNotIn("season", session.get.call_args.kwargs["params"])
        self.assertEqual(client.category, "radarr")

    def test_ddu_reads_original_post_date_with_italian_month(self):
        html = '<div class="postbody"><p class="author">da Autore » 19 mag 2019 05:57 am</p></div>'
        html += '<div class="postbody"><p class="author">da Risposta » 26 mag 2019 03:16 pm</p></div>'
        self.assertEqual(arr_releases.ddunlimited_api._extract_created_at(html), "2019-05-19T05:57:00+00:00")

    def test_mircrew_metadata_reads_post_without_following_thanks(self):
        html = ('<div class="postbody"><p class="author">'
                '<time datetime="2022-04-07T09:48:51+00:00">7 aprile</time></p>'
                '<a id="lnk_thanks_post1" href="?thanks=1">Grazie</a></div>')
        url = "https://mircrew-releases.org/viewtopic.php?t=42"
        with patch.object(arr_releases.mircrew_browser, "fetch_release_html", return_value=html) as fetch:
            data = arr_releases.mircrew_api.get_release_metadata({"release_url": url})
        fetch.assert_called_once_with(url)
        self.assertEqual(data["created_at"], "2022-04-07T09:48:51+00:00")
        self.assertTrue(data["links_hidden"])

    def test_mircrew_metadata_can_unlock_and_return_magnet(self):
        url = "https://mircrew-releases.org/viewtopic.php?t=42"
        magnet = "magnet:?xt=urn:btih:" + "a" * 40
        locked = '<a id="lnk_thanks_post1" href="?thanks=1">Grazie</a>'
        unlocked = f'<a href="{magnet}">Magnet</a>'
        with patch.object(arr_releases.mircrew_browser, "fetch_release_html", side_effect=[locked, unlocked]) as fetch:
            data = arr_releases.mircrew_api.get_release_metadata({"release_url": url}, allow_thanks=True)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(data["magnet_links"], [magnet])
        self.assertFalse(data["links_hidden"])

    def test_mircrew_legacy_get_reads_but_only_post_unlocks(self):
        app = Flask(__name__)
        app.register_blueprint(arr_releases.bp)
        url = "/api/arr/releases/mircrew-metadata"
        row = {"release_id": "42", "release_url": "https://mircrew-releases.org/viewtopic.php?t=42"}
        with app.test_client() as browser, patch.object(arr_releases.mircrew_api, "get_release_by_id", return_value=row), \
                patch.object(arr_releases.mircrew_api, "get_release_metadata", return_value={}) as metadata:
            self.assertEqual(browser.get(url, query_string={"release_id": "42"}).status_code, 200)
            metadata.assert_called_with(row, allow_thanks=False)
            self.assertEqual(browser.post(url, json={"release_id": "42"}).status_code, 200)
            metadata.assert_called_with(row, allow_thanks=True)

    def test_animeworld_numeric_suffix_needs_catalog_title_and_season(self):
        suggest = arr_releases._animeworld_season
        aliases = ["A Day Before Us", "Yeon-ae Halujeon"]
        seasons = {0, 1, 2, 3}
        self.assertEqual(suggest("A Day Before Us 2 (ITA)", aliases, seasons), 2)
        self.assertEqual(suggest("A Day Before Us 2 (ITA)", aliases, {1}), 1)
        self.assertEqual(suggest("A Day Before Us 2", [*aliases, "A Day Before Us 2"], seasons), 1)
        self.assertEqual(suggest("2 Stupid Dogs", ["2 Stupid Dogs"], seasons), 1)

    def test_hash_normalization(self):
        hex_hash = "0123456789abcdef0123456789abcdef01234567"
        base32_hash = base64.b32encode(bytes.fromhex(hex_hash)).decode().lower()
        self.assertEqual(clients.magnet_hash(f"magnet:?xt=urn%3Abtih%3A{base32_hash}"), hex_hash)
        self.assertEqual(clients.magnet_hash(f"magnet:?xt=urn:btih:{hex_hash.upper()}"), hex_hash)
        self.assertIsNone(clients.magnet_hash("magnet:?xt=urn:btih:bad"))
        ed_hash = "0123456789ABCDEF" * 2
        self.assertEqual(clients.ed2k_hash(f"ed2k://|file|Speciale.mkv|42|{ed_hash}|/"), ed_hash.lower())

    def test_ed2k_hash_with_aich_metadata(self):
        ed_hash = "0123456789ABCDEF" * 2
        aich_hash = "ABCD2345" * 4
        link = f"ed2k://|file|Film.iso|42|{ed_hash}|h={aich_hash}|/"
        self.assertEqual(clients.ed2k_hash(link), ed_hash.lower())

    def test_qbittorrent_login_accepts_no_content(self):
        session = Mock(headers={})
        session.request.return_value = Mock(status_code=204, text="", ok=True, is_redirect=False)
        clients.QBittorrent({"qbittorrent_username": "test", "qbittorrent_password": "test"}, session)
        self.assertTrue(session.request.call_args.args[1].endswith("/auth/login"))

    def test_qbittorrent_add_sends_arr_category(self):
        session = Mock(headers={})
        session.request.return_value = Mock(status_code=204, text="", ok=True, is_redirect=False)
        clients.QBittorrent({}, session, category="sonarr").add("magnet:?xt=urn:btih:example")
        self.assertEqual(session.request.call_args.kwargs["data"]["category"], "sonarr")

    def test_existing_hash_does_not_send(self):
        client = Mock()
        client.contains.return_value = True
        self.assertEqual(clients.add_verified(client, "Speciale", "link", "hash")["status"], "present")
        client.add.assert_not_called()

    def test_timeout_checks_client_without_retrying_add(self):
        client = Mock()
        client.contains.side_effect = [False, True]
        client.add.side_effect = requests.Timeout()
        result = clients.add_verified(client, "Speciale", "link", "hash")
        self.assertEqual(result["status"], "added")
        client.add.assert_called_once_with("link")

    def test_failed_inventory_check_blocks_add(self):
        client = Mock()
        client.contains.side_effect = requests.Timeout()
        self.assertEqual(clients.add_verified(client, "Speciale", "link", "hash")["status"], "error")
        client.add.assert_not_called()

    def test_qbittorrent_access_checked_before_mircrew_details(self):
        with patch.object(arr_releases.mircrew_api, "get_release_by_id", return_value={"release_id": "42"}), \
                patch.object(arr_releases.mircrew_api, "get_release_detail") as details, \
                patch.object(clients, "QBittorrent") as qb:
            qb.return_value.call.side_effect = clients.ClientAttention("Accesso rifiutato")
            with self.assertRaisesRegex(clients.ClientAttention, "Accesso rifiutato"):
                arr_releases._download("mircrew", "42", "", Mock())
            details.assert_not_called()

    def test_download_accepts_explicit_json_and_reports_outcomes(self):
        app = Flask(__name__)
        app.register_blueprint(arr_releases.bp)
        with app.test_client() as browser, patch.object(arr_releases, "_download") as download:
            download.return_value = [{"name": "Speciale", "status": "present"}]
            url = "/api/arr/releases/download"
            self.assertEqual(browser.get(url).status_code, 405)
            self.assertEqual(browser.post(url, data={"source": "mircrew"}).status_code, 400)
            download.assert_not_called()
            response = browser.post(url, json={"source": "mircrew", "release_id": "42"})
            self.assertEqual(response.json["files"], download.return_value)
            self.assertEqual(download.call_args.args[:3], ("mircrew", "42", ""))
