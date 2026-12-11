import unittest
from unittest.mock import patch
import requests
from api import plex_web_api as plex


class PlexTests(unittest.TestCase):
    def test_guids(self):
        self.assertEqual(plex._extract_ids({"Guid": [{"id": "tmdb://123"}, {"id": "imdb://tt0123456"}, {"id": "tvdb://456"}]}), ("123", "tt0123456", "456"))

    @patch("api.plex_web_api.requests.get")
    @patch("api.plex_web_api._get_config")
    def test_header_and_timeout(self, config, get):
        config.return_value = {"url": "http://plex", "token": "test-secret"}
        get.return_value.status_code = 200
        get.return_value.json.return_value = {}
        plex._plex_request("/library/sections")
        get.assert_called_once_with("http://plex/library/sections", headers={"Accept": "application/json", "X-Plex-Token": "test-secret"}, params={}, timeout=(5, 30), allow_redirects=False)
        get.side_effect = requests.ConnectionError("test-secret")
        with self.assertRaisesRegex(plex.PlexRequestError, "^Plex connection failed$"):
            plex._plex_request("/library/sections")


if __name__ == "__main__":
    unittest.main()
