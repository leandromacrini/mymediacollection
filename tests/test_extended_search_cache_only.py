import unittest
from unittest.mock import patch

from api import extended_search_api as search


class CacheOnlyTest(unittest.TestCase):
    def test_mircrew_does_not_open_release_details(self):
        with patch.object(search, '_enrich_mircrew_details') as enrich:
            search._build_mircrew_response({'kind': 'tv', 'cache_only': True}, {}, [], [])
            enrich.assert_not_called()

    def test_ddu_does_not_open_release_details(self):
        with patch.object(search, '_enrich_ddu_details') as enrich:
            search._build_ddu_response({'kind': 'tv', 'cache_only': True}, {}, [], [], None)
            enrich.assert_not_called()

    def test_default_search_still_enriches(self):
        with patch.object(search, '_enrich_mircrew_details') as enrich:
            search._build_mircrew_response({'kind': 'tv'}, {}, [], [])
            enrich.assert_called_once()


if __name__ == '__main__':
    unittest.main()
