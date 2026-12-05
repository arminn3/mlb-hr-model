"""NFL data fetchers — thin cached wrappers over nfl_data_py (nflverse data).

Mirrors the MLB `statcast_cache` pattern: pull once from nflverse, cache to
`nfl_cache/` as parquet, reuse on subsequent runs. Self-contained — never
imports the MLB modules.

Library note: local dev is Python 3.9, where nflreadpy (3.10+, polars) can't
install, so we use nfl_data_py (pandas — same underlying nflverse data, and
consistent with the pandas-based MLB pipeline). The derived metrics live in the
spike/model, not the fetcher, so we can swap to nflreadpy later (e.g. on a 3.11
cron) without touching the analytics.

Availability caveat (nfl_data_py is in maintenance): its `player_stats` endpoint
(import_weekly_data / import_seasonal_data) 404s for recent seasons, but PBP,
schedules, snap_counts, and players all resolve — and PBP is rich enough to
derive the weekly/seasonal stats ourselves.
"""
from __future__ import annotations

from pathlib import Path

import pandas as pd
import nfl_data_py as nfl
import requests

CACHE_DIR = Path(__file__).resolve().parent.parent / "nfl_cache"
CACHE_DIR.mkdir(exist_ok=True)

# ESPN's team abbreviations differ from nflverse's for two franchises.
ESPN_TEAM_FIX = {"LAR": "LA", "WSH": "WAS"}


def _cached(key: str, loader) -> pd.DataFrame:
    """Return the cached parquet for `key`, or load + cache it."""
    fp = CACHE_DIR / f"{key}.parquet"
    if fp.exists():
        return pd.read_parquet(fp)
    df = loader()
    try:
        df.to_parquet(fp)
    except Exception as e:  # parquet write is best-effort; don't fail the pull
        print(f"[nfl_cache] warning: could not cache {key}: {e}")
    return df


def _daily_key(prefix: str, year: int) -> str:
    """A cache key that changes once a day. A season IN PROGRESS grows new
    games every week — caching it under a bare per-year key (no date) meant
    the very first pull (e.g. taken during preseason, truly empty) would
    silently serve forever, never picking up real games once the season
    started. Completed/historical seasons don't need this (they never
    change), but re-fetching them once a day too is a small, safe cost next
    to that failure mode — a fast nflverse pull beats a permanently-stale
    "no data yet" snapshot driving the live model all season."""
    import datetime
    return f"{prefix}_{year}_{datetime.date.today().isoformat()}"


def load_pbp(year: int) -> pd.DataFrame:
    """Play-by-play for one season (the primary source: RZ tendencies, TDs,
    per-player targets/carries/air-yards, defense-vs-position).

    include_participation=False: nfl_data_py's own participation-merge step
    tries to fetch nflverse's pbp_participation_{year}.parquet, which 404s
    for any week that hasn't finished post-game processing yet (i.e. the
    CURRENT in-progress season, every single run) — and some installs of
    nfl_data_py mishandle that 404 internally (a NameError instead of a
    clean skip), crashing the whole pull. We never use participation-only
    columns (offense/defense personnel, # pass rushers, etc.), so there's no
    reason to depend on this merge — or its failure mode — at all."""
    return _cached(_daily_key("pbp", year),
                   lambda: nfl.import_pbp_data([year], downcast=True, cache=False, include_participation=False))


def load_snap_counts(year: int) -> pd.DataFrame:
    """Weekly snap counts (offense_snaps / offense_pct) — for snap share."""
    return _cached(_daily_key("snaps", year), lambda: nfl.import_snap_counts([year]))


def _import_schedules_direct(year: int) -> pd.DataFrame:
    """Same data nfl_data_py's import_schedules() returns, fetched directly
    from nflverse's own GitHub-hosted CSV instead of through that function.

    nfl_data_py's import_schedules() has a hardcoded, unconfigurable URL
    (http://www.habitatring.com/games.csv) that started hard-404ing (after
    an http->https redirect) around Nov 28 — habitatring.com itself dropped
    the file. That's an external site 404, not a transient network blip, so
    it broke the daily cron on EVERY run for a week straight with no retry
    able to help. Bypass it entirely and pull the identical file (nflverse's
    own canonical source — nfl_data_py and nflreadr both source games.csv
    from this exact nflverse/nfldata repo) directly, so a single library
    function's broken hardcoded URL can't silently kill the whole model
    again."""
    url = "https://raw.githubusercontent.com/nflverse/nfldata/master/data/games.csv"
    df = pd.read_csv(url)
    return df[df["season"] == year]


def load_schedules(year: int) -> pd.DataFrame:
    """Game schedule: kickoff, roof/surface, spread/total (game environment)."""
    return _cached(_daily_key("sched", year), lambda: _import_schedules_direct(year))


def load_players() -> pd.DataFrame:
    """All-time player table — used to map gsis_id -> position for DvP."""
    return _cached("players", lambda: nfl.import_players())


def load_rosters(year: int) -> pd.DataFrame:
    """Season rosters (gsis_id -> current team) — used to remap players to their
    team for a season we don't have play-by-play for yet (e.g. Week 1 fallback)."""
    return _cached(_daily_key("rosters", year), lambda: nfl.import_seasonal_rosters([year]))


def load_depth_charts(year: int) -> pd.DataFrame:
    """Official team depth charts (numbered via pos_rank — WR1/WR2/…), scraped
    ~daily. Used as the role source during the prior-season-fallback period
    (preseason/Week 1, before real current-season usage exists) since it
    reflects the team's CURRENT plan — unlike reverse-engineering roles from a
    prior season's box score, which misranks anyone who missed time to injury.
    Cache key includes today's date so it refreshes daily instead of going stale."""
    return _cached(_daily_key("depth", year), lambda: nfl.import_depth_charts([year]))


def load_injuries(year: int) -> pd.DataFrame:
    """Official weekly injury report (report_status: Out/Doubtful/Questionable,
    plus practice participation) — one row per player per week, updated
    through the week as new reports come in (Wed practice -> Thu -> Fri ->
    final). Cache key includes today's date so a re-run mid-week (or on
    gameday) picks up the latest designation instead of the first snapshot
    seen that week."""
    return _cached(_daily_key("injuries", year), lambda: nfl.import_injuries([year]))


def load_live_scoreboard() -> list[dict]:
    """Real-time ESPN scoreboard for the CURRENT NFL week (one call covers
    every game in the week, whatever day it's checked). Used to catch the
    actual GAMEDAY-inactives list — released ~90 min before each kickoff —
    which the Wed-Fri practice-week injury report (`load_injuries`) can't
    see at all: a player can be "Questionable" all week and still be a
    healthy-scratch/inactive on gameday itself. Team abbreviations are
    normalized to nflverse convention (ESPN's "LAR"/"WSH" -> "LA"/"WAS").
    Best-effort: returns [] on any failure so a flaky/rate-limited live call
    never breaks the model run."""
    try:
        r = requests.get("https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard", timeout=10)
        r.raise_for_status()
        data = r.json()
    except Exception:
        return []
    out = []
    for ev in data.get("events", []):
        try:
            comp = ev["competitions"][0]
            state = comp["status"]["type"]["state"]  # "pre" / "in" / "post"
            teams = {c["homeAway"]: ESPN_TEAM_FIX.get(c["team"]["abbreviation"], c["team"]["abbreviation"])
                     for c in comp["competitors"]}
            out.append({"event_id": ev["id"], "home": teams.get("home"), "away": teams.get("away"), "state": state})
        except Exception:
            continue
    return out


def load_live_active_espn_ids(event_id: str) -> dict[str, set[str]]:
    """For one in-progress/final game: {team_abbr: {espn_athlete_id, ...}} of
    every player who recorded ANY offensive stat (passing/rushing/receiving)
    — the real, ground-truth evidence of who actually played, as opposed to
    who was merely active/dressed. Best-effort: {} on any failure."""
    out: dict[str, set[str]] = {}
    try:
        r = requests.get(
            f"https://site.api.espn.com/apis/site/v2/sports/football/nfl/summary?event={event_id}", timeout=10)
        r.raise_for_status()
        data = r.json()
        for team in data.get("boxscore", {}).get("players", []):
            abbr = ESPN_TEAM_FIX.get(team.get("team", {}).get("abbreviation"), team.get("team", {}).get("abbreviation"))
            ids: set[str] = set()
            for cat in team.get("statistics", []):
                if cat.get("name") not in ("passing", "rushing", "receiving"):
                    continue
                for ath in cat.get("athletes", []):
                    aid = ath.get("athlete", {}).get("id")
                    if aid:
                        ids.add(str(aid))
            if abbr:
                out[abbr] = ids
    except Exception:
        return {}
    return out
