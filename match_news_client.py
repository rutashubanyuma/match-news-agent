"""Read match news produced by the agent. Copy this file into your app.

    from match_news_client import MatchNews
    news = MatchNews()                 # downloads the file, caches it 10 minutes
    item = news.for_fixture(1234567)   # API-Football fixture id (int or str)
    if item:
        print(item["summary"])
        for link in item["links"]:
            print(link["title"], link["url"])
"""
import json
import time
import urllib.request

URL = ("https://raw.githubusercontent.com/rutashubanyuma/match-news-agent/"
       "main/match_news.json")
CACHE_SECONDS = 600


class MatchNews:
    def __init__(self, url=URL):
        self.url = url
        self._data = {}
        self._fetched = 0.0
        self.generated = None

    def _load(self):
        if time.time() - self._fetched < CACHE_SECONDS and self._data:
            return
        try:
            req = urllib.request.Request(
                self.url, headers={"User-Agent": "match-news-client"})
            with urllib.request.urlopen(req, timeout=20) as r:
                payload = json.loads(r.read())
            self._data = payload.get("matches", {})
            self.generated = payload.get("generated")
            self._fetched = time.time()
        except Exception:
            # Keep showing the last good copy if GitHub is unreachable.
            self._fetched = time.time() - CACHE_SECONDS + 60

    def for_fixture(self, fixture_id):
        """Return the news entry only when there is real news, else None."""
        self._load()
        item = self._data.get(str(fixture_id))
        return item if item and item.get("has_news") else None

    def for_jackpot(self, home, away):
        """Look up a jackpot match that is not in the 10 tracked leagues."""
        self._load()
        norm = lambda s: "".join(c for c in s.lower() if c.isalnum())
        item = self._data.get(f"jp-{norm(home)}-{norm(away)}")
        return item if item and item.get("has_news") else None
