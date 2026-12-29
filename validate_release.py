import json
import sys
from pathlib import Path

def main():
    rel_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("release_2026-12-25")
    guard = json.loads(Path("release_guardrails.json").read_text(encoding="utf-8"))
    dash = json.loads((rel_dir / "knbl_dashboard_data.json").read_text(encoding="utf-8"))
    reg = json.loads((rel_dir / "player_registry.json").read_text(encoding="utf-8"))

    errors = []
    players = dash.get("players", [])
    games = dash.get("games", [])

    # 1. Division 1 roster counts
    for team, expected in guard["targets"].items():
        actual = len({
            p.get("player")
            for p in players
            if team in str(p.get("team", "")).upper()
            and "DIV" in str(p.get("division", "")).upper()
        })
        if actual != expected:
            errors.append(f"Roster mismatch for {team}: expected {expected}, got {actual}")

    # 2. Key merged GP & zero-minute holds
    by_name = {str(p.get("player")): p for p in players}
    for name, checks in guard["expected_players"].items():
        row = by_name.get(name)
        if not row:
            errors.append(f"Missing expected player: {name}")
        elif row.get("gp") != checks["gp"]:
            errors.append(f"{name} GP mismatch: expected {checks['gp']}, got {row.get('gp')}")

    for hold in guard["zero_minute_holds"]:
        row = by_name.get(hold["player"])
        if not row or row.get("gp", 0) != 0 or row.get("min_sec", 0) != 0:
            errors.append(f"Zero-minute hold failed for {hold['player']} ({hold['team']})")

    # 3. Playoff row count & forbidden playoff games
    playoff_rows = sum(1 for g in games if g.get("stage") == "playoffs")
    if playoff_rows != guard["expected_playoffs_rows"]:
        errors.append(f"Playoff rows mismatch: expected {guard['expected_playoffs_rows']}, got {playoff_rows}")

    for rule in guard["forbidden_playoff_games"]:
        bad = [
            g for g in games
            if g.get("date") == rule["date"]
            and rule["division"].upper() in str(g.get("division", "")).upper()
            and {str(g.get("team", "")).upper(), str(g.get("opponent", "")).upper()} == {t.upper() for t in rule["teams"]}
            and g.get("stage") == "playoffs"
        ]
        if bad:
            errors.append(f"Forbidden playoff tag on {rule['date']} ({len(bad)} rows)")

    # 4. Basic registry sanity
    if not isinstance(reg, (dict, list)) or len(reg) == 0:
        errors.append("player_registry.json is empty or invalid")
    # 5. Zero-minute GP & DNP stat invariants
    hold_names = {h["player"] for h in guard.get("zero_minute_holds", [])}
    for p in players:
        mins = p.get("min_sec") or 0
        gp = p.get("gp") or 0
        name = str(p.get("player", ""))
        if mins == 0 and gp > 0 and name not in hold_names:
            errors.append(f"Zero-minute GP leak: {name} has gp={gp} with min_sec=0")

    stat_keys = ("pts", "reb", "ast", "stl", "blk", "to", "fga", "fta")
    for g in games:
        mins = g.get("min_sec") or 0
        if mins == 0:
            if any((g.get(k) or 0) != 0 for k in stat_keys):
                errors.append(f"Zero-minute game has stats: {g.get('date')} {g.get('player')}")
            else:
                errors.append(f"Pure DNP leaked into games: {g.get('date')} {g.get('player')}")


    # 6. Splits vs. totals parity (matches all/regular/playoffs schema)
    for row in players:
        gp = row.get("gp") or 0
        splits = row.get("splits") or {}
        reg_gp = (splits.get("regular") or {}).get("gp") or 0
        ply_gp = (splits.get("playoffs") or {}).get("gp") or 0
        all_gp = (splits.get("all") or {}).get("gp") or 0
        split_gp = max(reg_gp + ply_gp, all_gp)
        if gp > 0 and split_gp == 0:
            errors.append(f"Splits parity leak: {row.get('player')} has gp={gp} with 0 split GP")

    if errors:
        print("VALIDATION FAILED:")
        for e in errors:
            print(" -", e)
        sys.exit(1)

    print(f"OK: {rel_dir} passed all checks (playoffs={playoff_rows}, players={len(players)}, games={len(games)})")

if __name__ == "__main__":
    main()
