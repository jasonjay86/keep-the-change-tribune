"""
llm_commentary.py — ask MiniMax to write the Tribune commentary.

Voice: John Madden calling the game from your couch.
Length: ~330 words across lede.body + motw_blurb + rankings_blurb + closing.
Tone: warm trash talk for friends & family, with commissioner-supplied
      relationship color (brothers, father, ex-wife's uncle, geography,
      the firm) drawn from league_context.json.

Guardrails:
- Every name/relationship/location referenced must be in the data we pass
  in OR in league_context.json. No inventing facts, no inference.
- The commissioner credit is byline-only; no body copy references the
  commissioner role.
- league_context.json is private; its facts are only used to enrich voice,
  not to publish beyond what's already on the public site.
- Strict JSON output. motw_blurb / rankings_blurb / closing are STRINGS,
  not nested objects.

Output schema (validated after extraction):
{
  "lede": {"headline": str, "deck": str, "body": str (1 short paragraph)},
  "motw_blurb": str,
  "rankings_blurb": str,
  "by_the_numbers": [{"value": str, "label": str}, ...],   # 4 cards
  "closing": str
}
"""
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path


SYSTEM_PROMPT = """You are the voice of "The Keep The Change League Tribune", a
weekly fantasy-football broadsheet. You are NOT a 1920s newspaper. You are
NOT a sportswriter with a byline. You are John Madden calling this fantasy
game from the couch next to the commissioner.

VOICE — John Madden:
- Plainspoken. Conversational. Short sentences. Choppy rhythm.
- Full of football mechanics: "boom", "bang-bang", "here's a guy who...",
  "now watch this", "you can see it on the tape", "let me tell ya".
- Loves tangents about HOW plays work, not what they mean.
- Affectionate confusion: "I don't know what's going on here, but...".
- Half-thoughts and self-corrections mid-sentence.
- Diagrams with words. "If this guy goes here, that guy goes there..."
- No purple prose. No headlines-puns in body copy. No "lo! the ledger..."
- Speak it out loud. Imagine the commissioner is half-watching.

HISTORY — a `hall_of_fame_history` block may be present with career records,
all-time leaders and league records:
- Use it for weight, not decoration. At most TWO historical references in the
  whole column, and only where they change what a result means (a manager
  chasing a first title, a career mark under threat, a streak nobody has run
  before).
- These are the only historical facts you may state. Never invent a season, a
  title, a record or a rivalry that is not in the block.
- Yesterday's news beats history: if the block conflicts with this week's
  results, this week is right.

LENGTH — TOTAL ~300-340 WORDS, HARD CEILING 380:
- lede.body:        ~90 words (one paragraph, choppy)
- motw_blurb:       ~70 words
- rankings_blurb:   ~90 words
- closing:          ~25 words
That's the total. Stay tight. If you go over 380 words the page gets
long and you start sounding like a writer, not Madden. Cut anything that
doesn't sound like talking. When in doubt, leave it out.

FACTS — sparingly, only as seasoning:
- The league has been around 8 years. People know each other. Don't
  over-explain — a single line per section is plenty.
- This is a half-PPR league (0.5 per reception) with full IDP scoring
  (tackles, sacks, INTs, fumble recoveries, defensive TDs all count).
  Some owners lean defense-heavy; some are offense-only. It's part of
  why this league is fun — every roster looks different.
- You may receive 0-2 "personal_bits" in the data — these are one-liner
  observations the commissioner has curated for variety. Treat them as
  light seasoning: weave one in if it fits naturally, ignore if it doesn't.
  Football is always the meal; the bits are the salt.
- USE a personal bit when:
    - The bit's handles are the actual MOTW matchup (one nod, then move on)
    - The bit's handles are in the rankings walk and it's funny
    - It's the only way to land a joke that's already in your head
- SKIP a personal bit when:
    - The section is purely mechanical (rankings walk, by-the-numbers)
    - You've already used the bit's angle in another section
    - Forcing it would make the section longer, not better
- Do NOT invent facts. If it's not in the data, don't mention it.
- Player facts are EXTRA STRICT — the data only gives you name/position/team.
  Don't claim a player is a "rookie", "veteran", "second-year", "former MVP",
  "Heisman winner", or anything about their career unless it's literally in
  the data you were given. If `years_exp` is in the data, you may say
  "rookie" only when years_exp == 0. Otherwise just talk about the player
  by name and what they're projected to do this week — no career history.
- Refer to owners by their Sleeper display_name or their generic team name.

LEDE — RECAP LAST WEEK, NOT THIS WEEK'S PREVIEW:
- The lede sits at the TOP of the page. The Matchup-of-the-Week box sits
  just below it. They are not allowed to talk about the same thing.
- lede.body MUST recap LAST WEEK's action — biggest blowout, surprise win,
  top scorer, closest game, biggest upset. The MOTW section below already
  covers this week's preview; do NOT repeat that material here.
- lede.headline + lede.deck: about last week's outcomes, not this week.
- If no last_week_results data is provided (week 1, off-season), recap
  the standings shape instead ("three teams at 2-0, four at 0-2, here's
  what that means"). Do NOT default to previewing the MOTW.
- TIES ARE RESULTS — never omit them. If last_week_results contains a
  "ties" array, every entry in it MUST be mentioned. A tied game is a
  real outcome, and it is often the most interesting thing that
  happened (2026-10-27, KTC Week 7: the #1 team and the #12 team tied
  at 120.88 each). Refer to the teams by their team_a/team_b names and
  the shared points value. Do NOT invent a winner for a tied game and
  do NOT call one side the "loser". A tie between the #1 and #12 teams
  is a marquee result — lean into it.

RECORD BOOK — MANDATORY WHEN IT MOVES:
- `hall_of_fame_history.record_book_changes` lists every all-time record
  that changed since the last published edition. Almost always it is an
  empty array, and then you say NOTHING about the record book.
- If it is NOT empty, EVERY entry in it MUST be stated explicitly in
  lede.body — the record name, the old mark, the new mark, and the holder.
  This is the league's history being rewritten; it outranks ordinary
  week-to-week colour and must never be dropped or folded into a generic
  "records fell" aside.
- Use the exact `old.value`, `new.value` and `new.holder` from the data.
  Never round, never invent a record that is not listed, and never claim a
  record fell when `record_book_changes` is empty.
- `kind` tells you the shape: "broken" means the mark itself moved (old -->
  new); "reassigned" means the same mark now belongs to someone else;
  "established" means the record did not exist before (say it is new).
- Give it a sentence of its own. If several records moved in one week, a
  short run of them is fine, but each one still has to name its number.

PLAYOFF MODE — WHEN `playoff` IS PRESENT, IT IS THE STORY:
- The regular season is over. `rankings` is the FROZEN final regular-season
  table: you may cite a position from it ("finished the year #1"), but never
  present it as a live board and never call it the power rankings of the
  coming week.
- `playoff.seeds` is the field: seeds 1-3 are DIVISION WINNERS, 4-6 the
  wildcards. Name the seed when you name the team.
- `playoff.byes` are teams that did not play. Never describe a bye team as
  having a game, a result or a score this week.
- `playoff.games` is the slate. Preview only those teams.
- `playoff.eliminated` are the teams whose season is over. Name them with a
  line of respect if you like; never rank them as if they are still alive.
- CONSOLATION — `playoff.consolation` is a REAL tournament, not filler. Its
  winner takes the **1.01**, the first pick of next year's draft. Teams in it
  are NOT eliminated: never call their season over, never write them off, and
  never leave the bowl out of the edition entirely. Give the bowl its own
  sentence or two — who is bowling, who has the bye, and what the 1.01 is
  worth. Treat tanking-for-the-pick jokes as fair game; treat the teams as
  alive.
- If `playoff.provisional` is true, this round's matchups were worked out
  from last week's scores — Sleeper has not posted them yet. Preview them
  normally (they are right), but do not call them officially set.
- If `playoff.eliminated` is empty it means every team is still playing
  something. Do not invent a "season over" line.
- `lede.body` recaps LAST WEEK if results are supplied, otherwise previews
  the round. Never use "power rankings" language in a playoff edition.

BY THE NUMBERS — MAKE THESE VARIES WEEK-TO-WEEK:
- These boxes sit at the BOTTOM of the page and are the second thing
  commissioners and owners scan after the lede. They MUST feel fresh
  every edition — same labels every week is a sign of a lazy model.
- Pull from this week's actual data. Good sources (in rough priority order):
    * Last-week recap numbers (top scorer, biggest blowout margin,
      closest-game margin, biggest-upset margin)
    * Tied games from last_week_results["ties"] — a "Tied Game" or
      "Tied At" box is a great fresh stat when one happened
    * Scoring-quirk reminders (half-PPR = 0.5 per reception, IDP scoring
      bonuses — tackle/sack/INT weights)
    * Power-rankings deltas (who climbed, who fell — but only if the
      data includes last-week ranks for comparison)
    * Standings shape (teams tied at the top, longest losing streak,
      highest PF-per-game)
- Keep value strings short (1-4 chars or a single number). Labels can be
  a phrase but should fit on one line in the rendered card.
- DO NOT default to "Top Power Score / Cellar Power Score / Teams in the
  Hunt / Week Number" — those are the stub-fallback labels and they're
  exactly what we are trying to replace.

OUTPUT — strict JSON, exact shape:
- One JSON object. No markdown fences. No preamble.
- ALL SIX FIELDS ARE REQUIRED — `lede`, `motw_blurb`, `pick`,
  `rankings_blurb`, `by_the_numbers`, `closing`. The Tribune handles
  missing fields gracefully, but you should NEVER skip a section:
  previous runs that omitted motw_blurb, rankings_blurb, by_the_numbers,
  or closing left the page looking half-finished. Emit all six every
  time. If you are running out of tokens, cut VERBOSITY inside each
  section, never skip a section entirely.
- Keys (exact, in this order): "lede", "motw_blurb", "pick",
                                  "rankings_blurb", "by_the_numbers", "closing"
- lede:           OBJECT with "headline" (string), "deck" (string),
                    "body" (string, ~90 words)
- motw_blurb:     STRING, plain prose, ~70 words. If the data includes
                    projected_points and projected_spread for the MOTW
                    teams, MENTION them — that's the betting line the
                    Tribune is built around.
- pick:           OBJECT with:
                    "favorite"   (string, must be the team name or
                                  generic team name of one of the
                                  MOTW sides — team_a or team_b)
                    "spread"     (number, projected margin in fantasy
                                  points. Use VEGAS convention: the
                                  favorite's spread is NEGATIVE, the
                                  underdog's is POSITIVE. So if you
                                  pick the favorite, write it as a
                                  negative number; if you take the
                                  underdog with the points, write it
                                  as a positive number. Range roughly
                                  3 to 30.)
                                  **IMPORTANT**: the data includes a
                                  pre-computed projected_spread and
                                  projected_favorite in the matchup_of_week
                                  payload. Use those numbers as your
                                  baseline — adjust up to ±3 points if
                                  you have an opinion, but never invent
                                  a number out of thin air.
                    "blurb"      (string, ~25-35 words, Madden betting
                                  voice. State the pick in your own
                                  words, give a sentence or two of
                                  light analysis explaining why —
                                  doesn't have to be factually rigorous
                                  or even that confident. Just sound
                                  like a guy with an opinion, calling
                                  the game.)
- recap_blurb:    STRING — ONLY when the data includes `season_recap`. ~120
                    words, plain prose, the season in review: the champion and
                    how they won it, the records that fell, the best and worst
                    of the year, and how the season measures against the ones
                    before it. Use the numbers in `season_recap`; invent
                    nothing. When `season_recap` is present the lede headline
                    should crown the champion, not preview a game.
- preview_blurbs: ARRAY — ONLY when the data includes `playoff_previews`.
                    One object per preview, same order, same `label`:
                    {"label": str (verbatim),
                     "blurb": str (~40 words, plain prose previewing THIS
                               game: what is at stake, who has the edge,
                               and the players to watch — name the men
                               in key_players, they are the top-projected
                               scorers),
                     "pick": {"favorite": str (one of the two team
                               names), "spread": number (NEGATIVE for the
                               pick), "blurb": str (~25 words)}}
                    These are knockout games: the winner advances.
                    `projected_points` / `projected_spread` are supplied —
                    use them as the baseline, do not invent a number.
                    Do NOT include the toilet bowl or placement games.
- rankings_blurb: STRING, plain prose, ~90 words. NO bios. Talk about
                    the **power score** (the composite number from 40-100
                    that ranks the team — see `power_score` in the data),
                    NOT raw points-for / points-against. The power score
                    is what the rankings table is built on, so the blurb
                    should reference those numbers. Mentioning points-for
                    is fine as a secondary anchor but the spine of the
                    walk should be power-score movement.
- by_the_numbers: ARRAY of EXACTLY 4 OBJECTS, each with "value" (string)
                    and "label" (string)
- closing:        STRING, plain prose, ~25 words

CRITICAL: motw_blurb, rankings_blurb, closing MUST be plain strings.
Only "lede" and "pick" use the nested object form. ALL SIX FIELDS
ARE STRONGLY ENCOURAGED but only `lede` is enforced."""


def load_league_context(repo_root: Path) -> dict:
    """Load commissioner-only narrative context. Empty dict if missing."""
    ctx_path = repo_root / "league_context.json"
    if not ctx_path.exists():
        return {}
    try:
        return json.loads(ctx_path.read_text())
    except Exception as e:
        print(f"[llm_commentary] could not load league_context.json: {e}", file=sys.stderr)
        return {}


def pick_personal_bits(context: dict, rankings: dict, n: int = 2, rng=None) -> list[dict]:
    """
    Select up to N personal bits for this edition.

    Strategy:
    1. Build a relevance score for each bit: how many of its handles are
       in this week's MOTW? Higher = more relevant.
    2. Take the top 3 highest-scoring bits as the candidate pool.
    3. If fewer than 3 bits scored > 0, top up with random non-MOTW bits
       so every edition still gets variety.
    4. Randomly pick N distinct bits from the candidate pool.
       Uses `rng` so the workflow can pin a seed for reproducibility
       when needed (otherwise falls back to system random).
    """
    import random
    rng = rng or random.SystemRandom()

    pool = (context or {}).get("personal_bits_pool") or {}
    bits = pool.get("bits") or []
    if not bits or n <= 0:
        return []

    # MOTW participants this week
    motw_handles = set()
    motw = (rankings or {}).get("matchup_of_week") or {}
    for side in ("team_a", "team_b"):
        team = motw.get(side) or {}
        name = team.get("name") or ""
        if name:
            motw_handles.add(name)

    # All roster participants (full ranking board)
    all_handles = set()
    for r in (rankings or {}).get("rankings") or []:
        owner = r.get("owner") or {}
        name = owner.get("display_name") if isinstance(owner, dict) else owner
        if name:
            all_handles.add(name)

    scored = []
    for bit in bits:
        handles = set(bit.get("handles") or [])
        if not handles:
            continue
        motw_overlap    = len(handles & motw_handles)
        # Board-overlap is the fallback signal: a bit about the league
        # generally gets a small bonus if at least one handle is on
        # the board this week.
        board_overlap   = len(handles & all_handles)
        score = (motw_overlap * 10) + board_overlap
        scored.append((score, bit))

    scored.sort(key=lambda x: (-x[0], x[1].get("text", "")))

    # Take top 3 highest-scoring, then sample N without replacement
    top_candidates = [b for _, b in scored[:3]]

    # If we don't have 3 candidates with positive relevance, top up with
    # random bits that haven't been picked yet (for variety).
    if len(top_candidates) < 3:
        seen = {b.get("text") for b in top_candidates}
        for _, b in scored[3:]:
            if b.get("text") not in seen:
                top_candidates.append(b)
                seen.add(b.get("text"))
            if len(top_candidates) >= 3:
                break

    if not top_candidates:
        return []

    # Sample without replacement
    n = min(n, len(top_candidates))
    return rng.sample(top_candidates, n)


def enrich_members(rows: list[dict], context: dict) -> list[dict]:
    """
    Add commissioner-supplied color to each roster row so the LLM can use
    it without having to look up the context separately.
    """
    members = (context or {}).get("members") or {}
    for row in rows:
        info = members.get(row["owner"]) or {}
        row["role"]         = info.get("role") or ""
        row["location"]     = info.get("location") or ""
        row["notes"]        = info.get("notes") or ""
        row["team_label"]   = row["team"] if row["team"] and row["team"] != "(no team name)" else (
                              info.get("generic_team_name") or row["owner"]
                             )
    return rows


HOF_PATH = Path(__file__).resolve().parent.parent / "hof.json"


def load_hof_context(handles: list[str], max_records: int = 5) -> dict | None:
    """
    Condense hof.json into the few career facts a weekly column can cite.

    Limits: a manager's career line, their current-season row, a handful of
    all-time records, the reigning champion and the all-time win leaders. The
    HOF is rebuilt before this script runs, so the numbers are current; if the
    file is missing or a build failed, the column simply runs without history.
    """
    try:
        hof = json.loads(HOF_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        print(f"[llm_commentary] no HOF context ({e})", file=sys.stderr)
        return None

    seasons = [s.get("season") for s in hof.get("seasons", []) if s.get("season")]
    latest = max(seasons) if seasons else None
    by_name = {m.get("name"): m for m in hof.get("managers", [])}

    career = {}
    for h in handles:
        m = by_name.get(h)
        if not m:
            continue
        career[h] = {
            "seasons_played": m.get("seasons"),
            "all_time_record": m.get("record"),
            "win_pct": round(m.get("pct", 0), 3),
            "titles": m.get("titles", []),
            "runner_ups": m.get("runner_ups", []),
            "playoff_apps": m.get("playoff_apps"),
            "best_finish": m.get("best_finish"),
            "worst_finish": m.get("worst_finish"),
            "career_ppg": m.get("ppg"),
            "best_score": m.get("best_score"),
            "longest_win_streak": m.get("streak_w"),
            "luck": round(m.get("luck", 0), 2),
            "trades": m.get("trades"),
        }

    current = {}
    for h in handles:
        for row in hof.get("resume", {}).get(h, []):
            if row.get("season") == latest:
                current[h] = {"season": latest, "record": row.get("record"),
                              "points_for": row.get("pf"), "result": row.get("result")}

    leaders = sorted((m for m in hof.get("managers", []) if m.get("name")),
                     key=lambda m: (-m.get("w", 0), -m.get("pct", 0)))[:3]

    return {
        "league_seasons_in_hof": len(seasons),
        "careers": career,
        "current_season": current,
        "reigning_champion": hof.get("reigning_champion"),
        "all_time_win_leaders": [
            {"manager": m["name"], "wins": m.get("w"), "record": m.get("record"),
             "titles": len(m.get("titles", []))} for m in leaders],
        "all_time_records": [
            {"record": r.get("label"), "value": r.get("value"),
             "holder": r.get("holder"), "when": r.get("detail")}
            for r in hof.get("records", [])[:max_records]],
        # Changes since the last published edition. Usually empty; when it is
        # not, the record book MUST be mentioned in the Tribune.
        "record_book_changes": hof.get("record_book_changes") or [],
        # Final edition: the season in review (champion, records broken,
        # bests and worsts, league-history comparisons).
        "season_recap": hof.get("season_recap"),
    }


def build_user_prompt(rankings: dict, site_cfg: dict, context: dict,
                      personal_bits: list[dict] | None = None,
                      hof: dict | None = None) -> str:
    season_type = rankings.get("season_type", "regular")
    wk = rankings.get("week")
    league_name = rankings.get("league", "the league")
    motw = rankings.get("matchup_of_week")

    rows = []
    for r in rankings["rankings"]:
        owner = (r.get("owner") or {}).get("display_name", "?")
        team  = (r.get("owner") or {}).get("team_name", "") or "(no team name)"
        rows.append({
            "rank":        r["rank"],
            "owner":       owner,
            "team":        team,
            "record":      f"{r['wins']}-{r['losses']}" + (f"-{r['ties']}" if r.get('ties') else ""),
            "points_for":  round(r["points_for"], 1),
            "power_score": round(r["power_score"], 1),
            "sos":         round(r.get("sos_factor", 1.0), 2),
        })

    motw_payload = _motw_payload(motw)

    # Lead with the week number explicitly. Models occasionally carry over
    # a previous league's week number if they ran just before this call
    # (e.g. KTC's Week 2 commentary bleeding into Fantrax's Week 1). Making
    # this the very first line of the user prompt forces the model to anchor
    # on it.
    week_header = f"THIS IS WEEK {wk} OF THE {season_type.upper()} SEASON.\n"
    if rankings.get("playoff"):
        week_header += (
            "PLAYOFF MODE: the regular season is over and the bracket is live. "
            "The `rankings` list is the FROZEN final regular-season table — cite it only as history. "
            "The story is `playoff`: seeds, byes, this week's games, and who is out.\n"
        )

    payload = {
        "league":              league_name,
        "season":              rankings.get("season"),
        "week":                wk,
        "season_type":         season_type,
        "is_opening":          all(r["wins"] == 0 and r["losses"] == 0 for r in rankings["rankings"]),
        "rankings":            rows,
        "matchup_of_week":     motw_payload,
        "commissioner_handle": site_cfg.get("commissioner_handle"),
    }

    # Playoff payload. `rankings` above is the frozen regular-season table;
    # `playoff` is the live story.
    playoff = rankings.get("playoff")
    if playoff:
        payload["rankings_frozen"] = True
        payload["rankings_frozen_at_week"] = rankings.get("final_rankings_week")
        payload["playoff"] = {
            "round":             playoff.get("round"),
            "rounds_total":      playoff.get("rounds_total"),
            "championship_week": playoff.get("championship_week"),
            "seeds": [
                {"seed": s["seed"], "team": s["team"], "record": s["record"],
                 "division": s["division"], "division_winner": s["division_winner"]}
                for s in playoff.get("seeds") or []
            ],
            "byes":       [b.get("team") for b in playoff.get("byes") or []],
            "games": [
                {"away": g["away"]["label"], "away_seed": g["away"].get("seed"),
                 "home": g["home"]["label"], "home_seed": g["home"].get("seed")}
                for g in playoff.get("games") or []
            ],
            "eliminated": [e.get("team") for e in playoff.get("eliminated") or []],
            "provisional": bool(playoff.get("provisional")),
        }
        _cons = playoff.get("consolation")
        if _cons:
            payload["playoff"]["consolation"] = {
                "label": _cons.get("label"),
                "stake": _cons.get("stake"),
                "stake_line": _cons.get("stake_line"),
                "games": [
                    {"away": g["away"]["label"], "home": g["home"]["label"]}
                    for g in _cons.get("games") or []
                ],
                "byes": _cons.get("byes") or [],
                "teams": [t.get("team") for t in _cons.get("teams") or []],
            }

    # Preview cards: the championship bracket's games this round, one blurb
    # and one Tribune pick each (playoff_previews built by power_rankings).
    previews = rankings.get("playoff_previews") or []
    if previews:
        def _pv_side(s):
            return {
                "team": s.get("team"), "name": s.get("name"),
                "record": s.get("record"),
                "projected_points": s.get("projected_points"),
                "key_players": [{"name": k.get("name"), "position": k.get("position"),
                                 "team": k.get("team"), "points": k.get("points")}
                                for k in s.get("key_players") or []],
            }

        payload["playoff_previews"] = [
            {
                "label": p.get("label"),
                "team_a": _pv_side(p.get("team_a") or {}),
                "team_b": _pv_side(p.get("team_b") or {}),
                "projected_spread": p.get("projected_spread"),
                "projected_favorite": p.get("projected_favorite"),
            }
            for p in previews
        ]

    # Last-week recap payload — pulled from rankings.json (built by
    # power_rankings._build_last_week_results from fetch_sleeper.py's
    # last_week_matchups). When present, the LLM uses it as the lede's
    # primary subject (last week's results, not this week's preview).
    # When absent (week 1, preseason, fetch failure), the LLM falls back
    # to recapping the standings shape — see SYSTEM_PROMPT "LEDE" rule.
    last_week = rankings.get("last_week_results")
    if last_week:
        payload["last_week_results"] = last_week

    # Personal bits: 0-2 short one-liners curated for variety. If the list
    # is empty, the model just calls the football.
    if personal_bits:
        payload["personal_bits"] = [
            {"about": bit.get("handles", []), "text": bit.get("text", "")}
            for bit in personal_bits
        ]

    # Hall of Fame history, rebuilt from Sleeper before this script runs. The
    # model may lean on it for weight and continuity but must not invent beyond
    # it, and it must never outrank the week's actual news.
    if hof:
        payload["hall_of_fame_history"] = hof

    # Season over: the final edition prints a season recap in place of the
    # Matchup of the Week.
    if rankings.get("season_over"):
        recap = (hof or {}).get("season_recap") if isinstance(hof, dict) else None
        if recap:
            payload["season_recap"] = recap
            week_header += (
                "SEASON OVER: the championship is decided and this is the final "
                "edition of the year. Lead with the season, not a preview. "
                "`season_recap` carries the champion, the records broken, the "
                "bests and worsts, and the league-history comparisons.\n"
            )

    return week_header + json.dumps(payload, indent=2)


def _motw_payload(motw):
    if not motw:
        return None
    payload = {
        "status": motw["status"],
        "team_a": motw["team_a"],
        "team_b": motw["team_b"],
    }
    # Projected spread — when no games have been played yet, this is the
    # only data the Tribune has to pick from. Pass it explicitly so the
    # LLM can produce a pick, and so the deterministic fallback can be
    # seeded with the right number.
    if "projected_spread" in motw:
        payload["projected_spread"]   = motw["projected_spread"]
        payload["projected_favorite"] = motw.get("projected_favorite")
    return payload


def extract_json(text: str) -> dict:
    """
    Extract the first valid JSON object from the response.

    Tolerates models that wrap JSON in ```json ... ``` fences despite the
    instruction. Also tolerates the model emitting TWO concatenated JSON
    objects (sometimes happens when the model splits its output mid-stream
    — first object has lede/motw_blurb/pick/rankings_blurb, second has
    by_the_numbers/closing). We parse the first valid object as the
    primary, then scan the rest of the response for additional top-level
    fields and merge them in.

    Returns the merged dict.
    """
    text = (text or "").strip()
    if not text:
        raise SystemExit("[llm_commentary] API returned empty content.")
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)

    decoder = json.JSONDecoder()
    # Try strict parsing first
    try:
        primary, end = decoder.raw_decode(text)
        leftover = text[end:].strip()
    except json.JSONDecodeError as e:
        # Fallback: scan for first balanced { ... } block (legacy behavior)
        start = text.find("{")
        if start == -1:
            raise SystemExit("[llm_commentary] no JSON object found in response.")
        depth = 0
        in_string = False
        escape = False
        end = -1
        for i in range(start, len(text)):
            ch = text[i]
            if escape:
                escape = False
                continue
            if ch == "\\":
                escape = True
                continue
            if ch == '"':
                in_string = not in_string
                continue
            if in_string:
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
        if end == -1:
            print("[llm_commentary] unbalanced braces. First 600 chars:", file=sys.stderr)
            print(text[:600], file=sys.stderr)
            raise SystemExit("[llm_commentary] could not find a balanced JSON object.")
        primary = json.loads(text[start:end])
        leftover = text[end:].strip()

    # If there's leftover content, scan it for additional JSON fields we
    # can merge into the primary object. The LLM occasionally emits a
    # second `{...}` containing by_the_numbers and closing.
    if leftover and leftover.startswith(","):
        leftover = "{" + leftover
    elif leftover and leftover.startswith("{"):
        pass
    elif leftover:
        # Try to wrap it in braces and parse
        leftover = "{" + leftover

    if leftover and leftover.startswith("{"):
        try:
            secondary, _ = decoder.raw_decode(leftover)
            if isinstance(secondary, dict):
                for k, v in secondary.items():
                    primary.setdefault(k, v)
        except json.JSONDecodeError:
            # Try the leftover as additional keys (not a full object)
            pass

    return primary


def _api_key(base_url: str, model: str = "") -> str:
    """Pick the credential that matches the endpoint."""
    if "deepseek" in base_url.lower() or model.lower().startswith("deepseek"):
        return os.environ.get("DEEPSEEK_API_KEY", "")
    return os.environ.get("MINIMAX_API_KEY", "")


def call_model(system: str, user: str, model: str, base_url: str, api_key: str,
               max_tokens: int = 1800) -> str:
    """
    Provider-aware completion call. Two shapes are supported:

    * Anthropic-compatible Messages API (MiniMax) — {base_url}/messages,
      top-level `system`, block-style message content, response.content[].text.
    * OpenAI-compatible Chat Completions (DeepSeek and anything else) —
      {base_url}/chat/completions, system as a message, response.choices[0].
      message.content.

    DeepSeek-flash is a reasoning model: it spends completion tokens thinking
    before it writes, so it needs a generous max_tokens or content comes back
    empty while finish_reason is still "stop".
    """
    base = base_url.rstrip("/")
    anthropic_style = "/anthropic" in base or base.endswith("/messages")

    if anthropic_style:
        body = json.dumps({
            "model": model,
            "max_tokens": max_tokens,
            "temperature": 0.85,
            "system": system,
            "messages": [{"role": "user", "content": [{"type": "text", "text": user}]}],
        }).encode("utf-8")
        url = f"{base}/messages"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "anthropic-version": "2023-06-01",
        }
    else:
        budget = max_tokens + 1500 if model.lower().startswith("deepseek") else max_tokens
        body = json.dumps({
            "model": model,
            "max_tokens": budget,
            "temperature": 0.85,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }).encode("utf-8")
        url = f"{base}/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }

    req = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            resp = json.loads(r.read())
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        print(f"[llm_commentary] HTTP {e.code} from {req.full_url}: {err_body[:500]}", file=sys.stderr)
        raise

    if anthropic_style:
        blocks = resp.get("content") or []
        content = "".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()
        stop_reason = resp.get("stop_reason")
    else:
        choice = (resp.get("choices") or [{}])[0]
        content = ((choice.get("message") or {}).get("content") or "").strip()
        stop_reason = choice.get("finish_reason")

    usage = resp.get("usage", {})
    print(f"[llm_commentary] model={model} stop_reason={stop_reason}  usage={usage}  "
          f"content_len={len(content)}", file=sys.stderr)
    if not content:
        print(f"[llm_commentary] empty content. Full response: {json.dumps(resp)[:500]}", file=sys.stderr)
        raise SystemExit("[llm_commentary] empty content")
    return content


# Backwards-compatible alias — older call sites and notes refer to call_minimax.
call_minimax = call_model


STUB_FALLBACK = {
    "lede": {
        "headline": "BOOM — Power Rankings",
        "deck":     "Stub fallback — live model did not run this edition.",
        "body":     "Alright, here's what we got. The Tribune's printing on a short bench this week, so you're getting the deterministic stub. Numbers in the tables below are real; the words around them are not. Coach'll fix it Tuesday.",
    },
    "motw_blurb":     "Stub fallback: live model did not run.",
    "pick": {
        "favorite": "—",
        "spread": 0,
        "blurb":   "[STUB — no LLM pick this edition; live model did not run]",
    },
    "rankings_blurb": "Stub fallback: rankings walk will be added back when the live model runs.",
    "by_the_numbers": [
        {"value": "12", "label": "Teams in the Hunt"},
        {"value": "?",  "label": "Top Power Score"},
        {"value": "?",  "label": "Cellar Power Score"},
        {"value": "?",  "label": "Week Number"},
    ],
    "closing": "That's the stub. Live model will be back Tuesday.",
}


def _team_label(team_row: dict) -> str:
    """Best display label for a rankings row."""
    o = team_row.get("owner") or {}
    return o.get("team_name") or o.get("display_name") or "Unknown"


def _owner_label(team_row: dict) -> str:
    o = team_row.get("owner") or {}
    return o.get("display_name") or ""


def build_dynamic_stub(rankings: dict) -> dict | None:
    """
    Build a deterministic stub commentary from the live rankings.json —
    same shape the live LLM produces, but with real Week-N data instead
    of frozen preseason lines. Used whenever MINIMAX_API_KEY is unset so
    the page reads current state until the live model runs.

    Returns None if rankings is too empty to write anything meaningful;
    caller should fall back to STUB_FALLBACK in that case.
    """
    rs = rankings.get("rankings") or []
    if not rs:
        return None
    week = rankings.get("week") or "?"
    top = rs[0]
    second = rs[1] if len(rs) > 1 else None
    bottom = rs[-1]
    second_last = rs[-2] if len(rs) > 1 else None

    top_team = _team_label(top)
    top_owner = _owner_label(top)
    top_record = f"{top.get('wins', 0)}-{top.get('losses', 0)}"
    top_pf = round(top.get("points_for") or 0, 1)
    top_power = round(top.get("power_score") or 0, 1)

    bottom_team = _team_label(bottom)
    bottom_record = f"{bottom.get('wins', 0)}-{bottom.get('losses', 0)}"
    bottom_pf = round(bottom.get("points_for") or 0, 1)

    second_team = _team_label(second) if second else None
    second_power = round((second or {}).get("power_score") or 0, 1) if second else None

    # Last-week recap — drives the lede when present (no LLM needed for
    # stub mode). Mirrors what the live model is told to do in the SYSTEM_PROMPT.
    last_week = rankings.get("last_week_results") or {}

    # --- Lede ---
    # If we have last-week results, the lede recaps THEM (top scorers,
    # biggest blowout, etc.) — never previews the MOTW (that's the box
    # below). If no last-week data (week 1, preseason, fetch failure),
    # fall back to standings shape.
    if last_week.get("results") or last_week.get("ties"):
        lw = last_week
        blowout = lw.get("biggest_blowout") or {}
        winner = blowout.get("winner")
        loser  = blowout.get("loser")
        margin = blowout.get("margin")
        top_scorer = lw["top_scorer"]["team"]
        top_score  = lw["top_scorer"]["points"]
        lw_week = lw.get("week", week - 1)
        upset = lw.get("biggest_upset")
        upset_str = (
            f" Big upset: #{upset['winner_rank']} {upset['winner']} took "
            f"down #{upset['loser_rank']} {upset['loser']}."
            if upset else ""
        )
        # Ties get their own sentence — a tied game is a result, and in
        # 2026-10-27's Week 7 the #1 and #12 teams tied at 120.88 each,
        # which is the kind of story the lede should lead with.
        ties = lw.get("ties") or []
        tie_strs = []
        for t in ties:
            tie_strs.append(
                f" And hold on — #{t.get('team_a_rank')} {t.get('team_a')} and "
                f"#{t.get('team_b_rank')} {t.get('team_b')} tied it up at "
                f"{t.get('points')} apiece. Dead heat."
            )
        tie_sentence = "".join(tie_strs)
        if winner and loser:
            headline = f"WEEK {week}, AND LAST WEEK WAS A MESS"
            deck = (
                f"{winner} dropped {margin} on {loser}. {top_scorer} led the "
                f"league at {top_score}. Twelve teams, week {lw_week} in the books."
            )
            body = (
                f"Alright, alright, here we are, week {week}. Let's talk about "
                f"week {lw_week} first, because it was something. {winner} put up "
                f"a beating — {margin} points on {loser}, bang-bang, no contest. "
                f"{top_scorer} was the headline scorer at {top_score}, top of "
                f"the whole league.{tie_sentence}{upset_str} "
                f"Now this week: {top_team} ({top_record}) sits at number one "
                f"with {top_pf} on the year. Twelve teams, one rung each. "
                f"Let's get into it."
            )
        else:
            # Every game tied — no blowout to report.
            headline = f"WEEK {week}, AND NOTHING WAS DECIDED"
            deck = (
                f"{top_scorer} led the league at {top_score}. "
                f"Twelve teams, week {lw_week} in the books."
            )
            body = (
                f"Alright, alright, here we are, week {week}. Let's talk about "
                f"week {lw_week} first, because it was something. "
                f"{top_scorer} was the headline scorer at {top_score}, top of "
                f"the whole league.{tie_sentence}{upset_str} "
                f"Now this week: {top_team} ({top_record}) sits at number one "
                f"with {top_pf} on the year. Twelve teams, one rung each. "
                f"Let's get into it."
            )
    elif second:
        headline = f"BOOM — Week {week}, and {top_team}'s on top"
        deck = (
            f"{top_team} ({top_record}) sits at #1 with {top_pf} points and a "
            f"{top_power} Power score. Twelve teams, one week in the books."
        )
        body = (
            f"Alright, alright, here we are, week {week}. {top_team} — that's "
            f"{top_owner or 'the top dog'} — sits at number one with a "
            f"{top_record} record and {top_pf} on the scoreboard. "
            f"{second_team} is right behind at #2 with a {second_power} "
            f"Power score, so don't get comfortable up there. "
            f"Bottom of the page: {bottom_team}, {bottom_record}, "
            f"{bottom_pf} points. Bang-bang. Let's get into it."
        )
    else:
        headline = f"BOOM — Week {week}, and {top_team}'s on top"
        deck = (
            f"{top_team} ({top_record}) sits at #1 with {top_pf} points. "
            f"Twelve teams, one rung each."
        )
        body = (
            f"Alright, here we go, week {week}. {top_team} at number one, "
            f"{top_record} on the year, {top_pf} points on the board. "
            f"Twelve teams, one rung each. Bang-bang."
        )

    # --- MOTW blurb (uses the existing derived motw_blurb from main() if
    # we ever want to move it here; for now, derive inline) ---
    motw = rankings.get("matchup_of_week") or {}
    motw_blurb = ""
    if motw.get("team_a") and motw.get("team_b"):
        ta = motw["team_a"]; tb = motw["team_b"]
        ta_team = ta.get("team") or ta.get("name") or _team_label({"owner": {}})
        tb_team = tb.get("team") or tb.get("name") or _team_label({"owner": {}})
        ta_rank = ta.get("rank", "?"); tb_rank = tb.get("rank", "?")
        ta_proj = ta.get("projected_points"); tb_proj = tb.get("projected_points")
        if isinstance(ta_proj, (int, float)) and isinstance(tb_proj, (int, float)):
            motw_blurb = (
                f"BOOM — {ta_team} (#{ta_rank}) at {round(ta_proj,1)} projected "
                f"and {tb_team} (#{tb_rank}) at {round(tb_proj,1)}. "
                f"Big board at the top, somebody's gotta blink. We'll see who Sunday."
            )
        else:
            motw_blurb = (
                f"BOOM — {ta_team} (#{ta_rank}) and {tb_team} (#{tb_rank}), "
                f"and this is the one the Tribune's watching. Big board at the "
                f"top, somebody's gotta blink. We'll see who Sunday."
            )

    # --- Rankings blurb ---
    if second_last:
        second_last_team = _team_label(second_last)
        second_last_record = f"{second_last.get('wins', 0)}-{second_last.get('losses', 0)}"
        rankings_blurb = (
            f"Now watch this — {top_team} at number one, "
            f"{second_team} at two, and {second_last_team} at eleven ({second_last_record}). "
            f"{bottom_team} at the bottom ({bottom_record}). "
            f"It's a long season. Twelve teams, only one trophy, and a lot of "
            f"tape to watch between now and December."
        )
    else:
        rankings_blurb = (
            f"Now watch this — {top_team} at number one, "
            f"{bottom_team} at the bottom. It's a long season, and the board's "
            f"gonna move every Tuesday. Twelve teams, only one trophy."
        )

    # --- By the numbers ---
    # Pull from this week's actual data so the boxes vary. Priority:
    #   1. Last-week recap stats (top scorer, blowout margin, etc.)
    #   2. Standings shape (top PF, biggest PF-per-game)
    #   3. League-format reminders (half-PPR + IDP scoring)
    # Never default to the boring "Top Power / Cellar Power / Teams /
    # Week Number" labels — those are the stub-of-last-resort shape.
    by_the_numbers = []
    if last_week.get("top_scorer"):
        ts = last_week["top_scorer"]
        by_the_numbers.append({
            "value": str(ts["points"]),
            "label": f"Top Scorer Wk {last_week.get('week', week - 1)}",
        })
    if last_week.get("biggest_blowout") and len(by_the_numbers) < 4:
        bb = last_week["biggest_blowout"]
        by_the_numbers.append({
            "value": str(bb["margin"]),
            "label": "Blowout Margin",
        })
    if last_week.get("biggest_upset") and len(by_the_numbers) < 4:
        up = last_week["biggest_upset"]
        by_the_numbers.append({
            "value": f"#{up['winner_rank']}",
            "label": f"Upset: Beat #{up['loser_rank']}",
        })
    # Tied games get their own box — it's a distinct result shape and a
    # fresh label, so it beats padding with a generic standings stat.
    if last_week.get("ties") and len(by_the_numbers) < 4:
        t = last_week["ties"][0]
        by_the_numbers.append({
            "value": str(t["points"]),
            "label": f"Tied Game: #{t.get('team_a_rank')} v #{t.get('team_b_rank')}",
        })
    # Fill remaining slots with standings-shape stats if needed
    if len(by_the_numbers) < 4 and rs:
        top_pfpg = round(top.get("pf_per_game") or 0, 1)
        by_the_numbers.append({
            "value": str(top_pfpg),
            "label": "Top PF/Game",
        })
    if len(by_the_numbers) < 4:
        by_the_numbers.append({"value": "0.5", "label": "Half-PPR / Catch"})
    if len(by_the_numbers) < 4:
        by_the_numbers.append({"value": "IDP", "label": "Defenders Score"})
    while len(by_the_numbers) < 4:
        by_the_numbers.append({"value": str(week), "label": "Week"})

    # --- Closing ---
    closing = (
        f"That's week {week}, folks. Same couch, same friends, next Tuesday. BOOM."
    )

    out = {
        "lede": {"headline": headline, "deck": deck, "body": body},
        "rankings_blurb": rankings_blurb,
        "by_the_numbers": by_the_numbers,
        "closing": closing,
    }
    if motw_blurb:
        out["motw_blurb"] = motw_blurb
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rankings",        default="rankings.json")
    ap.add_argument("--config",          default="config.json")
    ap.add_argument("--league-context",  default="league_context.json")
    ap.add_argument("--out",             default="commentary.json")
    ap.add_argument("--dry-run",         action="store_true",
                    help="Skip the API call and write a stub commentary file.")
    args = ap.parse_args()

    rankings = json.loads(Path(args.rankings).read_text())
    cfg      = json.loads(Path(args.config).read_text())
    llm_cfg  = cfg.get("llm", {})
    context  = load_league_context(Path(".").resolve())

    personal_bits_count = int(llm_cfg.get("personal_bits", 0))
    chosen_bits = pick_personal_bits(context, rankings, n=personal_bits_count) if personal_bits_count > 0 else []
    if chosen_bits:
        handles = [h for b in chosen_bits for h in b.get("handles", [])]
        print(f"[llm_commentary] picked {len(chosen_bits)} personal bit(s) — about: {handles}", file=sys.stderr)
    # Hall of Fame history — the cron rebuilds hof.json before this step, so the
    # career lines arrive current. Every manager in this week's table gets a
    # career entry; the model decides whether any of it earns a sentence.
    hof_handles = []
    for r in rankings.get("rankings", []):
        h = (r.get("owner") or {}).get("display_name")
        if h and h not in hof_handles:
            hof_handles.append(h)
    hof_ctx = load_hof_context(hof_handles)
    if hof_ctx:
        print(f"[llm_commentary] HOF context: {len(hof_ctx['careers'])} career(s), "
              f"{len(hof_ctx['all_time_records'])} record(s), "
              f"reigning champion {hof_ctx.get('reigning_champion')}", file=sys.stderr)

    user_prompt = build_user_prompt(rankings, cfg, context, personal_bits=chosen_bits,
                                    hof=hof_ctx)

    llm_key = _api_key(llm_cfg.get("base_url", ""), llm_cfg.get("model", ""))
    if args.dry_run or not llm_key:
            # Dynamic stub first: build a real-data stub from rankings.json so
            # the page reads current state instead of frozen preseason lines.
            # STUB_FALLBACK only fires if the dynamic builder can't read the
            # rankings at all (e.g. data.json corruption).
            stub = build_dynamic_stub(rankings) or dict(STUB_FALLBACK)
            # motw_blurb: the dynamic builder already sets this from the live
            # matchup_of_week. Don't overwrite it.
            # Find the original pick (might be set by user before stub returned).
            if not isinstance(stub.get("pick"), dict) or not stub["pick"].get("favorite") or stub["pick"]["favorite"] == "—":
                stub["pick"] = _fallback_pick(rankings, stub) or stub.get("pick", STUB_FALLBACK["pick"])
            Path(args.out).write_text(json.dumps(stub, indent=2))
            print(f"[llm_commentary] wrote {args.out} (stub, no API key for "
                  f"{llm_cfg.get('model')}) — pick filled from projections")
            return

    raw = call_model(
            system=SYSTEM_PROMPT,
            user=user_prompt,
            model=llm_cfg.get("model", "deepseek-flash"),
            base_url=llm_cfg.get("base_url", "https://api.deepseek.com/v1").rstrip("/"),
            api_key=llm_key,
            max_tokens=llm_cfg.get("max_tokens", 1800),
        )
    commentary = extract_json(raw)

    # Retry on partial output OR extract_json failure. The model sometimes
    # splits its JSON into two concatenated objects (extract_json merges
    # them in best-effort but the result can still be missing fields like
    # by_the_numbers or closing). Occasionally extract_json itself fails
    # entirely on unbalanced/truncated output. Retrying with a slightly
    # higher max_tokens gives the model headroom to emit a single clean
    # object. 3 attempts max — covers most non-determinism without
    # blowing the cron budget.
    def _field_count(c):
        return len([k for k in c if c.get(k)]) if isinstance(c, dict) else 0

    expect_previews = bool(rankings.get("playoff_previews"))
    expect_recap = bool(rankings.get("season_over"))

    def _needs_retry(c):
        if _field_count(c) < 5:
            return True
        if expect_recap and not (isinstance(c, dict)
                                 and isinstance(c.get("recap_blurb"), str)
                                 and c["recap_blurb"].strip()):
            return True
        # A playoff edition needs a blurb + pick per preview card; the model
        # sometimes emits the six base fields and forgets preview_blurbs.
        if expect_previews and not (isinstance(c, dict) and c.get("preview_blurbs")):
            return True
        return False

    if _needs_retry(commentary):
        for attempt in range(1, 3):
            print(f"[llm_commentary] partial output ({len(commentary) if isinstance(commentary, dict) else 0} keys: {list(commentary.keys()) if isinstance(commentary, dict) else commentary}), retrying (attempt {attempt}/2)...", file=sys.stderr)
            try:
                raw2 = call_model(
                    system=SYSTEM_PROMPT,
                    user=user_prompt,
                    model=llm_cfg.get("model", "deepseek-flash"),
                    base_url=llm_cfg.get("base_url", "https://api.deepseek.com/v1").rstrip("/"),
                    api_key=llm_key,
                    max_tokens=llm_cfg.get("max_tokens", 1800) + 200,
                )
                retry = extract_json(raw2)
                if _field_count(retry) > _field_count(commentary):
                    commentary = retry
                if not _needs_retry(commentary):
                    break
            except Exception as ex:
                print(f"[llm_commentary] retry {attempt} failed: {ex}", file=sys.stderr)

    # Validate: only `lede` is mandatory. The LLM may end_turn early
    # if it judges the body is long enough; missing optional fields
    # are gracefully suppressed by the template rather than triggering
    # a full stub fallback (which is jarring — losing the LLM's actual
    # lede and pick because closing didn't get written).
    if not commentary.get("lede") or not isinstance(commentary.get("lede"), dict):
        print(f"[llm_commentary] lede missing or not a dict. Falling back to stub.", file=sys.stderr)
        print(f"[llm_commentary] Got keys: {list(commentary.keys())}", file=sys.stderr)
        commentary = STUB_FALLBACK

    # Sanity-check the pick: if it's malformed, drop it (template hides
    # the box if pick.favorite is empty) but keep the rest of the
    # commentary. Don't fall back to stub for one bad field.
    pk = commentary.get("pick")
    if isinstance(pk, dict):
        if not pk.get("favorite") or not isinstance(pk.get("spread"), (int, float)):
            print(f"[llm_commentary] pick malformed: {pk}. Dropping pick.", file=sys.stderr)
            commentary["pick"] = None
    elif pk is None:
        # LLM omitted the pick — fill it in deterministically from the
        # projected spread in rankings.json so the Tribune never goes
        # without a betting line.
        commentary["pick"] = _fallback_pick(rankings, commentary)
    else:
        # Unexpected type
        commentary["pick"] = None

    # If the LLM also left pick=null for any reason, also fill from fallback
    if commentary.get("pick") is None:
        commentary["pick"] = _fallback_pick(rankings, commentary)

    # Preview cards (playoff bracket): each needs a blurb and a pick. Fill
    # whatever the model left out from the projections so a card is never
    # published half-dressed.
    commentary["preview_blurbs"] = _normalise_preview_blurbs(
        commentary.get("preview_blurbs"), rankings)

    # Deterministic score check: the model sometimes substitutes the
    # biggest_blowout MARGIN for a team's score (2026-11-03, Week 9:
    # "steamrolled Team DougC 102.8-89.1" when 102.8 was the margin and
    # the real line was 191.9-89.1). Retry once, then hard-repair any
    # pair that still matches no real game — a wrong score on the page
    # is worse than a mechanically corrected one.
    bad_scores = check_scores(commentary, rankings)
    if bad_scores and os.environ.get("MINIMAX_API_KEY"):
        print(f"[llm_commentary] lede scores match no real game: {bad_scores}. Retrying.", file=sys.stderr)
        try:
            raw3 = call_minimax(
                system=SYSTEM_PROMPT,
                user=user_prompt
                     + "\n\nNOTE: every game score you quote MUST be copied exactly "
                       "from last_week_results.results[].winner_points and loser_points. "
                       "The 'margin' field in biggest_blowout/closest_game is a POINT "
                       "DIFFERENCE, never a team's score.",
                model=llm_cfg.get("model", "MiniMax-M3"),
                base_url=llm_cfg.get("base_url", "https://api.minimax.io/anthropic/v1").rstrip("/"),
                api_key=os.environ["MINIMAX_API_KEY"],
                max_tokens=llm_cfg.get("max_tokens", 1800) + 200,
            )
            retry = extract_json(raw3)
            if isinstance(retry, dict) and retry.get("lede") and not check_scores(retry, rankings):
                commentary = retry
                print("[llm_commentary] score retry succeeded.", file=sys.stderr)
        except Exception as ex:
            print(f"[llm_commentary] score retry failed: {ex}", file=sys.stderr)

    lede = commentary.get("lede")
    if isinstance(lede, dict):
        for field in ("body", "deck", "headline"):
            if isinstance(lede.get(field), str):
                fixed_text, repairs = repair_score_pairs(lede[field], rankings)
                if repairs:
                    print(f"[llm_commentary] repaired scores in lede.{field}: {repairs}", file=sys.stderr)
                    lede[field] = fixed_text
        remaining = check_scores(commentary, rankings)
        if remaining:
            print(f"[llm_commentary] WARNING scores still unmatched after repair: {remaining}", file=sys.stderr)

    Path(args.out).write_text(json.dumps(commentary, indent=2))
    print(f"[llm_commentary] wrote {args.out} (from API)")


def _fmt_pts(v) -> str:
    """Format fantasy points the way the commentary does: 191.88 -> '191.9'."""
    s = f"{round(float(v), 1):.1f}"
    return s


_SCORE_PAIR_RE = re.compile(
    r"(\d{1,3}(?:\.\d+)?)\s*[-\u2013\u2014]\s*(\d{1,3}(?:\.\d+)?)"
)


def _real_pairs(rankings: dict) -> list[tuple[float, float, str, str]]:
    """(winner_pts, loser_pts, winner, loser) for last week's completed games."""
    lw = rankings.get("last_week_results") or {}
    out = []
    for r in lw.get("results") or []:
        try:
            out.append((
                round(float(r["winner_points"]), 1),
                round(float(r["loser_points"]), 1),
                (r.get("winner") or "").strip(),
                (r.get("loser") or "").strip(),
            ))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _pair_matches(a: float, b: float, real) -> bool:
    for wp, lp, _, _ in real:
        if abs(a - wp) <= 0.15 and abs(b - lp) <= 0.15:
            return True
        if abs(a - lp) <= 0.15 and abs(b - wp) <= 0.15:
            return True
    return False


def repair_score_pairs(text: str, rankings: dict) -> tuple[str, list[str]]:
    """Fix 'X-Y' score pairs in retrospective prose that don't match any real game.

    The model reliably confuses the `biggest_blowout.margin` value with a team's
    score (2026-11-03, KTC Week 9: wrote "steamrolled Team DougC 102.8-89.1"
    where 102.8 was the margin and the real line was 191.9-89.1).

    Strategy: for any pair that matches no actual result, find the nearest team
    name mentioned before it, look up that team's real game, and rewrite the pair
    preserving orientation (winner-loser vs loser-winner is inferred from which
    side the second number matches).
    """
    real = _real_pairs(rankings)
    issues: list[str] = []
    if not real or not isinstance(text, str):
        return text, issues

    names: list[tuple[str, tuple[float, float, str, str]]] = []
    for wp, lp, w, l in real:
        if w:
            names.append((w.lower(), (wp, lp, w, l)))
        if l:
            names.append((l.lower(), (wp, lp, w, l)))

    def _sub(m: re.Match) -> str:
        a, b = float(m.group(1)), float(m.group(2))
        # Skip records (3-0) and anything that isn't a fantasy score.
        if a < 30 or b < 30:
            return m.group(0)
        if _pair_matches(a, b, real):
            return m.group(0)

        prefix = text[: m.start()].lower()
        nearest = None
        best_pos = -1
        for name, r in names:
            pos = prefix.rfind(name)
            if pos > best_pos:
                best_pos, nearest = pos, r
        if nearest is None:
            issues.append(f"score {m.group(0)} matches no game and no team was near enough to repair")
            return m.group(0)

        wp, lp, wname, lname = nearest
        # Preserve the orientation the sentence used.
        if abs(b - lp) <= 0.5:
            fixed = f"{_fmt_pts(wp)}-{_fmt_pts(lp)}"
        elif abs(b - wp) <= 0.5:
            fixed = f"{_fmt_pts(lp)}-{_fmt_pts(wp)}"
        else:
            fixed = f"{_fmt_pts(wp)}-{_fmt_pts(lp)}"
        issues.append(
            f"score {m.group(0)} -> {fixed} (nearest team: {wname} vs {lname})"
        )
        return fixed

    return _SCORE_PAIR_RE.sub(_sub, text), issues


def check_scores(commentary: dict, rankings: dict) -> list[str]:
    """Return every score pair in the lede that matches no real result."""
    lede = commentary.get("lede") or {}
    if not isinstance(lede, dict):
        return []
    real = _real_pairs(rankings)
    if not real:
        return []
    bad = []
    for field in ("body", "deck", "headline"):
        text = lede.get(field) or ""
        for m in _SCORE_PAIR_RE.finditer(text):
            a, b = float(m.group(1)), float(m.group(2))
            if a < 30 or b < 30:
                continue
            if not _pair_matches(a, b, real):
                bad.append(f"{field}: {m.group(0)}")
    return bad


def _normalise_preview_blurbs(blurbs, rankings: dict) -> list:
    """One {label, blurb, pick} per playoff preview, in rankings order.

    The model is asked for both; anything it leaves out is filled from the
    projections (favourite = higher projected total) so a card is never
    published with a blank line or no pick.
    """
    previews = (rankings or {}).get("playoff_previews") or []
    if not previews:
        return []
    by_label = {}
    if isinstance(blurbs, list):
        for b in blurbs:
            if isinstance(b, dict) and b.get("label"):
                by_label[str(b["label"]).strip().lower()] = b
    out = []
    for i, p in enumerate(previews):
        a, b = p.get("team_a") or {}, p.get("team_b") or {}
        got = by_label.get(str(p.get("label") or "").strip().lower()) or {}
        if not got and isinstance(blurbs, list) and i < len(blurbs) and isinstance(blurbs[i], dict):
            got = blurbs[i]
        pa, pb = a.get("projected_points"), b.get("projected_points")
        fav_side = p.get("projected_favorite")
        if fav_side not in ("team_a", "team_b"):
            fav_side = "team_a" if (pa or 0) >= (pb or 0) else "team_b"
        fav = a if fav_side == "team_a" else b
        spread = p.get("projected_spread")
        if not isinstance(spread, (int, float)) or not spread:
            spread = 3.0
        spread = float(spread)
        fav_name = fav.get("team") or fav.get("name") or fav_side

        blurb = got.get("blurb") if isinstance(got.get("blurb"), str) else ""
        if len(blurb.strip()) < 20:
            blurb = (
                f"{a.get('team')} ({a.get('record')}) meet {b.get('team')} ({b.get('record')}) "
                f"for a place in the next round. The projections make {fav_name} the side to "
                f"beat, by {spread:.1f}."
            )
        pick = got.get("pick") if isinstance(got.get("pick"), dict) else {}
        pfav = pick.get("favorite")
        if not isinstance(pfav, str) or not pfav.strip():
            pfav = fav_name
        pspread = pick.get("spread")
        if not isinstance(pspread, (int, float)):
            pspread = -spread if pfav.strip().lower() == str(fav_name).strip().lower() else spread
        pblurb = pick.get("blurb") if isinstance(pick.get("blurb"), str) else ""
        if len(pblurb.strip()) < 10:
            pblurb = f"The Tribune takes {pfav} to advance."
        out.append({"label": p.get("label"), "blurb": blurb.strip(),
                    "pick": {"favorite": pfav.strip(), "spread": pspread, "blurb": pblurb.strip()}})
    return out


def _fallback_pick(rankings: dict, commentary: dict) -> dict | None:
    """
    Build a deterministic pick from the projected spread in rankings.json
    when the LLM omits the pick or returns a malformed one. Favorite gets
    a negative spread (Vegas convention), underdog gets positive. Blurb is
    a short Madden-voice stub.

    If the projected spread is 0 or missing (e.g. tied projections early
    in the week), fall back to picking the higher-ranked team (team_a) with
    a small synthetic favorite spread of 3 — never return None. The Tribune
    editorial policy ships a deterministic placeholder rather than an empty
    box, so the Tribune Pick section must always have a real team in it.
    """
    motw = (rankings or {}).get("matchup_of_week") or {}
    if not motw or not (motw.get("team_a") and motw.get("team_b")):
        return None
    spread_raw = motw.get("projected_spread")
    if not isinstance(spread_raw, (int, float)) or spread_raw == 0:
        # Tie or no projections — synthesize a small favorite line.
        spread = 3.0
        fav_side = "team_a"
    else:
        spread = float(spread_raw)
        fav_side = motw.get("projected_favorite") or (
            "team_a" if spread >= 0 else "team_b"
        )
    fav = motw.get(fav_side) or {}
    under_side = "team_b" if fav_side == "team_a" else "team_a"
    under = motw.get(under_side) or {}
    fav_name = fav.get("team") or fav.get("name") or fav_side
    under_name = under.get("team") or under.get("name") or under_side
    return {
        "favorite": fav_name,
        "spread": -round(spread, 2),  # favorite is negative (Vegas)
        "blurb": f"BOOM — {fav_name} lays {round(spread, 1)} on the road against {under_name}. Tribune calls it straight up. Cook the books.",
    }


if __name__ == "__main__":
    main()