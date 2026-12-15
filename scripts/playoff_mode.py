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
        return {"label": "TBD", "team": None, "record": "", "seed": None, "resolved": False}
    return {"label": r["team"], "team": r["team"], "record": r["record"],
            "seed": None, "resolved": True}


def _round_games(bracket: list, round_no: int, rows: dict[int, dict]):
    """Games for one round, straight from the bracket (t1/t2 roster ids).

    The bracket is authoritative. The week's /matchups feed can still hold
    PROVISIONAL regular-season pairings after the regular season ends (the
    league flips to postseason a beat later), and classifying those pairs
    produced four byes per bracket instead of two.
    """
    games, playing = [], set()
    for e in bracket or []:
        if e.get("r") != round_no:
            continue
        a = e.get("t1") if isinstance(e.get("t1"), int) else None
        b = e.get("t2") if isinstance(e.get("t2"), int) else None
        if a is None and b is None:      # both slots still TBD
            continue
        games.append({"away": _side(a, rows) if a else
                      {"label": "TBD", "team": None, "record": "", "seed": None, "resolved": False},
                      "home": _side(b, rows) if b else
                      {"label": "TBD", "team": None, "record": "", "seed": None, "resolved": False},
                      "away_projected": None, "home_projected": None,
                      "unresolved": a is None or b is None})
        playing.update(x for x in (a, b) if x)
    return games, playing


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
    if bracket_wb:
        champ_games, playing_champ = _round_games(bracket_wb, round_no, rows)
        cons_games, playing_cons = _round_games(bracket_lb, round_no, rows)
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
