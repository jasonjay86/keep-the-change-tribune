"""
playoff_mode.py — playoff bracket for the Keep The Change Tribune (Sleeper).

Sleeper differs from Fantrax in a useful way: once the post-season starts the
/matchups endpoint returns real roster ids for the teams still playing, so the
bracket fills itself in round by round. What Sleeper does NOT hand over is the
seed order, so this module derives it the way the league does:

  * seeds 1-3  = the three DIVISION winners ("The Good"/"The Bad"/"The Ugly"),
                 ordered by record then points-for
  * seeds 4-6  = the best remaining teams, same ordering
  * a seed with no matchup this week is on a bye

Everything here is deterministic — no network, no LLM.
"""
from __future__ import annotations


def _settings(league: dict) -> dict:
    s = league.get("settings") or {}
    return {
        "teams": int(s.get("playoff_teams") or 6),
        "first": int(s.get("playoff_week_start") or 15),
        "divisions": int(s.get("divisions") or 0),
        "num_teams": int(s.get("num_teams") or 12),
    }


def is_playoff_week(bundle: dict) -> bool:
    league = bundle.get("league") or {}
    state = bundle.get("nfl_state") or {}
    st = _settings(league)
    if str(state.get("season_type") or "").lower() == "postseason":
        return True
    wk = int(state.get("week") or 0)
    return bool(wk and wk >= st["first"])


def _team_labels(bundle: dict) -> dict[int, str]:
    users = {u.get("user_id"): u for u in bundle.get("users") or []}
    out = {}
    for r in bundle.get("rosters") or []:
        u = users.get(r.get("owner_id")) or {}
        name = ((u.get("metadata") or {}).get("team_name")
                or u.get("display_name") or u.get("username") or f"Roster {r.get('roster_id')}")
        out[int(r["roster_id"])] = name
    return out


def _points(settings: dict) -> float:
    return float(settings.get("fpts") or 0) + float(settings.get("fpts_decimal") or 0) / 1000.0


def build_seeds(bundle: dict) -> list[dict]:
    league = bundle.get("league") or {}
    st = _settings(league)
    labels = _team_labels(bundle)
    div_names = (league.get("metadata") or {})

    rows = []
    for r in bundle.get("rosters") or []:
        s = r.get("settings") or {}
        w, l, t = int(s.get("wins") or 0), int(s.get("losses") or 0), int(s.get("ties") or 0)
        dnum = int(s.get("division") or 0)
        rows.append({
            "roster_id": int(r["roster_id"]),
            "team": labels.get(int(r["roster_id"]), ""),
            "w": w, "l": l, "t": t,
            "record": f"{w}-{l}" + (f"-{t}" if t else ""),
            "pf": round(_points(s), 2),
            "division": div_names.get(f"division_{dnum}", f"Division {dnum}" if dnum else ""),
            "division_num": dnum,
        })
    if not rows:
        return []

    key = lambda r: (-r["w"], -r["pf"])
    winner_ids = set()
    if st["divisions"] and any(r["division_num"] for r in rows):
        for d in {r["division_num"] for r in rows if r["division_num"]}:
            pool = [r for r in rows if r["division_num"] == d]
            winner_ids.add(min(pool, key=key)["roster_id"])

    seeded = sorted([r for r in rows if r["roster_id"] in winner_ids], key=key)
    rest = sorted([r for r in rows if r["roster_id"] not in winner_ids], key=key)
    seeded += rest[: max(0, st["teams"] - len(seeded))]

    out = []
    for i, r in enumerate(seeded[: st["teams"]], 1):
        out.append({**r, "seed": i, "division_winner": r["roster_id"] in winner_ids})
    return out


def build_playoff(bundle: dict) -> dict | None:
    if not is_playoff_week(bundle):
        return None
    league = bundle.get("league") or {}
    st = _settings(league)
    state = bundle.get("nfl_state") or {}
    week = int(state.get("week") or 0) or st["first"]

    seeds = build_seeds(bundle)
    if not seeds:
        return None
    by_roster = {s["roster_id"]: s for s in seeds}

    # Sleeper only returns rows for teams still alive, grouped by matchup_id.
    pairs: dict[int, list[int]] = {}
    for m in bundle.get("matchups") or []:
        mid = m.get("matchup_id")
        rid = m.get("roster_id")
        if mid is None or rid is None:
            continue
        if int(rid) not in by_roster:      # consolation bracket
            continue
        pairs.setdefault(int(mid), []).append(int(rid))

    games, playing = [], set()
    for _, rids in sorted(pairs.items()):
        rids = sorted(set(rids), key=lambda r: by_roster[r]["seed"])
        if len(rids) != 2:
            continue
        a, h = by_roster[rids[0]], by_roster[rids[1]]
        games.append({
            "away": {"label": a["team"], "team": a["team"], "seed": a["seed"], "resolved": True},
            "home": {"label": h["team"], "team": h["team"], "seed": h["seed"], "resolved": True},
            "away_projected": None, "home_projected": None,
            "unresolved": False,
        })
        playing.update(rids)

    byes = [{"seed": s["seed"], "team": s["team"]} for s in seeds if s["roster_id"] not in playing]

    qualified = set(by_roster)
    eliminated = [
        {"team": _team_labels(bundle).get(int(r["roster_id"]), "")}
        for r in bundle.get("rosters") or []
        if int(r["roster_id"]) not in qualified
    ]

    round_no = max(1, min(3, week - st["first"] + 1))
    # Sleeper reports week 15 / 16 / 17 for a three-round bracket.
    return {
        "mode": "playoff",
        "first_playoff_week": st["first"],
        "num_teams": st["teams"],
        "round": round_no,
        "rounds_total": 3,
        "week": week,
        "seeds": seeds,
        "byes": byes,
        "games": games,
        "eliminated": eliminated,
        "championship_week": st["first"] + 2,
    }
