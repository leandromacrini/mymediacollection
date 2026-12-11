import unittest
from unittest.mock import patch
import mcp_server


class CatalogTests(unittest.TestCase):
    def test_missing_movies(self):
        data = {"items": [{"has_file": True}, {"has_file": False}], "counts": {}}
        self.assertEqual(mcp_server._page(data, 1, 50, True, "movie")["total"], 1)

    def test_missing_series(self):
        data = {"items": [{"missing_episodes": None}, {"missing_episodes": 0},
                          {"missing_episodes": 2}]}
        self.assertEqual(mcp_server._page(data, 1, 50, True, "tv")["total"], 1)

    def test_pagination(self):
        data = {"items": list(range(5))}
        self.assertEqual(mcp_server._page(data, 2, 2, False, "movie")["items"], [2, 3])
        self.assertTrue(mcp_server._page(data, 2, 2, False, "movie")["has_more"])

    @patch("mcp_server.requests.get")
    def test_local_get(self, get):
        get.return_value.json.return_value = {"items": []}
        self.assertEqual(mcp_server._get("/api/radarr/list"), {"items": []})
        get.assert_called_once_with("http://127.0.0.1:5000/api/radarr/list",
                                    params={}, timeout=(5, 170))


if __name__ == "__main__":
    unittest.main()
