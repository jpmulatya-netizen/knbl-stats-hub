import json
from collections import Counter, defaultdict
d = json.load(open('knbl_dashboard_data.json', encoding='utf-8'))
print('Top keys:', list(d.keys()))
bad = []
teams = defaultdict(Counter)
def walk(obj, path=''):
    if isinstance(obj, dict):
        div = obj.get('division')
        for k, v in obj.items():
            if isinstance(v, str) and ('ELDONET' in v.upper() or k in ('team', 'opponent')):
                if div: teams[div][f'{k}:{v}'] += 1
                if div == 'Women Premier League' and 'PLATINUM' in v.upper():
                    bad.append((path + '.' + k, v))
                if div == 'Men Premier League' and v.strip().upper() == 'ELDONETS':
                    bad.append((path + '.' + k, v))
            walk(v, f'{path}.{k}')
    elif isinstance(obj, list):
        for i, v in enumerate(obj): walk(v, f'{path}[{i}]')
walk(d)
print('Cross-division mismatches:', len(bad), bad[:10])
for div, cnt in teams.items():
    print('===', div, '===')
    print(dict(cnt.most_common(25)))
