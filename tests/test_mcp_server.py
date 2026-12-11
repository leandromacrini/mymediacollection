import unittest
from unittest.mock import patch
import mcp_server
from fastmcp.exceptions import ToolError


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
        get.return_value.ok = True
        get.return_value.json.return_value = {"items": []}
        self.assertEqual(mcp_server._get("/api/radarr/list"), {"items": []})
        get.assert_called_once_with("http://127.0.0.1:5000/api/radarr/list",
                                    params={}, timeout=(5, 170))

    @patch("mcp_server.requests.get")
    def test_application_error(self, get):
        get.return_value.ok = False
        get.return_value.status_code = 502
        get.return_value.json.return_value = {"error": "Remote browser unavailable"}
        with self.assertRaisesRegex(ToolError, "MMC HTTP 502: Remote browser unavailable"):
            mcp_server._get("/api/example")

    @patch("mcp_server.requests.get")
    def test_non_json_error(self, get):
        get.return_value.ok = False
        get.return_value.status_code = 503
        get.return_value.json.side_effect = ValueError()
        with self.assertRaisesRegex(ToolError, "MMC HTTP 503: Request failed"):
            mcp_server._get("/api/example")


    def test_episode_filter(self):
        data = {"series_id": 34, "title": "Example", "items": [
            {"season": 0, "has_file": False},
            {"season": 1, "has_file": True},
            {"season": 1, "has_file": False},
            {"season": 1, "has_file": None},
        ]}
        result = mcp_server._episode_page(data, 1, 50, True, False, None)
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["series_id"], 34)
        self.assertEqual(mcp_server._episode_page(data, 1, 50, True, True, 0)["total"], 1)

    def test_compact_catalog(self):
        data = {"items": [{"title": "Example", "has_file": False, "path": "/internal", "imdb_id": None}]}
        result = mcp_server._page(data, 1, 50, True, "movie", True)
        self.assertEqual(result["items"], [{"title": "Example", "has_file": False}])


    @patch("mcp_server.requests.request")
    def test_write_confirmation(self, send):
        with self.assertRaises(ToolError):
            mcp_server._confirmed(False)
        send.assert_not_called()

    @patch("mcp_server.requests.request")
    def test_mutate(self, send):
        send.return_value.ok = True
        send.return_value.json.return_value = {"ok": True}
        self.assertEqual(mcp_server._mutate("/api/example", {"monitored": True}), {"ok": True})
        send.assert_called_once_with("POST", "http://127.0.0.1:5000/api/example", json={"monitored": True}, timeout=(5, 170))


    @patch("mcp_server.requests.get")
    def test_arr_service_validation(self, get):
        with self.assertRaises(ToolError):
            mcp_server._arr_service("../settings")
        get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
