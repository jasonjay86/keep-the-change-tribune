"""
playoff_mode.py — playoff + consolation brackets for the Keep The Change Tribune.

Sleeper hands over two brackets: `winners_bracket` (the six-team title chase)
and `losers_bracket` (the toilet bowl). Both matter here. The consolation
winner takes the **1.01**, so a team knocked out of the title race is not done
for the year and must never be reported as "season over".

Membership is therefore read straight from the two brackets instead of being
reconstructed from records. Sleeper's first-round pairings do not follow a
simple 3v6 / 4v5 pattern, so a seed number derived from the standings can
contradict the bracket the league is actually playing — better to print the
field and the real fixtures than a number that might be wrong.

Everything here is deterministic — no network, no LLM.
"""
from __future__ import annotations

CONSOLATION_STAKE = "1.01"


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


def season_is_over(bundle: dict) -> bool:
    """True once the championship game in the winners bracket has a winner.

    The final is the entry with p=1; Sleeper fills `w`/`l` when the game is
    decided. The league can still read "in_season" for days afterwards, so
    this is the reliable signal that the year is done.
    """
    wb = bundle.get("winners_bracket") or []
    final = next((e for e in wb if e.get("p") == 1), None)
    if final is None:
        return False
    if final.get("w") is not None and final.get("l") is not None:
        return True
    # Sleeper hasn't written the result yet (it lags days behind the games on
    # the last round). Fall back on the scores: if the final is resolvable
    # from the playoff weeks we already hold, the season is over.
    st = _settings(bundle.get("league") or {})
    res = resolve_bracket(wb, weeks_from_bundle(bundle), st["first"])
    return final.get("m") in res


def _team_labels(bundle: dict) -> dict[int, str]:
    users = {u.get("user_id"): u for u in bundle.get("users") or []}
    out = {}
    for r in bundle.get("rosters") or []:
        u = users.get(r.get("owner_id")) or {}
        name = ((u.get("metadata") or {}).get("team_name")
                or u.get("display_name") or u.get("username") or f"Roster {r.get('roster_id')}")
        out[int(r["roster_id"])] = name.strip() if isinstance(name, str) else name
    return out


def _row(bundle: dict, labels: dict[int, str]) -> dict[int, dict]:
    div_names = (bundle.get("league") or {}).get("metadata") or {}
    out = {}
    for r in bundle.get("rosters") or []:
        s = r.get("settings") or {}
        w, l, t = int(s.get("wins") or 0), int(s.get("losses") or 0), int(s.get("ties") or 0)
        dnum = int(s.get("division") or 0)
        out[int(r["roster_id"])] = {
            "roster_id": int(r["roster_id"]),
            "team": labels.get(int(r["roster_id"]), ""),
            "w": w, "l": l, "t": t,
            "record": f"{w}-{l}" + (f"-{t}" if t else ""),
            "pf": round(float(s.get("fpts") or 0) + float(s.get("fpts_decimal") or 0) / 1000.0, 2),
            "division": div_names.get(f"division_{dnum}", f"Division {dnum}" if dnum else ""),
            "division_num": dnum,
        }
    return out


def _division_winner_ids(rows: dict[int, dict]) -> set[int]:
    ids = set()
    by_div: dict[int, list[dict]] = {}
    for r in rows.values():
        if r["division_num"]:
            by_div.setdefault(r["division_num"], []).append(r)
    for pool in by_div.values():
        ids.add(min(pool, key=lambda r: (-r["w"], -r["pf"]))["roster_id"])
    return ids


def _bracket_members(bracket: list) -> set[int]:
    """Every roster that appears anywhere in a bracket (byes included)."""
    ids = set()
    for e in bracket or []:
        for k in ("t1", "t2"):
            v = e.get(k)
            if isinstance(v, int):
                ids.add(v)
    return ids


def _week_games(bundle: dict) -> list[tuple[int, int]]:
    """Distinct (r1, r2) pairings from this week's matchups."""
    groups: dict[int, list[int]] = {}
    for m in bundle.get("matchups") or []:
        mid, rid = m.get("matchup_id"), m.get("roster_id")
        if mid is None or rid is None:
            continue
        groups.setdefault(int(mid), []).append(int(rid))
    pairs = []
    for rids in groups.values():
        rids = sorted(set(rids))
        if len(rids) == 2:
            pairs.append((rids[0], rids[1]))
    return pairs


def _side(rid: int, rows: dict[int, dict]) -> dict:
    r = rows.get(rid)
    if not r:
        return {"label": "TBD", "team": None, "record": "", "seed": None,
                "resolved": False, "roster_id": None}
    return {"label": r["team"], "team": r["team"], "record": r["record"],
            "seed": None, "resolved": True, "roster_id": rid}


def _bracket_results(bracket: list, points: dict) -> dict:
    """Winner/loser for every bracket game whose two sides both have a score."""
    out = {}
    for e in bracket or []:
        a, b = e.get("t1"), e.get("t2")
        if not isinstance(a, int) or not isinstance(b, int):
            continue
        pa, pb = points.get(a), points.get(b)
        if pa is None or pb is None or pa == pb:
            continue
        out[e.get("m")] = {"winner": a if pa > pb else b, "loser": b if pa > pb else a}
    return out


def weeks_from_bundle(bundle: dict) -> dict[int, dict[int, float]]:
    """{week: {roster_id: points}} from the two weeks the bundle carries.

    The cron runs on Tuesday; Sleeper is routinely a day or two behind on
    bracket results, and the previous round's scores are needed to work out
    who advanced.
    """
    out: dict[int, dict[int, float]] = {}
    for rows_key, wk_key in (("last_week_matchups", "last_week"),
                             ("prev_week_matchups", "prev_week")):
        rows = bundle.get(rows_key) or []
        wk = bundle.get(wk_key)
        if rows and wk:
            out[int(wk)] = {int(m["roster_id"]): float(m.get("points") or 0)
                            for m in rows if m.get("roster_id") is not None}
    return out


def resolve_bracket(bracket: list, week_points: dict[int, dict[int, float]],
                    first_week: int) -> dict:
    """Walk the bracket in round order and decide every game the scores allow.

    Round 1 slots are roster ids; later rounds arrive as `*_from` references
    to earlier games, so the references have to be resolved before the next
    round can be scored. A round's scores come from its own playoff week.
    """
    results: dict = {}
    for e in sorted([x for x in (bracket or []) if isinstance(x.get("r"), int)],
                    key=lambda x: x["r"]):
        a, _ = _slot(e, "t1", results)
        b, _ = _slot(e, "t2", results)
        if a is None or b is None:
            continue
        pts = week_points.get(first_week + e["r"] - 1) or {}
        pa, pb = pts.get(a), pts.get(b)
        if pa is None or pb is None or pa == pb:
            continue
        results[e.get("m")] = {"winner": a if pa > pb else b,
                               "loser": b if pa > pb else a}
    return results


def _slot(e: dict, key: str, results: dict):
    """Roster id for a bracket slot. Second value: inferred from a result
    Sleeper has not yet written into the bracket (it fills t1/t2 only once the
    league flips to post-season)."""
    v = e.get(key)
    if isinstance(v, int):
        return v, False
    ref = e.get(f"{key}_from") or {}
    if "w" in ref and ref["w"] in results:
        return results[ref["w"]]["winner"], True
    if "l" in ref and ref["l"] in results:
        return results[ref["l"]]["loser"], True
    return None, False


def _round_games(bracket: list, round_no: int, rows: dict[int, dict], results: dict | None = None):
    """Games for one round, straight from the bracket (t1/t2 roster ids).

    The bracket is authoritative. The week's /matchups feed can still hold
    PROVISIONAL regular-season pairings after the regular season ends (the
    league flips to postseason a beat later), and classifying those pairs
    produced four byes per bracket instead of two.

    Placement games (p=3, p=5) are skipped: they are not the title path.
    """
    results = results or {}
    games, playing, inferred = [], set(), False
    for e in bracket or []:
        if e.get("r") != round_no:
            continue
        if e.get("p") not in (None, 1):
            continue
        a, a_from = _slot(e, "t1", results)
        b, b_from = _slot(e, "t2", results)
        if a is None and b is None:      # both slots still TBD
            continue
        inferred = inferred or a_from or b_from
        games.append({"away": _side(a, rows) if a else
                      {"label": "TBD", "team": None, "record": "", "seed": None, "resolved": False},
                      "home": _side(b, rows) if b else
                      {"label": "TBD", "team": None, "record": "", "seed": None, "resolved": False},
                      "away_projected": None, "home_projected": None,
                      "unresolved": a is None or b is None,
                      "provisional": bool(a_from or b_from)})
        playing.update(x for x in (a, b) if x)
    return games, playing, inferred


def build_playoff(bundle: dict) -> dict | None:
    if not is_playoff_week(bundle):
        return None

    league = bundle.get("league") or {}
    st = _settings(league)
    state = bundle.get("nfl_state") or {}
    week = int(state.get("week") or 0) or st["first"]

    labels = _team_labels(bundle)
    rows = _row(bundle, labels)
    if not rows:
        return None
    div_winners = _division_winner_ids(rows)

    champ = _bracket_members(bundle.get("winners_bracket"))
    cons = _bracket_members(bundle.get("losers_bracket"))

    # Fallback: no bracket data (older data.json, fetch hiccup). Top `teams`
    # by record chase the title; everyone else plays the bowl.
    if not champ:
        ranked = sorted(rows.values(), key=lambda r: (-r["w"], -r["pf"]))
        champ = {r["roster_id"] for r in ranked[: st["teams"]]}
    if not cons:
        cons = set(rows) - champ

    round_no = max(1, min(3, week - st["first"] + 1))

    # Bracket first; the week's matchup list is only a fallback (and can still
    # be showing provisional regular-season pairings on the first playoff week).
    bracket_wb = bundle.get("winners_bracket") or []
    bracket_lb = bundle.get("losers_bracket") or []
    champ_inferred = cons_inferred = False
    if bracket_wb:
        # The previous rounds' scores decide who advanced; Sleeper only writes
        # the winners into the bracket days later (sometimes not until the
        # league flips to post-season).
        week_points = weeks_from_bundle(bundle)
        res_wb = resolve_bracket(bracket_wb, week_points, st["first"])
        res_lb = resolve_bracket(bracket_lb, week_points, st["first"])
        champ_games, playing_champ, champ_inferred = _round_games(
            bracket_wb, round_no, rows, res_wb)
        cons_games, playing_cons, cons_inferred = _round_games(
            bracket_lb, round_no, rows, res_lb)
    else:
        pairs = _week_games(bundle)
        champ_games, cons_games = [], []
        playing_champ, playing_cons = set(), set()
        for a, b in pairs:
            if a in champ and b in champ:
                champ_games.append({"away": _side(a, rows), "home": _side(b, rows),
                                    "away_projected": None, "home_projected": None,
                                    "unresolved": False})
                playing_champ.update((a, b))
            elif a in cons and b in cons:
                cons_games.append({"away": _side(a, rows), "home": _side(b, rows),
                                   "away_projected": None, "home_projected": None,
                                   "unresolved": False})
                playing_cons.update((a, b))

    def field(ids: set[int], playing: set[int]) -> list[dict]:
        ordered = sorted((rows[r] for r in ids if r in rows),
                         key=lambda r: (-r["w"], -r["pf"]))
        return [{**r, "seed": None, "bye": (round_no == 1 and r["roster_id"] not in playing),
                 "division_winner": r["roster_id"] in div_winners} for r in ordered]

    field_champ = field(champ, playing_champ)
    field_cons = field(cons, playing_cons)

    eliminated = [{"team": rows[r]["team"]} for r in rows if r not in champ and r not in cons]

    return {
        "mode": "playoff",
        "first_playoff_week": st["first"],
        "num_teams": st["teams"],
        "round": round_no,
        "rounds_total": 3,
        "week": week,
        "show_seeds": False,          # Sleeper's pairings don't map to a clean 1-6
        "provisional": bool(champ_inferred or cons_inferred),
        "seeds": field_champ,         # the field, ordered by record
        "byes": [{"seed": None, "team": s["team"]} for s in field_champ if s["bye"]],
        "games": champ_games,
        "eliminated": eliminated,
        "championship_week": st["first"] + 2,
        "consolation": {
            "label": "The Toilet Bowl",
            "stake": CONSOLATION_STAKE,
            "stake_line": f"Winner takes the {CONSOLATION_STAKE} pick.",
            "teams": field_cons,
            "byes": [s["team"] for s in field_cons if s["bye"]],
            "games": cons_games,
        },
    }
