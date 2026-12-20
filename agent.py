#!/usr/bin/env python3
"""Match news agent.

Fetches upcoming fixtures from API-Football, searches Google News (RSS) for
injury / absence / fatigue news on both teams, summarises the headlines with a
free Gemini model, and writes everything to match_news.json for your app.

Environment variables:
  API_FOOTBALL_KEY  (required)  your API-Football key
  GEMINI_API_KEY    (required)  free key from Google AI Studio
  GEMINI_MODEL      (optional)  default: gemini-2.0-flash
  DAYS_AHEAD        (optional)  default: 7
  DRY_RUN=1         (optional)  skip API-Football and Gemini; only test news search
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
GEMINI_MODEL = None  # chosen at start-up by pick_model()
gemini_failures = 0
REFRESH_HOURS = 6          # don't re-summarise a match more often than this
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


def add_jackpots(fixtures):
    """jackpots.json: [{"home": "...", "away": "...", "jackpot": "Sportpesa Mega"}]
    Matched to API fixtures by team name; otherwise added as stand-alone entries."""
    if not JACKPOT_FILE.exists():
        return fixtures
    items = json.loads(JACKPOT_FILE.read_text())
    by_teams = {(norm(f["home"]), norm(f["away"])): f for f in fixtures}
    for it in items:
        key = (norm(it["home"]), norm(it["away"]))
        match = by_teams.get(key)
        if match:
            match["jackpot"] = it.get("jackpot", "")
        else:
            fixtures.append({
                "id": f"jp-{key[0]}-{key[1]}",
                "league": it.get("league", "Jackpot"),
                "kickoff": it.get("kickoff"),
                "home": it["home"], "away": it["away"],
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


def pick_model(key):
    """Use GEMINI_MODEL if set, else the newest stable 'flash' model the key can use."""
    if os.environ.get("GEMINI_MODEL"):
        return os.environ["GEMINI_MODEL"]
    data = json.loads(http_get(
        f"https://generativelanguage.googleapis.com/v1beta/models?pageSize=200&key={key}"))
    found = []
    for m in data.get("models", []):
        name = m["name"].split("/", 1)[1]
        if "generateContent" not in m.get("supportedGenerationMethods", []):
            continue
        mt = re.fullmatch(r"gemini-(\d+(?:\.\d+)?)-flash(-lite)?", name)
        if mt:
            found.append((0 if mt.group(2) else 1, float(mt.group(1)), name))
    if not found:
        sys.exit("No usable Gemini flash model found for this key.")
    found.sort(reverse=True)  # prefer full flash over lite, newest version first
    print(f"Using Gemini model: {found[0][2]}")
    return found[0][2]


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
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{GEMINI_MODEL}:generateContent?key={key}")
    global gemini_failures
    body = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode()
    for attempt in range(4):
        try:
            req = urllib.request.Request(
                url, data=body, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as r:
                data = json.loads(r.read())
            return data["candidates"][0]["content"]["parts"][0]["text"].strip()
        except urllib.error.HTTPError as e:
            if e.code in (429, 503) and attempt < 3:
                time.sleep(20 * (attempt + 1))
                continue
            print(f"  Gemini error {e.code} for {match['home']} v {match['away']}",
                  file=sys.stderr)
            gemini_failures += 1
            if gemini_failures >= 5:
                sys.exit("Gemini keeps failing; stopping. Check the key / model.")
            return None
        except Exception as e:  # noqa: BLE001
            print(f"  Gemini failed: {e}", file=sys.stderr)
            return None


def main():
    dry = os.environ.get("DRY_RUN") == "1"
    api_key = os.environ.get("API_FOOTBALL_KEY", "")
    gem_key = os.environ.get("GEMINI_API_KEY", "")

    if dry:
        fixtures = [{"id": "demo", "league": "Premier League",
                     "kickoff": None, "home": "Arsenal", "away": "Chelsea"}]
    else:
        if not api_key or not gem_key:
            sys.exit("Set API_FOOTBALL_KEY and GEMINI_API_KEY.")
        global GEMINI_MODEL
        GEMINI_MODEL = pick_model(gem_key)
        fixtures = fetch_fixtures(api_key)
    fixtures = add_jackpots(fixtures)
    print(f"{len(fixtures)} matches to check")

    previous = {}
    if OUT_FILE.exists():
        previous = json.loads(OUT_FILE.read_text()).get("matches", {})

    now = datetime.now(timezone.utc)
    results = {}
    for m in fixtures:
        old = previous.get(m["id"])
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
            summary = summarise(m, hn, an, gem_key)
            time.sleep(4)  # stay under free-tier rate limits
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

    OUT_FILE.write_text(json.dumps(
        {"generated": now.isoformat(), "matches": results}, indent=2,
        ensure_ascii=False))
    print(f"Wrote {OUT_FILE.name} with {len(results)} matches")


if __name__ == "__main__":
    main()
