#!/usr/bin/env python3
"""Match news agent.

Fetches upcoming fixtures from API-Football, searches Google News (RSS) for
injury / absence / fatigue news on both teams, summarises the headlines with a
free Groq model, and writes everything to match_news.json for your app.

Environment variables:
  API_FOOTBALL_KEY  (required)  your API-Football key
  GROQ_API_KEY      (required)  free key from console.groq.com
  SOCCER_APP_TOKEN  (optional)  read-only GitHub token for the soccer-app repo (jackpot matches)
  GROQ_MODEL        (optional)  overrides the built-in model list
  DAYS_AHEAD        (optional)  default: 7
  DRY_RUN=1         (optional)  skip API-Football and Groq; only test news search
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).parent
OUT_FILE = ROOT / "match_news.json"
JACKPOT_FILE = ROOT / "jackpots.json"

# API-Football league ids
LEAGUES = {
    39: "Premier League", 40: "Championship",
    61: "Ligue 1", 62: "Ligue 2",
    140: "La Liga", 141: "Segunda Division",
    78: "Bundesliga", 79: "2. Bundesliga",
    135: "Serie A", 136: "Serie B",
}

API_FOOTBALL = "https://v3.football.api-sports.io"
DAYS_AHEAD = int(os.environ.get("DAYS_AHEAD", "7"))
REFRESH_HOURS = float(os.environ.get("REFRESH_HOURS", "6"))   # don't re-summarise a match more often than this
MAX_HEADLINES = 8          # per team
UA = {"User-Agent": "Mozilla/5.0 (match-news-agent)"}


def http_get(url, headers=None, timeout=30):
    req = urllib.request.Request(url, headers={**UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def season_for(today):
    return today.year if today.month >= 7 else today.year - 1


def fetch_fixtures(key):
    today = datetime.now(timezone.utc).date()
    start, end = today, today + timedelta(days=DAYS_AHEAD)
    fixtures = []
    for lid, lname in LEAGUES.items():
        q = urllib.parse.urlencode({
            "league": lid, "season": season_for(today),
            "from": start.isoformat(), "to": end.isoformat(),
        })
        data = json.loads(http_get(f"{API_FOOTBALL}/fixtures?{q}",
                                   {"x-apisports-key": key}))
        for f in data.get("response", []):
            fixtures.append({
                "id": str(f["fixture"]["id"]),
                "league": lname,
                "kickoff": f["fixture"]["date"],
                "home": f["teams"]["home"]["name"],
                "away": f["teams"]["away"]["name"],
            })
    return fixtures


def norm(name):
    return re.sub(r"[^a-z0-9]", "", name.lower())


def load_app_jackpots(token):
    """Read the soccer-app's current jackpots (data/jackpots.json in its private repo)."""
    url = ("https://api.github.com/repos/rutashubanyuma/soccer-app/contents/"
           "data/jackpots.json")
    raw = http_get(url, {"Authorization": f"Bearer {token}",
                         "Accept": "application/vnd.github.raw"})
    items = []
    for jp in json.loads(raw).get("jackpots", []):
        for m in jp.get("matches", []):
            items.append({"fixture_id": m.get("fixture_id"), "home": m["home"],
                          "away": m["away"], "kickoff": m.get("kickoff_utc"),
                          "league": m.get("competition") or "Jackpot",
                          "jackpot": jp.get("name", "")})
    return items


def add_jackpots(fixtures, token=""):
    """Jackpot matches come from the soccer-app (needs SOCCER_APP_TOKEN) or, if that is
    missing or fails, from jackpots.json: [{"home": "...", "away": "...", "jackpot": "..."}].
    Matches are linked to API-Football fixtures by fixture id, else by team names."""
    items = None
    if token:
        try:
            items = load_app_jackpots(token)
            print(f"{len(items)} jackpot matches read from the soccer-app")
        except Exception as e:  # noqa: BLE001
            print(f"  could not read soccer-app jackpots ({e}); using jackpots.json",
                  file=sys.stderr)
    if items is None:
        if not JACKPOT_FILE.exists():
            return fixtures
        items = json.loads(JACKPOT_FILE.read_text())
    cutoff = datetime.now(timezone.utc) - timedelta(days=2)
    by_id = {f["id"]: f for f in fixtures}
    by_teams = {(norm(f["home"]), norm(f["away"])): f for f in fixtures}
    for it in items:
        ko = it.get("kickoff")
        if ko:
            try:
                if datetime.fromisoformat(ko) < cutoff:
                    continue   # long over: nothing to report
            except ValueError:
                pass
        key = (norm(it["home"]), norm(it["away"]))
        match = (by_id.get(str(it["fixture_id"])) if it.get("fixture_id") else None) \
            or by_teams.get(key)
        if match:
            match["jackpot"] = it.get("jackpot", "")
        else:
            fid = str(it["fixture_id"]) if it.get("fixture_id") else f"jp-{key[0]}-{key[1]}"
            fixtures.append({
                "id": fid, "league": it.get("league", "Jackpot"),
                "kickoff": ko, "home": it["home"], "away": it["away"],
                "jackpot": it.get("jackpot", ""),
            })
    return fixtures


def news_for(team):
    q = f'"{team}" (injury OR injured OR suspended OR absent OR fatigue OR "team news")'
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
        {"q": q + " when:7d", "hl": "en-GB", "gl": "GB", "ceid": "GB:en"})
    root = ET.fromstring(http_get(url))
    out = []
    for item in root.iter("item"):
        src = item.find("source")
        out.append({
            "title": (item.findtext("title") or "").strip(),
            "link": (item.findtext("link") or "").strip(),
            "source": (src.text if src is not None else "").strip(),
            "published": (item.findtext("pubDate") or "").strip(),
        })
        if len(out) >= MAX_HEADLINES:
            break
    return out


class StopAI(Exception):
    """Raised when the AI service can no longer be used this run (bad key, limits used up)."""


GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODELS = []   # filled in at start-up by pick_models()


def pick_models(key):
    """GROQ_MODEL if set; else ask Groq which chat models this key can use: the biggest
    first (best summaries), then the smallest (usually the largest free daily allowance)."""
    if os.environ.get("GROQ_MODEL"):
        return [os.environ["GROQ_MODEL"]]
    data = json.loads(http_get("https://api.groq.com/openai/v1/models",
                               {"Authorization": f"Bearer {key}"}))
    skip = ("whisper", "tts", "guard", "orpheus", "embed", "playai", "safeguard", "compound", "allam")
    found = []
    for m in data.get("data", []):
        mid = m.get("id", "")
        if m.get("active") is False or any(k in mid.lower() for k in skip):
            continue
        sz = re.search(r"(\d+(?:\.\d+)?)b", mid.lower())
        found.append((float(sz.group(1)) if sz else 0.0, mid))
    print("Groq models available:", ", ".join(i for _, i in sorted(found, reverse=True)))
    sized = sorted((f for f in found if f[0] > 0), reverse=True)
    if not sized:
        sys.exit("No usable Groq chat model found for this key.")
    ids = [sized[0][1]] + ([sized[-1][1]] if sized[-1][1] != sized[0][1] else [])
    print("Using Groq models:", ", ".join(ids))
    return ids


_dead_models = set()
_failures = 0


def groq_chat(prompt, key):
    """One chat request, trying each model in turn. Returns text, or None for one bad match."""
    global _failures
    for model in GROQ_MODELS:
        if model in _dead_models:
            continue
        payload = {
            "model": model, "temperature": 0.2, "max_tokens": 2000,   # room for hidden reasoning
            "messages": [{"role": "user", "content": prompt}],
        }
        if "gpt-oss" in model:
            payload["reasoning_effort"] = "low"
        body = json.dumps(payload).encode()
        for attempt in range(3):
            req = urllib.request.Request(GROQ_URL, data=body, headers={
                **UA, "Content-Type": "application/json",
                "Authorization": f"Bearer {key}"})
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    data = json.loads(r.read())
                text = (data["choices"][0]["message"].get("content") or "").strip()
                text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
                if not text:   # reasoning used the whole budget: never store an empty summary
                    print(f"  {model}: empty answer", file=sys.stderr)
                    break
                _failures = 0
                return text
            except urllib.error.HTTPError as e:
                msg = e.read().decode("utf-8", "replace")[:300]
                if e.code in (401, 403):
                    raise StopAI(f"Groq rejected the key ({e.code}): {msg}")
                if e.code == 429:
                    if "per day" in msg.lower() or "TPD" in msg or "RPD" in msg:
                        print(f"  {model}: daily limit reached, trying next model",
                              file=sys.stderr)
                        _dead_models.add(model)
                        break
                    wait = float(e.headers.get("retry-after", 20) or 20)
                    time.sleep(min(wait, 60) + 1)
                    continue
                if e.code in (400, 404):
                    print(f"  {model}: unavailable ({e.code}: {msg[:120]}), trying next model",
                          file=sys.stderr)
                    _dead_models.add(model)
                    break
                if attempt < 2:
                    time.sleep(5)
                    continue
                print(f"  Groq error {e.code}: {msg}", file=sys.stderr)
                break
            except Exception as e:  # noqa: BLE001
                print(f"  Groq failed: {e}", file=sys.stderr)
                break
        else:
            continue
    if all(m in _dead_models for m in GROQ_MODELS):
        raise StopAI("All Groq models are unavailable or out of free allowance.")
    _failures += 1
    if _failures >= 5:
        raise StopAI("Groq keeps failing; stopping early.")
    return None


def summarise(match, home_news, away_news, key):
    def block(team, items):
        lines = [f"- {n['title']} ({n['source']}, {n['published']})" for n in items]
        return f"{team}:\n" + ("\n".join(lines) if lines else "- (no headlines)")

    prompt = (
        f"Match: {match['home']} vs {match['away']} ({match['league']}).\n"
        "Using ONLY the headlines below, write a short summary (max 80 words) of "
        "injuries, suspensions/absences and fatigue (e.g. fixture congestion, "
        "travel) for each team. Do not invent players or facts. Only mention a "
        "team if the headlines give specific information about it; if a team has "
        "none, leave it out entirely and never write that nothing was found. "
        "If neither team has anything relevant, reply exactly: NO_NEWS\n\n"
        f"{block(match['home'], home_news)}\n\n{block(match['away'], away_news)}"
    )
    return groq_chat(prompt, key)


def main():
    dry = os.environ.get("DRY_RUN") == "1"
    api_key = os.environ.get("API_FOOTBALL_KEY", "")
    gem_key = os.environ.get("GROQ_API_KEY", "")

    if dry:
        fixtures = [{"id": "demo", "league": "Premier League",
                     "kickoff": None, "home": "Arsenal", "away": "Chelsea"}]
    else:
        if not api_key or not gem_key:
            sys.exit("Set API_FOOTBALL_KEY and GROQ_API_KEY.")
        GROQ_MODELS.extend(pick_models(gem_key))
        fixtures = fetch_fixtures(api_key)
    fixtures = add_jackpots(fixtures, os.environ.get("SOCCER_APP_TOKEN", ""))
    print(f"{len(fixtures)} matches to check")

    previous = {}
    if OUT_FILE.exists():
        previous = json.loads(OUT_FILE.read_text()).get("matches", {})

    now = datetime.now(timezone.utc)
    results = {}
    for m in fixtures:
        old = previous.get(m["id"])
        if old and old.get("has_news") and not (old.get("summary") or "").strip():
            old = None   # an empty summary from an earlier run is never reused
        if old and old.get("updated"):
            age = now - datetime.fromisoformat(old["updated"])
            if age < timedelta(hours=REFRESH_HOURS):
                results[m["id"]] = old
                continue
        print(f"{m['home']} vs {m['away']}")
        try:
            hn, an = news_for(m["home"]), news_for(m["away"])
        except Exception as e:  # noqa: BLE001
            print(f"  news search failed: {e}", file=sys.stderr)
            if old:
                results[m["id"]] = old
            continue
        links = hn + an
        if dry:
            print(f"  {len(hn)} + {len(an)} headlines")
            for n in links[:3]:
                print("   -", n["title"])
            summary = "(dry run)"
        else:
            try:
                summary = summarise(m, hn, an, gem_key)
            except StopAI as e:
                print(f"Stopping AI step: {e}", file=sys.stderr)
                for rest in fixtures[fixtures.index(m):]:
                    if rest["id"] in previous and rest["id"] not in results:
                        results[rest["id"]] = previous[rest["id"]]
                break
            time.sleep(2.5)  # stay under the free per-minute limit
            if summary is None:
                if old:
                    results[m["id"]] = old
                continue
        has_news = bool(links) and summary != "NO_NEWS"
        results[m["id"]] = {
            **m,
            "has_news": has_news,
            "summary": summary if has_news else None,
            "links": [{"title": n["title"], "url": n["link"], "source": n["source"]}
                      for n in links] if has_news else [],
            "updated": now.isoformat(),
        }

    keep_after = now - timedelta(days=7)   # matches that dropped out of the window stay for a week
    for mid, old in previous.items():
        ko = old.get("kickoff")
        if mid not in results and ko and (old.get("summary") or old.get("has_news") is False):
            try:
                if datetime.fromisoformat(ko) > keep_after:
                    results[mid] = old
            except ValueError:
                pass

    OUT_FILE.write_text(json.dumps(
        {"generated": now.isoformat(), "matches": results}, indent=2,
        ensure_ascii=False))
    print(f"Wrote {OUT_FILE.name} with {len(results)} matches")


if __name__ == "__main__":
    main()
