import json
from pathlib import Path

MAP_PATH = Path(__file__).resolve().parent / "season_division_map.json"


def _load_aliases() -> dict[str, str]:
    if not MAP_PATH.exists():
        return {}
    data = json.loads(MAP_PATH.read_text(encoding="utf-8"))
    return {
        k.strip().upper(): v.strip().upper()
        for k, v in (data.get("aliases") or {}).items()
    }


def normalize_data(data: dict, merge_stanbic_shields: bool = True) -> dict:
    aliases = _load_aliases()

    def walk(obj):
        if isinstance(obj, dict):
            div = obj.get("division")
            for key in ("team", "opponent"):
                val = obj.get(key)
                if isinstance(val, str):
                    cleaned = " ".join(val.strip().split())
                    upper = cleaned.upper()
                    if div == "Women Premier League" and upper == "ELDONETS PLATINUM":
                        cleaned = "ELDONETS"
                    elif (
                        merge_stanbic_shields
                        and div == "Men Premier League"
                        and upper == "STANBIC SHIELD"
                    ):
                        cleaned = "STANBIC SHIELDS"
                    elif upper in aliases:
                        cleaned = aliases[upper]
                    obj[key] = cleaned
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for item in obj:
                walk(item)

    walk(data)

    violations = []

    def check(obj, path=""):
        if isinstance(obj, dict):
            div = obj.get("division")
            for key in ("team", "opponent"):
                val = obj.get(key)
                if isinstance(val, str):
                    u = val.upper()
                    if div == "Women Premier League" and "PLATINUM" in u:
                        violations.append((f"{path}.{key}", div, val))
                    if div == "Men Premier League" and u == "ELDONETS":
                        violations.append((f"{path}.{key}", div, val))
                    if div == "Men Premier League" and u == "STANBIC SHIELD":
                        violations.append((f"{path}.{key}", div, val))
            for k, v in obj.items():
                check(v, f"{path}.{k}")
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                check(v, f"{path}[{i}]")

    check(data)
    if violations:
        raise ValueError(f"Division guard failed: {violations[:5]}")
    return data


if __name__ == "__main__":
    p = Path("knbl_dashboard_data.json")
    data = json.loads(p.read_text(encoding="utf-8"))
    data = normalize_data(data, merge_stanbic_shields=True)
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    print("Normalized and verified knbl_dashboard_data.json")
