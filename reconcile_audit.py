import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_JSON = BASE_DIR / "knbl_dashboard_data.json"
REGISTRY_JSON = BASE_DIR / "player_registry.json"
REPORT_JSON = BASE_DIR / "reconciliation_report.json"


def norm_name(val: str) -> str:
    s = re.sub(r"\s*\(c\)\s*$", "", str(val or ""), flags=re.I)
    return re.sub(r"\s+", " ", s).strip().lower()


def norm_team(val: str) -> str:
    s = re.sub(r"\s*\([^)]*\)", "", str(val or ""))
    return re.sub(r"\s+", " ", s).strip().upper()


def main() -> int:
    if not DATA_JSON.exists():
        print(f"ERROR: missing {DATA_JSON}", file=sys.stderr)
        return 1

    data = json.loads(DATA_JSON.read_text(encoding="utf-8"))
    players = data.get("players") or []
    games = data.get("games") or []

    game_gp_by_key = defaultdict(set)
    for g in games:
        yr = str(g.get("year") or "Unknown")
        tm = norm_team(g.get("team"))
        pl = norm_name(g.get("player"))
        dt = str(g.get("date") or "")[:10]
        stage = str(g.get("stage") or "regular").lower()
        opp = norm_team(g.get("opponent"))
        game_gp_by_key[(yr, tm, pl)].add((dt, stage, opp))

    issues = {
        "unmapped_division": [],
        "missing_by_year": [],
        "gp_drift_vs_games": [],
        "cross_division_duplicates": [],
        "pts_drift_vs_by_year": [],
        "missing_from_registry": [],
    }

    seen_player_divs = defaultdict(set)
    for p in players:
        tm = norm_team(p.get("team"))
        pl = norm_name(p.get("player"))
        div = str(p.get("division") or "").strip()
        by_year = p.get("by_year") or {}

        if not div or div.lower() == "unmapped":
            issues["unmapped_division"].append({"player": p.get("player"), "team": tm, "division": div})
        if not by_year:
            issues["missing_by_year"].append({"player": p.get("player"), "team": tm, "division": div})

        seen_player_divs[(tm, pl)].add(div)

        by_yr_pts_sum = 0.0
        for yr, buckets in by_year.items():
            yr_s = str(yr)
            all_b = (buckets or {}).get("all") or {}
            b_gp = int(all_b.get("gp") or 0)
            by_yr_pts_sum += float(all_b.get("pts") or 0)
            g_gp = len(game_gp_by_key.get((yr_s, tm, pl), ()))
            if g_gp and abs(b_gp - g_gp) > 0:
                issues["gp_drift_vs_games"].append({
                    "player": p.get("player"), "team": tm, "year": yr_s,
                    "bucket_gp": b_gp, "games_gp": g_gp,
                })

        all_pts = float(((p.get("splits") or {}).get("all") or {}).get("pts") or p.get("pts") or 0)
        if by_yr_pts_sum and abs(all_pts - by_yr_pts_sum) > 1.5:
            issues["pts_drift_vs_by_year"].append({
                "player": p.get("player"), "team": tm,
                "splits_pts": all_pts, "by_year_pts": round(by_yr_pts_sum, 1),
            })

    issues["cross_division_duplicates"] = [
        {"team": tm, "player": pl, "divisions": sorted(divs)}
        for (tm, pl), divs in seen_player_divs.items()
        if len(divs) > 1
    ]

    if REGISTRY_JSON.exists():
        reg = json.loads(REGISTRY_JSON.read_text(encoding="utf-8"))
        entries = reg.get("players") if isinstance(reg, dict) else reg
        present = {(norm_team(p.get("team")), norm_name(p.get("player"))) for p in players}
        if isinstance(entries, list):
            for r in entries:
                if not isinstance(r, dict):
                    continue
                key = (norm_team(r.get("team")), norm_name(r.get("player")))
                if key[0] and key[1] and key not in present:
                    issues["missing_from_registry"].append({"team": key[0], "player": r.get("player")})

    summary = {k: len(v) for k, v in issues.items()}
    REPORT_JSON.write_text(json.dumps({"summary": summary, "issues": issues}, indent=2), encoding="utf-8")
    print("Reconciliation summary:", summary)

    strict = os.environ.get("KNBL_STRICT_RECONCILE") == "1"
    blocking = summary["unmapped_division"] + summary["gp_drift_vs_games"]
    if strict and blocking:
        print(f"STRICT RECONCILE FAILED: {summary}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
