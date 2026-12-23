from unittest.mock import patch

from search import search_literature_diverse


def _paper(key, language=None):
    return {
        "title": f"Paper {key}",
        "authors": ["Someone"],
        "year": 2024,
        "doi": f"10.1234/{key}",
        "abstract": "",
        "url": f"https://openalex.org/{key}",
        "language": language,
    }


def test_search_literature_diverse_mixes_native_and_international_results():
    international_results = [_paper("intl-1", "en"), _paper("intl-2", "en")]
    native_results = [_paper("native-1", "ja"), _paper("native-2", "ja")]

    def _fake_search(query, limit=5, language=None):
        return native_results[:limit] if language else international_results[:limit]

    with patch("search.search_literature", side_effect=_fake_search):
        results = search_literature_diverse("intl query", "native query", limit=4)

    languages = {paper["language"] for paper in results}
    assert len(results) == 4
    assert "ja" in languages
    assert "en" in languages


def test_search_literature_diverse_deduplicates_by_doi():
    shared = _paper("shared", "en")
    international_results = [shared, _paper("intl-2", "en")]
    native_results = [shared, _paper("native-2", "ja")]

    def _fake_search(query, limit=5, language=None):
        return native_results[:limit] if language else international_results[:limit]

    with patch("search.search_literature", side_effect=_fake_search):
        results = search_literature_diverse("intl query", "native query", limit=4)

    dois = [paper["doi"] for paper in results]
    assert len(dois) == len(set(dois))


def test_search_literature_diverse_backfills_from_international_when_native_empty():
    international_results = [_paper(f"intl-{i}", "en") for i in range(5)]

    def _fake_search(query, limit=5, language=None):
        if language:
            return []
        return international_results[:limit]

    with patch("search.search_literature", side_effect=_fake_search):
        results = search_literature_diverse("intl query", "native query", limit=4)

    assert len(results) == 4


def test_search_literature_diverse_without_native_query_uses_international_only():
    international_results = [_paper(f"intl-{i}", "en") for i in range(5)]

    def _fake_search(query, limit=5, language=None):
        assert language is None
        return international_results[:limit]

    with patch("search.search_literature", side_effect=_fake_search):
        results = search_literature_diverse("intl query", "", limit=3)

    assert len(results) == 3


class _FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self.ok = status_code < 400
        self.text = "{}"
        self._payload = payload or {"results": []}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError(f"HTTP {self.status_code}")


def test_search_literature_sends_api_key_when_configured():
    import search

    with patch.object(search, "API_KEY", "test-key"), \
         patch("search.requests.get", return_value=_FakeResponse()) as fake_get:
        search.search_literature("query", limit=1)

    assert fake_get.call_args.kwargs["params"]["api_key"] == "test-key"


def test_search_literature_omits_api_key_when_not_configured():
    import search

    with patch.object(search, "API_KEY", ""), \
         patch("search.requests.get", return_value=_FakeResponse()) as fake_get:
        search.search_literature("query", limit=1)

    assert "api_key" not in fake_get.call_args.kwargs["params"]


def test_search_literature_logs_and_raises_when_openalex_refuses(caplog):
    import pytest
    import search

    with patch.object(search, "API_KEY", ""), \
         patch("search.requests.get", return_value=_FakeResponse(status_code=429)):
        with pytest.raises(RuntimeError):
            search.search_literature("query", limit=1)

    assert "status=429" in caplog.text
