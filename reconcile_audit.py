import json
import os
from pathlib import Path

ROOT = Path(".")
MAP_PATH = ROOT / "season_division_map.json"
DATA_PATH = ROOT / "knbl_dashboard_data.json"
REG_PATH = ROOT / "player_registry.json"
REPORT_PATH = ROOT / "reconciliation_report.json"

STRICT = os.getenv("KNBL_STRICT_RECONCILE", "0") == "1"


def load_json(path: Path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def main():
    div_map = load_json(MAP_PATH, {})
    aliases = {k.strip().lower(): v for k, v in div_map.get("aliases", {}).items()}
    teams_cfg = div_map.get("teams", {})
    transitions = div_map.get("multi_season_transitions", {})

    dashboard = load_json(DATA_PATH, {})
    registry = load_json(REG_PATH, {})

    issues = {
        "unmapped_division": [],
        "alias_drift": [],
        "missing_by_year": [],
        "gp_drift_vs_games": [],
        "cross_division_duplicates": [],
        "pts_drift_vs_by_year": [],
        "missing_from_registry": [],
    }
    multi_season_moves = []

    players = dashboard.get("players", [])
    reg_keys = set(registry.keys()) if isinstance(registry, dict) else set()

    # Track per-(team, player) divisions across years and within the same year
    seen_player_divs = {}
    seen_player_year_divs = {}

    for p in players:
        player_name = (p.get("player") or p.get("name") or "").strip().lower()
        team_raw = (p.get("team") or "").strip()
        div = (p.get("division") or "").strip()
        by_year = p.get("by_year") or {}

        team_lower = team_raw.lower()
        if team_lower in aliases:
            issues["alias_drift"].append({
                "team": team_raw,
                "canonical_team": aliases[team_lower],
                "player": player_name,
            })
            canon_team = aliases[team_lower]
        else:
            canon_team = team_raw

        allowed = set((teams_cfg.get(canon_team) or {}).get("allowed_divisions") or [])
        if div and allowed and div not in allowed:
            issues["unmapped_division"].append({
                "team": canon_team,
                "player": player_name,
                "division": div,
                "allowed_divisions": sorted(allowed),
            })

        if reg_keys and player_name and player_name not in reg_keys:
            issues["missing_from_registry"].append({
                "team": canon_team,
                "player": player_name,
            })

        key_all = (canon_team, player_name)
        seen_player_divs.setdefault(key_all, set()).add(div)

        if isinstance(by_year, dict) and by_year:
            for yr, yr_stats in by_year.items():
                yr_div = (yr_stats.get("division") or div).strip()
                key_yr = (str(yr), canon_team, player_name)
                seen_player_year_divs.setdefault(key_yr, set()).add(yr_div)
        else:
            key_yr = ("unknown", canon_team, player_name)
            seen_player_year_divs.setdefault(key_yr, set()).add(div)

    # Same-season conflicts (blocking)
    for (yr, team, player), divs in sorted(seen_player_year_divs.items()):
        divs_clean = sorted(d for d in divs if d)
        if len(divs_clean) > 1:
            issues["cross_division_duplicates"].append({
                "year": yr,
                "team": team,
                "player": player,
                "divisions": divs_clean,
            })

    # Multi-season cross-division history (informational if mapped in transitions)
    for (team, player), divs in sorted(seen_player_divs.items()):
        divs_clean = sorted(d for d in divs if d)
        if len(divs_clean) > 1:
            t_cfg = transitions.get(team)
            if t_cfg:
                multi_season_moves.append({
                    "team": team,
                    "player": player,
                    "divisions": divs_clean,
                    "status": t_cfg.get("status", "mapped_transition"),
                })

    report = {
        "summary": {k: len(v) for k, v in issues.items()},
        "multi_season_moves_count": len(multi_season_moves),
        "issues": issues,
        "multi_season_moves": multi_season_moves,
    }
    REPORT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print("Reconciliation summary:", json.dumps(report["summary"]))

    blocking_count = sum(
        len(v) for k, v in issues.items() if k != "missing_from_registry"
    )
    if STRICT and blocking_count > 0:
        raise SystemExit(f"Strict reconciliation failed with {blocking_count} blocking issues.")


if __name__ == "__main__":
    main()
