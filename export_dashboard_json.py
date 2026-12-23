import base64
import csv
import glob
import json
import os
import re
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path

from normalize_knbl_json import normalize_data

# ---------------------------------------------------------------------------
# Paths & Configuration
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
STATS_CSV = BASE_DIR / "KNBL_LEAGUE_HOME_est_Players_Stats.csv"
STATS_CACHE_JSON = BASE_DIR / "players_stats_cache.json"
DIV_MAP_CSV = BASE_DIR / "KNBL_LEAGUE_HOME_est_Division_Player_Mapping.csv"
CACHE_FILE = BASE_DIR / "team_division_map_cache.json"
OUT_JSON = BASE_DIR / "knbl_dashboard_data.json"

GITHUB_REPO = "jpmulatya-netizen/knbl-stats-hub"
GITHUB_BRANCH = "main"
GITHUB_REMOTE_PATH = "knbl_dashboard_data.json"

KNOWN_DIVISIONS = [
    "Men Premier League",
    "Women Premier League",
    "Men Division 1",
    "Women Division 1",
]

PLAYOFF_START_DATES = {
    "Women Premier League": "2026-09-10",
    "Men Premier League": "2026-09-10",
    "Men Division 1": "2026-09-10",
    "Women Division 1": "2026-09-10",
}

GENERIC_TEAM_WORDS = {
    "THE", "AND", "OF", "CLUB", "BC", "BBC", "BASKETBALL", "TEAM", "SQUAD",
    "MEN", "WOMEN", "LADIES", "PREMIER", "LEAGUE", "DIVISION", "DIV", "1", "2", "I", "II",
}

TEAM_OVERRIDES = {
    "NBK MAGIC": "NBK MAGICS",
    "NBK MAGICS": "NBK MAGICS",
    "STANBIC SHIELD": "STANBIC SHIELDS",
    "STANBIC SHIELDS": "STANBIC SHIELDS",
    "STRATHMORE BLADES": "STRATHMORE BLADES",
    "STRATHMORE BLADES 1": "STRATHMORE BLADES 1",
    "STRATHMORE SWORDS": "STRATHMORE SWORDS",
    "STRATHMORE SWORDS 1": "STRATHMORE SWORDS 1",
}

# Numbered sub-squads that must never be merged into their parent or sibling squad
PROTECTED_NUMBERED_TEAMS = {
    "STRATHMORE BLADES",
    "STRATHMORE BLADES 1",
    "STRATHMORE SWORDS",
    "STRATHMORE SWORDS 1",
}

PLAYER_OVERRIDES = {
    "jemminah asiko": "Jemimah Asiko",
    "jemimah asiko": "Jemimah Asiko",
    "titus musembi": "Titus Kioko",
    "titus kioko": "Titus Kioko",
    "ziruel gichana": "Brian Ziruel",
    "brian ziruel": "Brian Ziruel",
    "chris matoke": "Cristiphine Matoke",
    "cristiphine matoke": "Cristiphine Matoke",
}


# ---------------------------------------------------------------------------
# Text, Number & Date Helpers
# ---------------------------------------------------------------------------

def clean_text(val) -> str:
    return re.sub(r"\s+", " ", str(val or "")).strip()


def to_float(val, default=0.0):
    try:
        s = str(val).replace("%", "").strip()
        return float(s) if s != "" else default
    except Exception:
        return default


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(name).lower()).strip("_")


def strip_parenthetical(text: str) -> str:
    return re.sub(r"\s*\([^)]*\)", "", clean_text(text)).strip()


def extract_year(date_val) -> str:
    if date_val is None or clean_text(date_val) == "":
        return "Unknown"
    try:
        num = float(str(date_val).strip())
        if 20000 < num < 60000:
            dt = datetime(1899, 12, 30) + timedelta(days=int(num))
            return str(dt.year)
    except (ValueError, TypeError):
        pass

    s = clean_text(date_val)
    match = re.search(r"\b((?:19|20)\d{2})\b", s)
    if match:
        return match.group(1)

    for fmt in ("%d %b %Y", "%d %B %Y", "%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y"):
        try:
            return str(datetime.strptime(s, fmt).year)
        except ValueError:
            continue
    return "Unknown"


def parse_iso_date(date_str: str) -> str:
    raw = clean_text(date_str)
    for fmt in ("%d %b %Y", "%d %B %Y", "%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(raw, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return raw


def normalize_stage(raw_stage: str, date_str: str, division: str) -> str:
    s = clean_text(raw_stage).lower()
    if any(k in s for k in ("playoff", "play-off", "postseason", "final", "semi", "quarter")):
        return "playoffs"

    iso_date = parse_iso_date(date_str)
    cutoff = PLAYOFF_START_DATES.get(division)
    if cutoff and re.fullmatch(r"\d{4}-\d{2}-\d{2}", iso_date) and iso_date.startswith("2026-"):
        if iso_date >= cutoff:
            return "playoffs"

    if any(k in s for k in ("regular", "reg", "league", "season")):
        return "regular"

    return "regular"


def levenshtein_distance(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        curr = [i]
        for j, cb in enumerate(b, start=1):
            ins = curr[j - 1] + 1
            dele = prev[j] + 1
            sub = prev[j - 1] + (0 if ca == cb else 1)
            curr.append(min(ins, dele, sub))
        prev = curr
    return prev[-1]


# ---------------------------------------------------------------------------
# Team & Player Canonicalization
# ---------------------------------------------------------------------------

def team_tokens(team_name: str) -> list[str]:
    cleaned = strip_parenthetical(team_name).upper()
    return [
        tok for tok in re.findall(r"[A-Z0-9]+", cleaned)
        if tok and tok not in GENERIC_TEAM_WORDS
    ]


def make_initials(words: list[str]) -> str:
    if len(words) >= 2:
        return "".join(w[0] for w in words if w)
    return ""


def choose_canonical_team_name(candidates: list[str]) -> str:
    cleaned = [strip_parenthetical(c).upper() for c in candidates if clean_text(c)]
    if not cleaned:
        return ""
    for c in cleaned:
        if c in TEAM_OVERRIDES:
            return TEAM_OVERRIDES[c]

    def score(name: str):
        toks = team_tokens(name)
        word_count = len(name.split())
        has_generic_club_word = 1 if any(w in GENERIC_TEAM_WORDS for w in name.split()) else 0
        return (1 if word_count >= 2 else 0, len(toks), has_generic_club_word, len(name))

    return max(cleaned, key=score)


def canonicalize_teams_dynamically(rows_data: list[dict]) -> None:
    """
    Dynamically unifies team names across all current and future boxscores while
    keeping numbered squads (e.g., Strathmore Blades vs Strathmore Blades 1,
    Strathmore Swords vs Strathmore Swords 1) strictly separate.
    """
    raw_teams = sorted(
        {strip_parenthetical(clean_text(r["team"])).upper() for r in rows_data if clean_text(r["team"])}
        | {strip_parenthetical(clean_text(r["opponent"])).upper() for r in rows_data if clean_text(r["opponent"])}
    )
    if not raw_teams:
        return

    parent_map: dict[str, str] = {t: t for t in raw_teams}

    def find(x: str) -> str:
        while parent_map.get(x, x) != x:
            parent_map[x] = parent_map.get(parent_map[x], parent_map[x])
            x = parent_map[x]
        return x

    def _is_protected_pair(a: str, b: str) -> bool:
        if a in PROTECTED_NUMBERED_TEAMS and b in PROTECTED_NUMBERED_TEAMS and a != b:
            return True
        if "BLADES" in a and "BLADES" in b and ((" 1" in a) != (" 1" in b)):
            return True
        if "SWORDS" in a and "SWORDS" in b and ((" 1" in a) != (" 1" in b)):
            return True
        return False

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra == rb or _is_protected_pair(ra, rb):
            return
        toks_a = set(team_tokens(ra))
        toks_b = set(team_tokens(rb))
        if len(toks_a) >= 2 and len(toks_b) >= 2 and not (toks_a.issubset(toks_b) or toks_b.issubset(toks_a)):
            return
        parent_map[rb] = ra

    multi_word_teams = [t for t in raw_teams if len(team_tokens(t)) >= 2]
    for t in raw_teams:
        toks = team_tokens(t)
        if len(toks) == 1:
            abbr = toks[0]
            matches = [mw for mw in multi_word_teams if make_initials(team_tokens(mw)) == abbr]
            if len(matches) == 1:
                union(matches[0], t)

    token_to_teams: dict[str, list[str]] = {}
    for t in raw_teams:
        for tok in team_tokens(t):
            if len(tok) >= 3:
                token_to_teams.setdefault(tok, []).append(t)

    for tok, group in token_to_teams.items():
        if len(group) > 1:
            base = group[0]
            for other in group[1:]:
                union(base, other)

    clusters: dict[str, list[str]] = {}
    for t in raw_teams:
        clusters.setdefault(find(t), []).append(t)

    final_map: dict[str, str] = {}
    for root, members in clusters.items():
        if len(members) == 1 and members[0] in TEAM_OVERRIDES:
            chosen = TEAM_OVERRIDES[members[0]]
        else:
            chosen = choose_canonical_team_name(members)
        for m in members:
            final_map[m] = chosen

    for r in rows_data:
        raw_t = strip_parenthetical(clean_text(r["team"])).upper()
        if raw_t:
            r["team"] = final_map.get(raw_t, TEAM_OVERRIDES.get(raw_t, raw_t))

        raw_opp = strip_parenthetical(clean_text(r["opponent"])).upper()
        if raw_opp:
            r["opponent"] = final_map.get(raw_opp, TEAM_OVERRIDES.get(raw_opp, raw_opp))


def format_cased_name(name: str) -> str:
    s = clean_text(name).replace("(C)", "").strip()
    if not s:
        return ""
    if s.isupper() or s.islower():
        return s.title()
    return s


def canonical_name_sort_key(name: str) -> str:
    tokens = [t.lower() for t in re.findall(r"[A-Za-z0-9']+", clean_text(name))]
    return " ".join(sorted(tokens))


def pick_preferred_display_name(existing: str, candidate: str, freq_map: dict[str, int] | None = None) -> str:
    a = format_cased_name(existing)
    b = format_cased_name(candidate)
    if not a:
        return b
    if not b:
        return a

    a_count = freq_map.get(a.lower(), 0) if freq_map else 0
    b_count = freq_map.get(b.lower(), 0) if freq_map else 0

    a_words = a.split()
    b_words = b.split()

    a_score = (a_count, 1 if len(a_words) == 2 else 0, 1 if not existing.isupper() else 0)
    b_score = (b_count, 1 if len(b_words) == 2 else 0, 1 if not candidate.isupper() else 0)
    return b if b_score > a_score else a


def resolve_single_names_on_teams(rows_data: list[dict]) -> None:
    """
    For any player with a single-word name on any team, looks up full names (2+ words)
    on that same team first, then across the same division. Upgrades to a 2-word name
    only when there is a single unambiguous match.
    """
    full_names_by_team: dict[tuple[str, str], set[str]] = {}
    full_names_by_div: dict[str, set[str]] = {}

    for item in rows_data:
        name = item["player"]
        words = name.split()
        if len(words) >= 2:
            t_key = (item["division"], item["team"])
            full_names_by_team.setdefault(t_key, set()).add(name)
            full_names_by_div.setdefault(item["division"], set()).add(name)

    for item in rows_data:
        words = item["player"].split()
        if len(words) == 1:
            token = words[0].lower()
            t_key = (item["division"], item["team"])
            team_candidates = [
                fn for fn in full_names_by_team.get(t_key, set())
                if token in [w.lower() for w in fn.split()]
            ]
            if len(team_candidates) == 1:
                two_word = " ".join(team_candidates[0].split()[:2])
                item["player"] = format_cased_name(two_word)
                continue

            div_candidates = [
                fn for fn in full_names_by_div.get(item["division"], set())
                if token in [w.lower() for w in fn.split()]
            ]
            if len(div_candidates) == 1:
                two_word = " ".join(div_candidates[0].split()[:2])
                item["player"] = format_cased_name(two_word)


def merge_near_duplicate_names_on_teams(rows_data: list[dict]) -> None:
    """
    Applies explicit team aliases and captain suffixes while keeping fuzzy merging
    disabled so distinct players who share a name (namesakes) are never merged.
    """
    name_counts: Counter[tuple[str, str, str]] = Counter(
        (item["division"], item["team"], item["player"]) for item in rows_data
    )

    by_team_div: dict[tuple[str, str], list[str]] = {}
    for item in rows_data:
        key = (item["division"], item["team"])
        if item["player"] not in by_team_div.setdefault(key, []):
            by_team_div[key].append(item["player"])

    name_remap: dict[tuple[str, str, str], str] = {}
    for item in rows_data:
        t_low = strip_parenthetical(clean_text(item.get("team", ""))).lower()
        if t_low == "stanbic shield":
            item["team"] = "STANBIC SHIELDS"

    EXPLICIT_TEAM_ALIASES = {
        ("men premier league", "kpa dockers"): {
            "brownlee jshin": "J'Shin Brownlee",
            "jshin brownlee": "J'Shin Brownlee",
        },
        ("men division 1", "nbk phoenix"): {
            "bwana f": "Francis Bwana",
            "f bwana": "Francis Bwana",
            "titus musembi": "Titus Kioko",
        },
        ("men premier league", "nbk phoenix"): {
            "bwana f": "Francis Bwana",
            "f bwana": "Francis Bwana",
            "titus musembi": "Titus Kioko",
        },
        ("men division 1", "coastal kings"): {
            "ochola stephen": "Stephen Ochola",
            "sengemoja feston": "Fiston Sengemoja",
        },
        ("men division 1", "snipers basketball"): {
            "fortune lwango": "Fortune Luvango",
        },
        ("men division 1", "jkuat straycats"): {
            "chris matoke": "Cristiphine Matoke",
        },
        ("men division 1", "kisii raptors"): {
            "chris matoke": "Cristiphine Matoke",
        },
    }

    for (div, tm), names in by_team_div.items():
        team_explicit = EXPLICIT_TEAM_ALIASES.get((div.strip().lower(), tm.strip().lower()), {})
        sorted_names = sorted(
            names,
            key=lambda n: (-name_counts[(div, tm, n)], 0 if not n.isupper() else 1, -len(n)),
        )
        canon_list: list[str] = []
        for n in sorted_names:
            explicit_target = team_explicit.get(n.strip().lower())
            if explicit_target:
                name_remap[(div, tm, n)] = explicit_target
                print(f"Mapped explicit alias '{n}' -> '{explicit_target}' [{div} | {tm}]")
                continue
            n_words = n.lower().split()
            matched_canon = None
            for c in canon_list:
                c_words = c.lower().split()
                if False and len(n_words) == len(c_words) and len(n_words) >= 2:
                    first_dist = levenshtein_distance(n_words[0], c_words[0])
                    last_dist = levenshtein_distance(n_words[-1], c_words[-1])
                    full_sim = SequenceMatcher(None, n.lower(), c.lower()).ratio()
                    if (
                        (first_dist == 0 and last_dist <= 2)
                        or (last_dist == 0 and first_dist <= 2)
                        or (first_dist <= 1 and last_dist <= 1)
                    ) and full_sim >= 0.78:
                        matched_canon = c
                        print(f"Merged name '{n}' -> '{c}' [{div} | {tm}]")
                        break
            if matched_canon:
                name_remap[(div, tm, n)] = matched_canon
            else:
                canon_list.append(n)
                name_remap[(div, tm, n)] = n

    for item in rows_data:
        key = (item["division"], item["team"], item["player"])
        if key in name_remap:
            item["player"] = name_remap[key]
        item["player"] = _apply_captain_suffix(item["player"], item.get("division", ""), item.get("team", ""))


CAPTAIN_NAMES_FROM_SHEET = {
    ("men division 1", "clique mambas", "duke mairura"): "Duke Mairura (C)",
    ("men division 1", "moi air base", "frank mwinzi"): "Frank Mwinzi (C)",
    ("men division 1", "snipers basketball", "fazul hamisi"): "Fazul Hamisi (C)",
    ("men division 1", "zetech titans", "wesley ochieng"): "Wesley Ochieng (C)",
    ("men premier league", "equity dumas", "davies siaji"): "Davies Siaji (C)",
    ("men premier league", "kisumu lakeside", "sila awuor"): "Sila Awuor (C)",
    ("men premier league", "kpa dockers", "tobias odhiambo"): "Tobias Odhiambo (C)",
    ("men premier league", "moischers", "musa kipngetich"): "Musa Kipngetich (C)",
    ("men premier league", "nairobi city thunder", "tylor ongwae"): "Tylor Ongwae (C)",
    ("men premier league", "stanbic shields", "daniel lubutse"): "Daniel Lubutse (C)",
    ("men premier league", "stanbic shields", "reinhardy omondi"): "Reinhardy Omondi (C)",
    ("men premier league", "strathmore blades", "francis wafula"): "Francis Wafula (C)",
    ("men premier league", "strathmore blades", "jordi handa"): "Jordi Handa (C)",
    ("men premier league", "umoja basketball", "dolph benedict"): "Dolph Benedict (C)",
    ("men premier league", "umoja basketball", "victor bosire"): "Victor Bosire (C)",
    ("women division 1", "malaikas", "velma onyango"): "Velma Onyango (C)",
    ("women division 1", "nbk magics", "joy collette"): "Joy Collette (C)",
    ("women division 1", "strathmore swords 1", "faith omondi"): "Faith Omondi (C)",
    ("women premier league", "dream girls", "gillian tan"): "Gillian Tan (C)",
    ("women premier league", "eldonets", "sheila cherotich"): "Sheila Cherotich (C)",
    ("women premier league", "kpa dockers", "charlene rachael wandago"): "Charlene Rachael Wandago (C)",
    ("women premier league", "lady titans", "elizabeth ajiambo"): "Elizabeth Ajiambo (C)",
    ("women premier league", "stanbic aces", "karen nasiche"): "Karen Nasiche (C)",
    ("women premier league", "stanbic aces", "rachel akinyi"): "Rachel Akinyi (C)",
    ("women premier league", "strathmore swords", "adala juma"): "Adala Juma (C)",
    ("women premier league", "uon dynamites", "joy busuru"): "Joy Busuru (C)",
    ("women premier league", "usiu flames", "catherine mollel"): "Catherine Mollel (C)",
    ("women premier league", "zetech sparks", "beatrice awuor"): "Beatrice Awuor (C)",
    ("women premier league", "zetech sparks", "mashar roselina ooko"): "Mashar Roseline Ooko (C)",
}


def _apply_captain_suffix(name: str, division: str = "", team: str = "") -> str:
    cleaned = re.sub(r"\s+", " ", (name or "").strip())
    if not cleaned:
        return cleaned
    div_k = (division or "").strip().lower()
    tm_k = re.sub(r"\s*\([^)]*\)", "", team or "").strip().lower()
    base_k = re.sub(r"\s*\(c\)\s*$", "", cleaned, flags=re.I).strip().lower()
    cap_label = CAPTAIN_NAMES_FROM_SHEET.get((div_k, tm_k, base_k))
    if cap_label:
        return cap_label
    if re.search(r"\(c\)\s*$", cleaned, flags=re.I):
        return re.sub(r"\(c\)\s*$", "(C)", cleaned, flags=re.I).strip()
    return cleaned


def normalize_player_name(name: str, player_alias_map: dict[str, str] | None = None) -> str:
    cleaned = clean_text(name).replace("(C)", "").strip()
    key = cleaned.lower()
    if key in PLAYER_OVERRIDES:
        return PLAYER_OVERRIDES[key]
    if player_alias_map and key in player_alias_map:
        return player_alias_map[key]
    return format_cased_name(cleaned)


# ---------------------------------------------------------------------------
# Data Loading, Division Lookups & Stat Buckets
# ---------------------------------------------------------------------------

def _find_latest_sheet_backup_file(filename: str) -> Path | None:
    backups_root = BASE_DIR / "sheet_backups"
    if not backups_root.exists():
        return None
    subdirs = sorted(
        [p for p in backups_root.iterdir() if p.is_dir()],
        key=lambda p: p.name,
        reverse=True,
    )
    for d in subdirs:
        candidate = d / filename
        if candidate.exists():
            return candidate
    return None


def _extract_year_from_label(label: str) -> str | None:
    m = re.search(r"\b((?:19|20)\d{2})\b", clean_text(label))
    return m.group(1) if m else None


def _is_division_header(label: str) -> bool:
    s = clean_text(label).lower()
    if not s:
        return False
    if s in {d.lower() for d in KNOWN_DIVISIONS}:
        return True
    has_gender = ("women" in s) or ("men" in s)
    has_div = any(k in s for k in ("premier", "div 1", "division 1", "div1", "div 2", "division 2", "div2"))
    return has_gender and has_div


def _canonical_division_label(raw_div: str) -> str:
    s = clean_text(raw_div)
    low = s.lower()
    for div in KNOWN_DIVISIONS:
        if low == div.lower():
            return div
    if "women" in low and ("div 1" in low or "division 1" in low or "div1" in low):
        return "Women Division 1"
    if "men" in low and ("div 1" in low or "division 1" in low or "div1" in low):
        return "Men Division 1"
    if "women" in low and "premier" in low:
        return "Women Premier League"
    if "men" in low and "premier" in low:
        return "Men Premier League"
    return s


def _record_team_mapping(
    team_lookup: dict[str, str],
    team_year_lookup: dict[tuple[str, str], str],
    raw_team: str,
    raw_div_label: str,
) -> None:
    t_key = strip_parenthetical(clean_text(raw_team)).upper()
    if not t_key or t_key.startswith("INPUT PLAYER") or t_key.startswith("INPUT TEAM"):
        return
    canon_div = _canonical_division_label(raw_div_label)
    if canon_div not in KNOWN_DIVISIONS:
        return
    yr = _extract_year_from_label(raw_div_label)
    if yr:
        team_year_lookup[(t_key, yr)] = canon_div
    else:
        team_lookup[t_key] = canon_div


def _parse_grid_into_lookups(
    grid: list[list],
    team_lookup: dict[str, str],
    team_year_lookup: dict[tuple[str, str], str],
) -> None:
    if not grid:
        return

    num_rows = len(grid)
    num_cols = max((len(r) for r in grid if isinstance(r, list)), default=0)

    for col_idx in range(num_cols):
        active_div: str | None = None
        active_yr: str | None = None

        for row_idx in range(num_rows):
            row = grid[row_idx]
            if not isinstance(row, list):
                continue
            cell = clean_text(row[col_idx]) if col_idx < len(row) else ""
            low_cell = cell.lower()

            if low_cell.startswith("input player") or low_cell.startswith("input team"):
                active_div = None
                active_yr = None
                continue

            if _is_division_header(cell):
                canon = _canonical_division_label(cell)
                if canon in KNOWN_DIVISIONS:
                    active_div = canon
                    active_yr = _extract_year_from_label(cell)
                else:
                    active_div = None
                    active_yr = None
                continue

            if not cell:
                active_div = None
                active_yr = None
                continue

            if active_div:
                t_key = strip_parenthetical(cell).upper()
                if t_key:
                    if active_yr:
                        team_year_lookup[(t_key, active_yr)] = active_div
                    else:
                        team_lookup[t_key] = active_div


def _parse_season_log_rows(
    grid: list[list],
    team_lookup: dict[str, str],
    team_year_lookup: dict[tuple[str, str], str],
) -> None:
    if not grid:
        return

    for row in grid:
        if not isinstance(row, list):
            continue
        cells = [clean_text(c) for c in row]
        for i in range(len(cells) - 2):
            team_cand = cells[i]
            yr_cand = cells[i + 1]
            div_cand = cells[i + 2]
            if not team_cand or not re.fullmatch(r"(?:19|20)\d{2}", yr_cand):
                continue
            canon_div = _canonical_division_label(div_cand)
            if canon_div in KNOWN_DIVISIONS:
                t_key = strip_parenthetical(team_cand).upper()
                if t_key and not t_key.startswith("TEAM"):
                    team_year_lookup[(t_key, yr_cand)] = canon_div
                    if t_key not in team_lookup:
                        team_lookup[t_key] = canon_div


def build_team_division_lookup() -> tuple[dict[str, str], dict[tuple[str, str], str], dict[str, str]]:
    team_lookup: dict[str, str] = {}
    team_year_lookup: dict[tuple[str, str], str] = {}
    player_lookup: dict[str, str] = {}

    if CACHE_FILE.exists():
        try:
            rows = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            if isinstance(rows, list) and rows and isinstance(rows[0], list):
                _parse_grid_into_lookups(rows, team_lookup, team_year_lookup)
                _parse_season_log_rows(rows, team_lookup, team_year_lookup)
        except Exception:
            pass

    latest_team_div_csv = _find_latest_sheet_backup_file("TEAM_DIVISION_MAP.csv")
    if latest_team_div_csv:
        with latest_team_div_csv.open("r", encoding="utf-8-sig", errors="replace") as f:
            t_reader = list(csv.reader(f))
        _parse_grid_into_lookups(t_reader, team_lookup, team_year_lookup)
        _parse_season_log_rows(t_reader, team_lookup, team_year_lookup)

    div_map_candidates = [
        _find_latest_sheet_backup_file("Division_Player_Mapping.csv"),
        BASE_DIR / "Division_Player_Mapping.csv",
        DIV_MAP_CSV,
    ]
    chosen_div_csv = next((p for p in div_map_candidates if p and p.exists()), None)
    if chosen_div_csv:
        with chosen_div_csv.open("r", encoding="utf-8-sig", errors="replace") as f:
            reader = list(csv.reader(f))

        _parse_grid_into_lookups(reader, team_lookup, team_year_lookup)
        _parse_season_log_rows(reader, team_lookup, team_year_lookup)

        for r in reader:
            if len(r) >= 2 and clean_text(r[0]) and clean_text(r[1]) and _is_division_header(r[0]):
                _record_team_mapping(team_lookup, team_year_lookup, r[1], r[0])
            if len(r) >= 4 and clean_text(r[2]) and clean_text(r[3]):
                player_lookup[clean_text(r[3]).lower()] = format_cased_name(clean_text(r[2]))

    return team_lookup, team_year_lookup, player_lookup


def _read_cache_json(path: Path) -> list[dict]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, list) and len(raw) >= 2 and isinstance(raw[0], list):
        headers = [clean_text(h) for h in raw[0]]
        return [
            {headers[i]: (r[i] if i < len(r) else "") for i in range(len(headers))}
            for r in raw[1:]
            if isinstance(r, list)
        ]
    if isinstance(raw, list) and raw and isinstance(raw[0], dict):
        return raw
    return []


def _read_stats_csv(path: Path) -> list[dict]:
    with path.open("r", encoding="utf-8-sig", errors="replace") as f:
        return list(csv.DictReader(f))


def load_stat_rows() -> list[dict]:
    latest_backup_csv = _find_latest_sheet_backup_file("Players_Stats.csv")
    candidate_csvs = [
        p for p in [BASE_DIR / "Players_Stats.csv", STATS_CSV, latest_backup_csv]
        if p and p.exists()
    ]

    if candidate_csvs:
        newest_csv = max(candidate_csvs, key=lambda p: p.stat().st_mtime)
        csv_rows = _read_stats_csv(newest_csv)
        csv_years = {extract_year(r.get("Date", "")) for r in csv_rows} - {"Unknown"}
        if csv_years:
            print(f"Loaded stat rows from: {newest_csv}")
            return csv_rows

    if STATS_CACHE_JSON.exists():
        return _read_cache_json(STATS_CACHE_JSON)

    return []



_MIN_RE = re.compile(r"^(\d+):([0-5]\d)(?::([0-5]\d))?$")

def parse_min_seconds(val) -> int:
    if val is None or isinstance(val, bool):
        return 0
    if isinstance(val, (int, float)):
        return max(0, int(round(float(val) * 60))) if val <= 300 else max(0, int(round(float(val))))
    s = clean_text(val)
    if not s or s.upper() in {"DNP", "N/A", "-", "--", "DNS"}:
        return 0
    m = _MIN_RE.match(s)
    if m:
        a, b, c = int(m.group(1)), int(m.group(2)), m.group(3)
        return (a * 3600 + b * 60 + int(c)) if c is not None else (a * 60 + b)
    try:
        num = float(s)
        return max(0, int(round(num * 60)))
    except ValueError:
        return 0

def format_min_mmss(seconds: int) -> str:
    sec = max(0, int(seconds or 0))
    m, s = divmod(sec, 60)
    return f"{m}:{s:02d}"

def build_stat_bucket() -> dict:
    return {
        "dates": set(),
        "game_count": 0,
        "pts": 0.0, "reb": 0.0, "ast": 0.0, "stl": 0.0, "blk": 0.0, "to": 0.0, "eff": 0.0,
        "plus_minus": 0.0,
        "min_sec": 0,
        "fgm": 0.0, "fga": 0.0, "tpm": 0.0, "tpa": 0.0, "ftm": 0.0, "fta": 0.0,
    }


def add_to_bucket(b: dict, game: dict) -> None:
    if game["date"]:
        b["dates"].add(game["date"])
    b["game_count"] += 1
    b["pts"] += game["pts"]
    b["reb"] += game["reb"]
    b["ast"] += game["ast"]
    b["stl"] += game["stl"]
    b["blk"] += game["blk"]
    b["to"] += game["to"]
    b["eff"] += game["eff"]
    b["plus_minus"] += game["plus_minus"]
    _gmin = int(game.get("min_sec", 0) or 0)
    if _gmin <= 3600:
        b["min_sec"] += _gmin
    b["fgm"] += game["fgm"]
    b["fga"] += game["fga"]
    b["tpm"] += game["tpm"]
    b["tpa"] += game["tpa"]
    b["ftm"] += game["ftm"]
    b["fta"] += game["fta"]


def finalize_bucket(b: dict) -> dict:
    gp = len(b["dates"]) if b["dates"] else b["game_count"]
    if gp <= 0:
        return {
            "gp": 0,
            "ppg": 0.0, "rpg": 0.0, "apg": 0.0, "spg": 0.0, "bpg": 0.0, "tpg": 0.0, "epg": 0.0,
            "pmg": 0.0,
            "pts": 0.0, "reb": 0.0, "ast": 0.0, "stl": 0.0, "blk": 0.0, "to": 0.0, "eff": 0.0,
            "plus_minus": 0.0,
            "min_sec": 0,
            "min_total": 0.0,
            "min_display": "0:00",
            "mpg": 0.0,
            "fgm": 0.0, "fga": 0.0, "fg_pct": 0.0,
            "tpm": 0.0, "tpa": 0.0, "tp_pct": 0.0,
            "ftm": 0.0, "fta": 0.0, "ft_pct": 0.0,
        }
    return {
        "gp": gp,
        "ppg": round(b["pts"] / gp, 1),
        "rpg": round(b["reb"] / gp, 1),
        "apg": round(b["ast"] / gp, 1),
        "spg": round(b["stl"] / gp, 1),
        "bpg": round(b["blk"] / gp, 1),
        "tpg": round(b["to"] / gp, 1),
        "epg": round(b["eff"] / gp, 1),
        "pmg": round(b["plus_minus"] / gp, 1),
        "pts": round(b["pts"], 1),
        "reb": round(b["reb"], 1),
        "ast": round(b["ast"], 1),
        "stl": round(b["stl"], 1),
        "blk": round(b["blk"], 1),
        "to": round(b["to"], 1),
        "eff": round(b["eff"], 1),
        "plus_minus": round(b["plus_minus"], 1),
        "min_sec": int(b.get("min_sec", 0) or 0),
        "min_total": round((b.get("min_sec", 0) or 0) / 60.0, 1),
        "min_display": format_min_mmss(b.get("min_sec", 0) or 0),
        "mpg": round(((b.get("min_sec", 0) or 0) / 60.0) / gp, 1),
        "fgm": round(b["fgm"], 1),
        "fga": round(b["fga"], 1),
        "fg_pct": round((b["fgm"] / b["fga"] * 100), 1) if b["fga"] > 0 else 0.0,
        "tpm": round(b["tpm"], 1),
        "tpa": round(b["tpa"], 1),
        "tp_pct": round((b["tpm"] / b["tpa"] * 100), 1) if b["tpa"] > 0 else 0.0,
        "ftm": round(b["ftm"], 1),
        "fta": round(b["fta"], 1),
        "ft_pct": round((b["ftm"] / b["fta"] * 100), 1) if b["fta"] > 0 else 0.0,
    }


# ---------------------------------------------------------------------------
# Publishing & Main Pipeline
# ---------------------------------------------------------------------------

def _load_dotenv_if_present() -> None:
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def publish_to_github(local_file: Path) -> None:
    _load_dotenv_if_present()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        print("Skipped GitHub auto-push (GITHUB_TOKEN is not set).")
        return

    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{GITHUB_REMOTE_PATH}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "knbl-stats-hub-exporter",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    current_sha = None
    try:
        get_req = urllib.request.Request(f"{api_url}?ref={GITHUB_BRANCH}", headers=headers, method="GET")
        with urllib.request.urlopen(get_req, timeout=20) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
            current_sha = meta.get("sha")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            print(f"GitHub lookup warning ({e.code}): {e.reason}")

    encoded_content = base64.b64encode(local_file.read_bytes()).decode("ascii")
    payload = {
        "message": "Auto-update knbl_dashboard_data.json",
        "content": encoded_content,
        "branch": GITHUB_BRANCH,
    }
    if current_sha:
        payload["sha"] = current_sha

    put_req = urllib.request.Request(
        api_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={**headers, "Content-Type": "application/json"},
        method="PUT",
    )
    try:
        with urllib.request.urlopen(put_req, timeout=30) as resp:
            if resp.status in (200, 201):
                print(f"Published {GITHUB_REMOTE_PATH} to {GITHUB_REPO} ({GITHUB_BRANCH}).")
            else:
                print(f"GitHub publish returned status {resp.status}.")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        print(f"GitHub publish failed ({e.code}): {body[:300]}")


def main():
    team_to_div, team_year_to_div, player_alias_map = build_team_division_lookup()
    parsed_rows = []

    for row in load_stat_rows():
        raw_player = clean_text(row.get("Player_Name", ""))
        raw_team = clean_text(row.get("Team", ""))
        if not raw_player or not raw_team:
            continue

        player = normalize_player_name(raw_player, player_alias_map)
        date = clean_text(row.get("Date", ""))
        year = extract_year(date)
        opp = clean_text(row.get("Opponent", ""))
        raw_div = clean_text(row.get("Division", ""))

        team_key = strip_parenthetical(raw_team).upper()
        mapped_div = team_year_to_div.get((team_key, year)) or team_to_div.get(team_key)
        if raw_div and raw_div.lower() not in ("unmapped", "nan", "n/a"):
            division = _canonical_division_label(raw_div)
        elif mapped_div:
            division = mapped_div
        else:
            division = "Unmapped"

        stage = normalize_stage(row.get("Stage", ""), date, division)

        _raw_min = clean_text(row.get("MIN", "")).upper()
        if _raw_min in {"DNP", "DNS"}:
            continue
        parsed_rows.append({
            "date": date,
            "year": year,
            "division": division,
            "stage": stage,
            "venue": clean_text(row.get("Venue", "")),
            "team": raw_team,
            "opponent": opp,
            "player": player,
            "min": clean_text(row.get("MIN", "")),
            "min_sec": parse_min_seconds(row.get("MIN", "")),
            "pts": to_float(row.get("PTS")),
            "reb": to_float(row.get("TOT_REB")),
            "ast": to_float(row.get("AS")),
            "stl": to_float(row.get("ST")),
            "blk": to_float(row.get("BS")),
            "to": to_float(row.get("TO")),
            "eff": to_float(row.get("EFF")),
            "plus_minus": to_float(row.get("+/-")),
            "fgm": to_float(row.get("FGM")),
            "fga": to_float(row.get("FGA")),
            "tpm": to_float(row.get("3PM")),
            "tpa": to_float(row.get("3PA")),
            "ftm": to_float(row.get("FTM")),
            "fta": to_float(row.get("FTA")),
        })

    canonicalize_teams_dynamically(parsed_rows)

    for item in parsed_rows:
        item["stage"] = normalize_stage(item["stage"], item["date"], item["division"])

    resolve_single_names_on_teams(parsed_rows)
    merge_near_duplicate_names_on_teams(parsed_rows)

    div_counts = Counter(item["division"] for item in parsed_rows)
    print("Division row counts:", dict(div_counts))

    global_name_freq: dict[str, int] = dict(
        Counter(item["player"].lower() for item in parsed_rows if item.get("player"))
    )

    _lb_allowed_players = set()
    _backups_for_lb = sorted(glob.glob("sheet_backups/*"))
    if _backups_for_lb:
        _bdir_lb = _backups_for_lb[-1]
        for _fn_lb in ("Leaderboards.csv", "Export_Summary_2026.csv", "Division_Player_Mapping.csv"):
            _fp_lb = os.path.join(_bdir_lb, _fn_lb)
            if os.path.exists(_fp_lb):
                with open(_fp_lb, encoding="utf-8", errors="replace") as _f_lb:
                    for _r_lb in csv.reader(_f_lb):
                        for _cell_lb in _r_lb:
                            _c_clean = re.sub(r"\s*\(c\)\s*$", "", re.sub(r"\s+", " ", (_cell_lb or "").strip()), flags=re.I).strip().lower()
                            if _c_clean and len(_c_clean) >= 3 and not _c_clean.isdigit() and "division" not in _c_clean and "league" not in _c_clean and "player" != _c_clean:
                                _lb_allowed_players.add(_c_clean)

    _lb_allowed_players.add("brian ochieng")
    _lb_anchors = {}
    _backups = sorted(glob.glob("sheet_backups/*"))
    if _backups:
        _bdir = _backups[-1]
        for _fn in ("Export_Summary_2026.csv", "Leaderboards.csv"):
            _fp = os.path.join(_bdir, _fn)
            if os.path.exists(_fp):
                with open(_fp, encoding="utf-8") as _f:
                    for _r in csv.reader(_f):
                        _cells = [c.strip() for c in _r if c.strip()]
                        if len(_cells) >= 4 and _cells[0].isdigit():
                            _p_raw = _cells[1]
                            _t_raw = _cells[2]
                            _d_raw = _cells[3] if (len(_cells) >= 5 and ("division" in _cells[3].lower() or "league" in _cells[3].lower())) else ""
                            _p_base = re.sub(r"\s*\(c\)\s*$", "", re.sub(r"\s+", " ", _p_raw), flags=re.I).strip().lower()
                            _t_norm = re.sub(r"\s*\([^)]*\)", "", _t_raw).strip().lower()
                            if _t_norm == "stanbic shield":
                                _t_norm = "stanbic shields"
                            if _p_base and _t_norm and _p_base not in _lb_anchors:
                                _lb_anchors[_p_base] = (_d_raw.strip().lower(), _t_norm)

    seen_game_keys = set()
    games = []
    grouped = {}

    for game_obj in parsed_rows:
        _p_base = re.sub(r"\s*\(c\)\s*$", "", re.sub(r"\s+", " ", game_obj.get("player") or ""), flags=re.I).strip().lower()
        if False and _lb_allowed_players and _p_base not in _lb_allowed_players:
            continue
        _g_div = (game_obj.get("division") or "").strip().lower()
        _g_tm = re.sub(r"\s*\([^)]*\)", "", game_obj.get("team") or "").strip().lower()
        if _g_tm == "stanbic shield":
            _g_tm = "stanbic shields"
        if _p_base in _lb_anchors:
            _anc_div, _anc_tm = _lb_anchors[_p_base]
            if _anc_div and _g_div and _g_div != _anc_div and _anc_tm and _g_tm == _anc_tm:
                continue

        canon_player_key = canonical_name_sort_key(game_obj["player"])
        dedup_key = (
            game_obj["division"],
            game_obj["stage"],
            game_obj["date"],
            game_obj["team"],
            game_obj["opponent"],
            canon_player_key,
            game_obj["pts"],
            game_obj["reb"],
            game_obj["ast"],
            game_obj["stl"],
            game_obj["blk"],
            game_obj["to"],
            game_obj["eff"],
            game_obj["plus_minus"],
            game_obj["fgm"],
            game_obj["fga"],
            game_obj["tpm"],
            game_obj["tpa"],
            game_obj["ftm"],
            game_obj["fta"],
        )
        if dedup_key in seen_game_keys:
            continue
        seen_game_keys.add(dedup_key)
        games.append(game_obj)

        group_key = (game_obj["division"], canon_player_key, game_obj["team"])
        if group_key not in grouped:
            grouped[group_key] = {
                "division": game_obj["division"],
                "player": game_obj["player"],
                "team": game_obj["team"],
                "all": build_stat_bucket(),
                "regular": build_stat_bucket(),
                "playoffs": build_stat_bucket(),
                "by_year": {},
            }
        else:
            grouped[group_key]["player"] = pick_preferred_display_name(
                grouped[group_key]["player"], game_obj["player"], global_name_freq
            )
        grouped[group_key]["player"] = _apply_captain_suffix(
            grouped[group_key]["player"],
            grouped[group_key]["division"],
            grouped[group_key]["team"],
        )

        entry = grouped[group_key]
        add_to_bucket(entry["all"], game_obj)
        add_to_bucket(entry[game_obj["stage"]], game_obj)

        yr = game_obj.get("year") or "Unknown"
        if yr not in entry["by_year"]:
            entry["by_year"][yr] = {
                "all": build_stat_bucket(),
                "regular": build_stat_bucket(),
                "playoffs": build_stat_bucket(),
            }
        add_to_bucket(entry["by_year"][yr]["all"], game_obj)
        add_to_bucket(entry["by_year"][yr][game_obj["stage"]], game_obj)

    players = []
    for _, g in grouped.items():
        all_stats = finalize_bucket(g["all"])
        reg_stats = finalize_bucket(g["regular"])
        ply_stats = finalize_bucket(g["playoffs"])

        by_year_final = {}
        for yr, yr_buckets in sorted(g["by_year"].items(), reverse=True):
            by_year_final[yr] = {
                "all": finalize_bucket(yr_buckets["all"]),
                "regular": finalize_bucket(yr_buckets["regular"]),
                "playoffs": finalize_bucket(yr_buckets["playoffs"]),
            }

        players.append({
            "division": g["division"],
            "player": g["player"],
            "team": g["team"],
            **all_stats,
            "splits": {
                "all": all_stats,
                "regular": reg_stats,
                "playoffs": ply_stats,
            },
            "by_year": by_year_final,
        })

    years = sorted(
        {g["year"] for g in games if g.get("year") and g["year"] != "Unknown"},
        reverse=True,
    )

    payload = normalize_data(
        {"years": years, "players": players, "games": games},
        merge_stanbic_shields=True,
    )
    OUT_JSON.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    print(f"Exported {len(payload['players'])} players and {len(payload['games'])} deduplicated game rows to {OUT_JSON}")
    _pub_payload = json.loads(OUT_JSON.read_text(encoding='utf-8')) if OUT_JSON.exists() else {}
    _pub_count = len(_pub_payload.get('players', [])) if isinstance(_pub_payload, dict) else 0
    if _pub_count < 50 and os.environ.get('KNBL_FORCE_PUBLISH') != '1':
        print(f'ABORT PUBLISH: players count ({_pub_count}) < 50. Set KNBL_FORCE_PUBLISH=1 to override.')
    else:
        publish_to_github(OUT_JSON)


if __name__ == "__main__":
    main()
