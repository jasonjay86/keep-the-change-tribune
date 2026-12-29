"""
power_rankings.py — compute Composite Power Score and Matchup of the Week.

Formula (per config.json weights):
  PowerScore = w_win * W%
             + w_pf  * (PFpg / league_avg_PFpg)
             + w_sos * SoS_factor
             + w_ap  * AllPlayW%

Components:
  W%       = current win rate
  PFpg     = points scored per game played
  SoS      = average PFpg of opponents faced, scaled by league average
  AllPlay% = record if every team played every other team every week

Final PowerScore is normalized so #1 = 100 and last = 40, keeping the spread
readable. Inputs and intermediate stats are exposed for the LLM commentary.

Usage: python power_rankings.py [--in data.json] [--out rankings.json]
"""
import argparse
import json
import math
from collections import defaultdict
from pathlib import Path

from playoff_mode import build_playoff, is_playoff_week, season_is_over

def load_generic_names(repo_root: Path) -> dict[str, str]:
    """
    Load commissioner-provided generic team names from league_context.json.
    Returns {display_name: generic_team_name}. Falls back to {} if the file
    is missing or malformed — empty team names then fall back to display_name.
    """
    ctx_path = repo_root / "league_context.json"
    if not ctx_path.exists():
        return {}
    try:
        ctx = json.loads(ctx_path.read_text())
        return {
            handle: info.get("generic_team_name")
            for handle, info in (ctx.get("members") or {}).items()
            if info.get("generic_team_name")
        }
    except Exception:
        return {}


def build_user_map(users, generic_names: dict[str, str] | None = None):
    """Returns dict[user_id] -> {display_name, team_name, avatar}.

    If team_name is empty and we have a generic name from the commissioner,
    use the generic. Otherwise leave it blank and the template will show
    the display_name as the team label.
    """
    generic_names = generic_names or {}
    return {
        u["user_id"]: {
            "display_name": u.get("display_name") or u.get("username") or "Unknown",
            "team_name":    (u.get("metadata") or {}).get("team_name")
                            or generic_names.get(u.get("display_name") or "", "")
                            or "",
            "avatar":       u.get("avatar"),
        }
        for u in users
    }

def roster_stats(roster, user_map):
    """Extract normalized fields from a Sleeper roster object."""
    s = roster.get("settings") or {}
    # Sleeper stores PF as fpts (whole points *1000) + fpts_decimal
    fpts = (s.get("fpts") or 0) + ((s.get("fpts_decimal") or 0) / 1000.0)
    fpa  = (s.get("fpts_against") or 0) + ((s.get("fpts_against_decimal") or 0) / 1000.0)
    wins   = s.get("wins", 0)
    losses = s.get("losses", 0)
    ties   = s.get("ties", 0)
    games  = wins + losses + ties
    return {
        "roster_id":     roster["roster_id"],
        "owner_id":      roster.get("owner_id"),
        "owner":         user_map.get(roster.get("owner_id"), {}),
        "wins":          wins,
        "losses":        losses,
        "ties":          ties,
        "games":         games,
        "points_for":    fpts,
        "points_against": fpa,
        "win_pct":       (wins + 0.5 * ties) / games if games else 0.0,
        "pf_per_game":   fpts / games if games else 0.0,
    }

def all_play_win_pct(my_roster_id, all_matchups, pf_per_game_by_team, league_avg_pf):
    """
    Approximate AllPlay% by counting, for every past week, how many teams each
    roster would have beaten and lost to under median scoring.
    Sleeper's /matchups endpoint gives each roster's points_for for that week;
    AllPlay wins = weeks you scored above the median of all teams.
    """
    weeks_seen = defaultdict(dict)  # weeks_seen[week][roster_id] = points
    for wk in sorted(all_matchups.keys()):
        for entry in all_matchups[wk]:
            weeks_seen[wk][entry["roster_id"]] = entry.get("points") or 0

    wins = 0
    total_matchups = 0
    for wk, scores in weeks_seen.items():
        if my_roster_id not in scores:
            continue
        my_score = scores[my_roster_id]
        others = [v for k, v in scores.items() if k != my_roster_id]
        if not others:
            continue
        median = sorted(others)[len(others) // 2]
        # beat each team above median, lose to each below, split ties at median
        for opp_score in others:
            total_matchups += 1
            if my_score > opp_score:
                wins += 1
            elif my_score == opp_score:
                wins += 0.5
    return (wins / total_matchups) if total_matchups else 0.0

def collect_all_matchups(league_id, regular_weeks: int | None = None):
    """Fetch every week of matchups for SoS + AllPlay. Cheap read on public API.

    ``regular_weeks`` caps the walk at the last REGULAR-season week. The power
    formula is a regular-season measure, and once the bracket opens Sleeper
    still returns a four-team slate for the playoff week — counting a week of
    zeros for four teams would quietly skew every all-play figure, including
    the snapshot frozen on the first playoff run.
    """
    import urllib.request
    base = "https://api.sleeper.app/v1"
    all_wk = {}
    for wk in range(1, 19):  # regular season cap; playoffs loop separately if needed
        if regular_weeks and wk > regular_weeks:
            break
        try:
            with urllib.request.urlopen(f"{base}/league/{league_id}/matchups/{wk}", timeout=15) as r:
                data = json.loads(r.read())
        except Exception:
            break
        if not data:
            break
        all_wk[wk] = data
    return all_wk

def strength_of_schedule(my_roster_id, all_matchups, pf_per_game_by_team, league_avg_pf):
    """
    SoS_factor = average PFpg of opponents faced, divided by league_avg_PFpg.
    Above 1.0 = tougher schedule; below 1.0 = softer.
    """
    opps_pf = []
    for wk, entries in all_matchups.items():
        # Find this roster's matchup_id, then the opposing roster
        my_entry = next((e for e in entries if e["roster_id"] == my_roster_id), None)
        if not my_entry:
            continue
        matchup_id = my_entry.get("matchup_id")
        if matchup_id is None:
            continue
        opp_entry = next(
            (e for e in entries if e["roster_id"] != my_roster_id and e.get("matchup_id") == matchup_id),
            None,
        )
        if not opp_entry:
            continue
        opp_rid = opp_entry["roster_id"]
        if opp_rid in pf_per_game_by_team and pf_per_game_by_team[opp_rid] > 0:
            opps_pf.append(pf_per_game_by_team[opp_rid])
    if not opps_pf:
        return 1.0
    return (sum(opps_pf) / len(opps_pf)) / league_avg_pf if league_avg_pf else 1.0

def pick_key_players(roster: dict, matchups_for_week: list, players_index: dict,
                      n: int = 2, starter_projections: dict[str, float] | None = None) -> list[dict]:
    """
    Choose the top N players from a roster to highlight.

    Strategy:
    - If the current week has produced non-zero scoring data (i.e. the
      games have been played and players actually have points), pick the
      top N starters by current-week fantasy points. This is "the guys
      who decided the week" — exactly what Madden would name.
    - Otherwise (pre-game week, or live in-progress with all zeros),
      pick the top N starters by PROJECTED points (not lineup order).
      Sleeper orders starters by position (QB, RB, WR, TE, K, DEF), so
      a naive "first N" returns QB+RB1 regardless of who's actually
      projected to score — leading to commentary that names the wrong
      stars. Projected points come from `starter_projections` (a dict
      {player_id: projected_points} produced by fetch_sleeper's
      starter_projected_points()).
    - Always resolve player_id -> name/position/team via players_index.

    Returns list of {name, position, team, points} dicts.
    """
    starters = roster.get("starters") or []
    starter_scores: dict[str, float] = {}

    if matchups_for_week:
        for entry in matchups_for_week:
            if entry.get("roster_id") == roster.get("roster_id"):
                starter_scores = {
                    pid: float(pts)
                    for pid, pts in (entry.get("players_points") or {}).items()
                    if pid in starters
                }
                break

    # Decide which strategy to use. The "has the week tipped off?" check
    # is: are there any non-zero scores? An all-zeros players_points dict
    # means week hasn't been played yet (or it's an in-progress 0-0).
    has_live_scoring = any(v > 0 for v in starter_scores.values())

    if has_live_scoring:
        # Sort by points descending, take top N. Break ties deterministically
        # by roster slot order so the same team always surfaces the same
        # players week-to-week when everyone is tied.
        indexed = sorted(
            enumerate(starters),
            key=lambda ix: (-starter_scores.get(ix[1], 0.0), ix[0]),
        )
        top_ids = [pid for _, pid in indexed[:n]]
    elif starter_projections:
        # Pre-game week — rank by PROJECTED points, not lineup order.
        # This surfaces the actual top-projected players (e.g., a hot
        # WR3 over a mediocre QB1) instead of always QB+RB1. Players
        # Sleeper has flagged out are not "players to watch".
        pool = [pid for pid in starters
                if (players_index.get(pid) or {}).get("injury") not in ("Out", "IR", "PUP", "Sus")
                and (starter_projections.get(pid) or 0) > 0]
        if not pool:
            pool = list(starters)
        indexed = sorted(
            enumerate(pool),
            key=lambda ix: (-starter_projections.get(ix[1], 0.0), ix[0]),
        )
        top_ids = [pid for _, pid in indexed[:n]]
    else:
        # No projections available (off-season or API outage) — fall back
        # to lineup order, which puts QB and RB1 first.
        top_ids = starters[:n]

    out = []
    for pid in top_ids:
        info = players_index.get(pid)
        if not info:
            continue
        out.append({
            "name":      info["name"],
            "position":  info["position"],
            "team":      info["team"],
            "points":    round(starter_scores.get(pid, 0.0)
                               or (starter_projections or {}).get(pid, 0.0), 1),
            "years_exp": info.get("years_exp"),  # 0 = rookie, 1+ = experienced; None = unknown
            "age":       info.get("age"),
        })
    return out


def _build_last_week_results(last_week: int | None,
                              last_week_matchups: list | None,
                              raw_by_id: dict) -> dict | None:
    """
    Build a last-week recap payload from completed matchups.

    Used by the LLM commentary to recap PRIOR week's action in the lede
    (top of the page) and surface interesting stats in the by-the-numbers
    boxes (bottom). Computed from the previous-week matchups that
    fetch_sleeper.py pulled alongside the current week.

    Returns None when:
      - last_week_matchups is empty/missing (week 1, off-season, fetch
        failure)
      - all matchup points are 0 (games not yet played — leave the
        commentary stub to deal with it gracefully)

    Returns a dict:
      {
        "week": int,
        "results": [
          {"winner": "Team Name", "winner_points": float, "loser": "Team Name",
           "loser_points": float, "margin": float, "winner_rank": int,
           "loser_rank": int, "was_upset": bool}
        ],
        "top_scorer": {"team": str, "points": float, "rank": int},
        "biggest_blowout": {"winner": str, "loser": str, "margin": float},
        "closest_game":   {"winner": str, "loser": str, "margin": float},
        "biggest_upset":  {"winner": str, "loser": str, "winner_rank": int,
                           "loser_rank": int} | None,
      }
    """
    if not last_week_matchups or last_week is None:
        return None

    # Only consider matchups with actual scoring data. Sleeper's `points`
    # field is 0.0 for upcoming games; for past weeks it's populated.
    scored = [m for m in last_week_matchups
              if isinstance(m.get("points"), (int, float)) and m.get("points") > 0]
    if not scored:
        return None

    # Group by matchup_id so we can pair winners vs losers.
    by_mid = defaultdict(list)
    for m in scored:
        mid = m.get("matchup_id")
        if mid is not None:
            by_mid[mid].append(m)

    results = []
    ties = []
    for mid, sides in by_mid.items():
        if len(sides) != 2:
            continue
        a, b = sides
        pa = float(a.get("points") or 0)
        pb = float(b.get("points") or 0)

        def _team_label(rid):
            row = raw_by_id.get(rid) or {}
            o = row.get("owner") or {}
            return o.get("team_name") or o.get("display_name") or f"roster {rid}"

        # Ties are a real game outcome, not a non-event. A 120.88-120.88
        # draw between the #1 and #12 teams is one of the most notable
        # results of the week, and dropping it made both teams vanish
        # from the recap entirely (neither winner nor loser).
        # 2026-10-27: KTC Week 7 — Injured Reserve (#1) vs Vitamin J (#12),
        # both 120.88. The standings confirm it: those are the ONLY two
        # teams in the league with a tie on their record.
        if pa == pb:
            tie_a_rank = (raw_by_id.get(a.get("roster_id")) or {}).get("rank")
            tie_b_rank = (raw_by_id.get(b.get("roster_id")) or {}).get("rank")
            ties.append({
                "team_a": _team_label(a.get("roster_id")),
                "team_b": _team_label(b.get("roster_id")),
                "points": round(pa, 1),
                "team_a_rank": tie_a_rank,
                "team_b_rank": tie_b_rank,
            })
            continue

        if pa > pb:
            winner_m, loser_m = a, b
            winner_pts, loser_pts = pa, pb
        else:
            winner_m, loser_m = b, a
            winner_pts, loser_pts = pb, pa
        margin = round(winner_pts - loser_pts, 2)

        winner_team = _team_label(winner_m.get("roster_id"))
        loser_team  = _team_label(loser_m.get("roster_id"))
        winner_rank = (raw_by_id.get(winner_m.get("roster_id")) or {}).get("rank")
        loser_rank  = (raw_by_id.get(loser_m.get("roster_id"))  or {}).get("rank")
        # Upset: lower-ranked beat higher-ranked (rank #1 is highest)
        was_upset = (isinstance(winner_rank, int)
                     and isinstance(loser_rank, int)
                     and winner_rank > loser_rank)
        results.append({
            "winner": winner_team,
            "winner_points": round(winner_pts, 1),
            "loser": loser_team,
            "loser_points": round(loser_pts, 1),
            "margin": margin,
            "winner_rank": winner_rank,
            "loser_rank": loser_rank,
            "was_upset": was_upset,
        })

    if not results and not ties:
        return None

    # Top scorer of the week (regardless of W/L)
    top = max(scored, key=lambda m: float(m.get("points") or 0))
    top_row = raw_by_id.get(top.get("roster_id")) or {}
    top_o = top_row.get("owner") or {}
    top_team = top_o.get("team_name") or top_o.get("display_name") or "?"
    top_pts = float(top.get("points") or 0)

    # A week where every game was tied has no blowout/closest/upsert.
    # Guard the min/max against an empty results list.
    biggest_blowout = max(results, key=lambda r: r["margin"]) if results else None
    closest_game   = min(results, key=lambda r: r["margin"]) if results else None

    upsets = [r for r in results if r["was_upset"]]
    # Largest upsets = biggest margin among upsets; ties broken by rank gap
    biggest_upset = None
    if upsets:
        biggest_upset = max(
            upsets,
            key=lambda r: (r["margin"], r["winner_rank"] - r["loser_rank"]),
        )

    return {
        "week": last_week,
        "results": results,
        # Ties are surfaced separately — they have no winner/loser, so
        # folding them into `results` would misreport the outcome.
        "ties": ties,
        "top_scorer": {
            "team": top_team,
            "points": round(top_pts, 1),
            "rank": top_row.get("rank"),
        },
        "biggest_blowout": (
            {
                "winner": biggest_blowout["winner"],
                "loser":  biggest_blowout["loser"],
                "margin": biggest_blowout["margin"],
            }
            if biggest_blowout else None
        ),
        "closest_game": (
            {
                "winner": closest_game["winner"],
                "loser":  closest_game["loser"],
                "margin": closest_game["margin"],
            }
            if closest_game else None
        ),
        "biggest_upset": (
            {
                "winner":      biggest_upset["winner"],
                "loser":       biggest_upset["loser"],
                "winner_rank": biggest_upset["winner_rank"],
                "loser_rank":  biggest_upset["loser_rank"],
            }
            if biggest_upset else None
        ),
    }


def compute_rankings(bundle: dict, weights: dict, all_matchups: dict | None = None,
                     generic_names: dict | None = None) -> dict:
    users   = bundle["users"]
    rosters = bundle["rosters"]
    league_id = bundle["league"]["league_id"]
    players_index = bundle.get("players_index") or {}
    current_matchups = bundle.get("matchups") or []

    user_map = build_user_map(users, generic_names=generic_names)
    enriched = [roster_stats(r, user_map) for r in rosters]
    raw_by_id = {r["roster_id"]: r for r in rosters}

    played = [r for r in enriched if r["games"] > 0]
    if not played:
        # Season hasn't started — return the table with zeroed scores so the
        # LLM can still produce an "Opening Day" edition. Compute a schedule
        # preview by alphabetical pair-fallback since there's nothing to rank
        # by yet.
        schedule_pairs = defaultdict(set)
        for m in (bundle.get("matchups") or []):
            if m.get("matchup_id") is None:
                continue
            schedule_pairs[m["matchup_id"]].add(m["roster_id"])
        preview_motw = None
        if schedule_pairs and enriched:
            first_pair = next(iter(schedule_pairs.values()))
            rids = sorted(first_pair)
            a = next((r for r in enriched if r["roster_id"] == rids[0]), None)
            b = next((r for r in enriched if r["roster_id"] == rids[1]), None)
            if a and b:
                # Build a synthetic motw tuple so _build_motw can attach the
                # projected spread from data.json.
                synthetic_motw = (a, b)
                # _build_motw expects ranked rows with 'rank', 'power_score', 'record' set.
                # The early-return path hasn't run normalization yet, so fill in zeros
                # and reset them back after the helper runs.
                a_for_helper = {**a, "rank": 0, "power_score": 50.0, "wins": 0, "losses": 0, "ties": 0}
                b_for_helper = {**b, "rank": 0, "power_score": 50.0, "wins": 0, "losses": 0, "ties": 0}
                preview_motw = _build_motw(
                    (a_for_helper, b_for_helper), "preview", bundle.get("matchups") or [],
                    raw_by_id, raw_by_id, players_index, current_matchups,
                )
                # Override ranks to 0 (no real season stats yet) but keep projected spread
                preview_motw["team_a"]["rank"] = 0
                preview_motw["team_b"]["rank"] = 0
        return {
            "league": bundle["league"]["name"],
            "week":   bundle["nfl_state"].get("week"),
            "season": bundle["league"]["season"],
            "season_type": bundle["nfl_state"].get("season_type"),
            "rankings": [
                {**r,
                 "pf_per_game": 0,
                 "sos_factor": 1.0,
                 "all_play_pct": 0.5,
                 "raw_score": 0.0,
                 "power_score": 50.0,
                 "rank": i + 1}
                for i, r in enumerate(enriched)
            ],
            "matchup_of_week": preview_motw,
            # Preseason/early-return path: last-week recap is empty
            # (no games have been played at all yet).
            "last_week_results": None,
        }

    pf_per_game_by_team = {r["roster_id"]: r["pf_per_game"] for r in enriched}
    league_avg_pf = sum(pf_per_game_by_team.values()) / len(pf_per_game_by_team)

    if all_matchups is None:
        # Stop at the final regular-season week — see collect_all_matchups.
        _lset = bundle.get("league", {}).get("settings") or {}
        _reg = int(_lset.get("playoff_week_start") or 0) - 1 or None
        all_matchups = collect_all_matchups(league_id, regular_weeks=_reg)

    for r in enriched:
        r["sos_factor"]   = strength_of_schedule(r["roster_id"], all_matchups, pf_per_game_by_team, league_avg_pf)
        r["all_play_pct"] = all_play_win_pct(r["roster_id"], all_matchups, pf_per_game_by_team, league_avg_pf)

    # Raw composite
    for r in enriched:
        pf_norm = (r["pf_per_game"] / league_avg_pf) if league_avg_pf else 1.0
        r["raw_score"] = (
            weights["win_pct"]            * r["win_pct"]
          + weights["pf_per_game"]        * pf_norm
          + weights["strength_of_schedule"] * r["sos_factor"]
          + weights["all_play_win_pct"]   * r["all_play_pct"]
        )

    ranked = sorted(enriched, key=lambda x: x["raw_score"], reverse=True)

    # Normalize: #1 = 100, last = 40
    top = ranked[0]["raw_score"]
    bot = ranked[-1]["raw_score"]
    spread = top - bot if top != bot else 1.0
    for i, r in enumerate(ranked):
        r["power_score"] = 100 - ((top - r["raw_score"]) / spread) * 60  # 100 → 40
        r["rank"] = i + 1

    # Matchup of the Week: top-2 if they play each other this week; else
    # top-ranked team vs. highest-ranked available opponent
    week = bundle["nfl_state"].get("week", 1)
    matchups = bundle.get("matchups") or []
    week_pairs = defaultdict(set)
    for m in matchups:
        if m.get("matchup_id") is None:
            continue
        week_pairs[m["matchup_id"]].add(m["roster_id"])

    # Matchup-of-the-Week selection:
    #   1. Top 2 play each other this week → use them (the marquee case).
    #   2. Otherwise pick the most compelling matchup: maximise combined
    #      wins first (a close game between two 0-1 squads is not marquee;
    #      a 10-point game between two 1-0 squads is), then break ties
    #      by the smallest projected spread, then by highest combined
    #      projected total as a final tiebreaker.
    motw = None
    motw_status = "preview"  # "preview" = scheduled but no scores yet; "live" = played

    # When no matchup_ids are present (pre-game week), week_pairs is empty.
    # Pair rosters by index — Sleeper returns matchups as alternating pairs
    # in the same order across weeks, so [0,1] vs [2,3] etc.
    if not week_pairs and matchups:
        by_idx = sorted(matchups, key=lambda m: m.get("roster_id", 0))
        for i in range(0, len(by_idx) - 1, 2):
            week_pairs[i // 2].add(by_idx[i]["roster_id"])
            week_pairs[i // 2].add(by_idx[i + 1]["roster_id"])
        motw_status = "preview"

    rank_by_id = {r["roster_id"]: r["rank"] for r in ranked}
    ranked_by_id = {r["roster_id"]: r for r in ranked}

    if ranked and len(ranked) >= 2:
        top_two = (ranked[0]["roster_id"], ranked[1]["roster_id"])
        for pair in week_pairs.values():
            if top_two[0] in pair and top_two[1] in pair:
                motw = (ranked[0], ranked[1])
                break

    if motw is None and ranked and week_pairs:
        # Build a roster_id → projected_points lookup for this week.
        proj_lookup = {}
        for m in matchups:
            rid = m.get("roster_id")
            proj = m.get("projected_points")
            if rid is not None and isinstance(proj, (int, float)):
                proj_lookup[rid] = proj

        best = None  # (-combined_wins, spread, -combined_proj, a_row, b_row)
        for pair in week_pairs.values():
            ids = [rid for rid in pair if rid in rank_by_id]
            if len(ids) != 2:
                continue
            a_id, b_id = ids
            a_row, b_row = ranked_by_id[a_id], ranked_by_id[b_id]
            combined_wins = a_row["wins"] + b_row["wins"]
            pa = proj_lookup.get(a_id)
            pb = proj_lookup.get(b_id)
            if isinstance(pa, (int, float)) and isinstance(pb, (int, float)):
                spread = abs(pa - pb)
                combined_proj = pa + pb
            else:
                spread = float("inf")
                combined_proj = -float("inf")
            # Lower is better: more wins first, then closer spread,
            # then higher combined projection as the final tiebreaker.
            key = (-combined_wins, spread, -combined_proj)
            if best is None or key < best[0]:
                best = (key, a_row, b_row)
        if best is not None:
            motw = (best[1], best[2])

    # Last-week recap — fed to the LLM commentary so the lede recaps
    # previous-week action and the stat boxes can highlight last-week
    # stats that vary week-to-week. Pulled from bundle["last_week_matchups"]
    # which fetch_sleeper.py grabs alongside the current-week matchups.
    # Use ranked_by_id (the post-rank rows with owner info merged in)
    # so team labels and ranks resolve properly.
    last_week = bundle.get("last_week")
    last_week_results = _build_last_week_results(
        last_week,
        bundle.get("last_week_matchups") or [],
        ranked_by_id,
    )

    return {
        "league": bundle["league"]["name"],
        "week":   week,
        "season": bundle["league"]["season"],
        "season_type": bundle["nfl_state"].get("season_type"),
        "rankings": ranked,
        "matchup_of_week": (
            _build_motw(motw, motw_status, matchups, raw_by_id, raw_by_id, players_index, current_matchups)
            if motw else None
        ),
        "last_week_results": last_week_results,
    }


def _build_motw(motw, motw_status, matchups, rosters_by_id, raw_by_id, players_index, current_matchups):
    """Build the matchup-of-the-week payload, enriched with projected spread
    (when no games have been played yet). The favorite is determined by the
    higher projected_points; spread is the projected margin in fantasy points."""
    team_a_row, team_b_row = motw[0], motw[1]
    rid_a, rid_b = team_a_row["roster_id"], team_b_row["roster_id"]
    # Find both sides of this matchup explicitly. Sleeper's matchups list
    # has one row per (roster, matchup) pair, so we look up team_a's row
    # first and then find its counterpart by matchup_id.
    side_a_row = next((m for m in matchups
                       if m.get("roster_id") == rid_a
                       and any(o.get("matchup_id") == m.get("matchup_id")
                               and o.get("roster_id") == rid_b
                               for o in matchups)),
                      None)
    side_b_row = None
    if side_a_row is not None:
        side_b_row = next((o for o in matchups
                           if o.get("matchup_id") == side_a_row.get("matchup_id")
                           and o.get("roster_id") == rid_b),
                          None)
    proj_a = side_a_row.get("projected_points") if side_a_row else None
    proj_b = side_b_row.get("projected_points") if side_b_row else None
    spread = None
    if isinstance(proj_a, (int, float)) and isinstance(proj_b, (int, float)):
        spread = round(abs(proj_a - proj_b), 2)
        if proj_a >= proj_b:
            proj_favorite, proj_underdog = "team_a", "team_b"
        else:
            proj_favorite, proj_underdog = "team_b", "team_a"
    else:
        proj_favorite, proj_underdog = None, None

    def side(team_row, roster_id, proj_pts, proj_starter_pts):
        return {
            "name":   team_row["owner"]["display_name"],
            "team":   team_row["owner"]["team_name"],
            "rank":   team_row["rank"],
            "score":  team_row["power_score"],
            "record": f"{team_row['wins']}-{team_row['losses']}" + (f"-{team_row['ties']}" if team_row.get("ties") else ""),
            "key_players": pick_key_players(raw_by_id[roster_id], current_matchups, players_index, n=2,
                                          starter_projections=proj_starter_pts),
            **({"projected_points": round(proj_pts, 2)} if isinstance(proj_pts, (int, float)) else {}),
        }

    payload = {
        "status": motw_status,
        "team_a": side(team_a_row, rid_a, proj_a,
                       (side_a_row or {}).get("starter_projected_points") or {}),
        "team_b": side(team_b_row, rid_b, proj_b,
                       (side_b_row or {}).get("starter_projected_points") or {}),
    }
    if spread is not None:
        payload["projected_spread"]   = spread
        payload["projected_favorite"] = proj_favorite  # "team_a" or "team_b"
    return payload

_ROUND_NAME = {1: "Quarterfinal", 2: "Semifinal", 3: "Final"}


def _build_playoff_previews(result, bundle):
    """The championship-bracket games of this round, dressed as Matchup-of-the-
    Week cards for the paper. Never more than two: placement games (3rd/5th)
    and the toilet bowl are reported in the bracket, not previewed."""
    playoff = result.get("playoff") or {}
    games = (playoff.get("games") or [])[:2]
    rows = {r["roster_id"]: r for r in result.get("rankings") or []}
    raw_by_id = {r["roster_id"]: r for r in bundle.get("rosters") or []}
    players_index = bundle.get("players_index") or {}
    current_matchups = bundle.get("matchups") or []
    base = _ROUND_NAME.get(playoff.get("round"), "Playoff")

    def side(row, proj_row):
        rid = row["roster_id"]
        owner = row.get("owner") or {}
        proj_pts = (proj_row or {}).get("projected_points")
        return {
            "name":   owner.get("display_name"),
            "team":   owner.get("team_name"),
            "rank":   row.get("rank"),
            "score":  row.get("power_score"),
            "record": f"{row['wins']}-{row['losses']}" + (f"-{row['ties']}" if row.get("ties") else ""),
            # Rank by PROJECTED points — the paper names the players who are
            # expected to decide the game, not simply the QB and RB1.
            "key_players": pick_key_players(raw_by_id.get(rid) or {}, current_matchups,
                                            players_index, n=2,
                                            starter_projections=(proj_row or {}).get("starter_projected_points") or {}),
            **({"projected_points": round(proj_pts, 2)} if isinstance(proj_pts, (int, float)) else {}),
        }

    rows_by_rid = {m.get("roster_id"): m for m in current_matchups}
    out = []
    for i, g in enumerate(games):
        a = rows.get((g.get("away") or {}).get("roster_id"))
        b = rows.get((g.get("home") or {}).get("roster_id"))
        if not a or not b:
            continue
        pa = rows_by_rid.get(a["roster_id"])
        pb = rows_by_rid.get(b["roster_id"])
        card = {
            "label": base if len(games) == 1 else f"{base} {i + 1}",
            "status": "preview",
            "provisional": bool(g.get("provisional")),
            "team_a": side(a, pa),
            "team_b": side(b, pb),
        }
        p_a, p_b = (pa or {}).get("projected_points"), (pb or {}).get("projected_points")
        if isinstance(p_a, (int, float)) and isinstance(p_b, (int, float)) and p_a != p_b:
            card["projected_spread"] = round(abs(p_a - p_b), 2)
            card["projected_favorite"] = "team_a" if p_a > p_b else "team_b"
        out.append(card)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp", default="data.json")
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--out", default="rankings.json")
    args = ap.parse_args()

    bundle = json.loads(Path(args.inp).read_text())
    cfg    = json.loads(Path(args.config).read_text())
    generic_names = load_generic_names(Path(".").resolve())
    result = compute_rankings(bundle, cfg["weights"], generic_names=generic_names)

    # ---------------- playoff mode ----------------
    # The power formula measures a regular season that is over, and only six
    # teams are still playing. Freeze the table as the final verdict and let
    # the bracket carry the week.
    if is_playoff_week(bundle):
        result["season_type"] = "postseason"
        frozen_path = Path("state") / "final_regular_rankings.json"
        if frozen_path.exists():
            try:
                frozen = json.loads(frozen_path.read_text())
            except json.JSONDecodeError:
                frozen = []
        else:
            frozen = result["rankings"]
            frozen_path.parent.mkdir(parents=True, exist_ok=True)
            frozen_path.write_text(json.dumps(frozen, indent=1))
            print(f"[power_rankings] froze final regular-season rankings "
                  f"({len(frozen)} teams) at week {result['week']}")
        if frozen:
            result["rankings"] = frozen
            result["rankings_frozen"] = True
        result["final_rankings_week"] = int((bundle.get("league") or {}).get("settings", {})
                                            .get("playoff_week_start", 15)) - 1
        result["playoff"] = build_playoff(bundle)
        result["matchup_of_week"] = None
        # Season over (championship decided): the final edition prints a
        # season recap in place of the preview cards.
        result["season_over"] = season_is_over(bundle)
        # The paper previews the championship bracket like the Matchup of the
        # Week — two cards at most; the bowl and placement games stay in the
        # bracket block.
        result["playoff_previews"] = ([] if result["season_over"]
                                      else _build_playoff_previews(result, bundle))
        if result["playoff"]:
            print(f"[power_rankings] playoff mode: round "
                  f"{result['playoff']['round']}/{result['playoff']['rounds_total']}, "
                  f"{len(result['playoff']['games'])} game(s), "
                  f"{len(result['playoff']['byes'])} bye(s)")

    Path(args.out).write_text(json.dumps(result, indent=2))
    print(f"[power_rankings] wrote {args.out}")
    print(f"  {len(result['rankings'])} teams ranked, week {result['week']} ({result['season_type']})")
    for r in result["rankings"]:
        owner = r["owner"]["display_name"] if r["owner"] else "?"
        print(f"  #{r['rank']:>2}  {owner:<20}  Power {r['power_score']:5.1f}  "
              f"W% {r['win_pct']:.3f}  PFpg {r['pf_per_game']:>6.1f}  "
              f"SoS {r['sos_factor']:.2f}  AP% {r['all_play_pct']:.3f}")
    if result["matchup_of_week"]:
        m = result["matchup_of_week"]
        print(f"  Matchup of the Week: #{m['team_a']['rank']} {m['team_a']['name']} vs #{m['team_b']['rank']} {m['team_b']['name']}")
    else:
        print("  Matchup of the Week: (none — bye or off-week)")

if __name__ == "__main__":
    main()