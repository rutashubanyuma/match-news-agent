# Match news agent

Runs in the cloud (GitHub Actions, free) twice a day (00:00 and 12:00 UTC), even when your Mac is off.

1. Pulls the next 7 days of fixtures from API-Football (10 leagues).
2. Adds this week's jackpot matches from `jackpots.json`.
3. Searches Google News RSS for injuries / absences / fatigue for each team.
4. Summarises the headlines with a free Groq model.
5. Saves `match_news.json` (committed to the repo). Your app reads that file.

## Setup

1. Create a GitHub repo and push this folder to it.
2. Get a free Groq key at https://console.groq.com (API Keys).
3. Repo > Settings > Secrets and variables > Actions > add two secrets:
   `API_FOOTBALL_KEY` and `GROQ_API_KEY`.
4. Actions tab > "Match news" > Run workflow to test it.
5. Your app fetches the file from
   `https://raw.githubusercontent.com/<you>/<repo>/main/match_news.json`
   (works without a login only if the repo is public; use a private repo
   plus a token if you prefer).

## Weekly jackpots

With a `SOCCER_APP_DEPLOY_KEY` secret (a read-only deploy key on the soccer-app repo, never expires)
the workflow fetches `data/jackpots.json` from the soccer-app itself, so nothing needs typing. Without the token it
falls back to the manual `jackpots.json` below.

### Manual list

Edit `jackpots.json` each week with the jackpot matches (home, away, and a
label). Team names are matched to API-Football fixtures; unmatched ones are
still searched and appear under an id starting `jp-`.

## Output shape

```json
{ "generated": "...", "matches": {
  "<fixture id>": { "home": "", "away": "", "league": "", "kickoff": "",
    "has_news": true, "summary": "...", "links": [{"title":"","url":"","source":""}] } } }
```

Matches with nothing relevant have `has_news: false`.

## Test locally (no keys needed)

    DRY_RUN=1 python3 agent.py

## Notes

- Summaries use headlines only, not full articles, so detail is limited.
- If the Groq model name stops working, set `GROQ_MODEL` to a current free model.
- Google News links are redirect links; they open the original article.
