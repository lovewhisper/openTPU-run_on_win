import sys, json
raw = sys.stdin.read()
i = raw.find('{')
d = json.loads(raw[i:])
for k, r in enumerate(d['rows']):
    if r['k'].startswith('IMG'):
        print(k, 'IMG', r.get('src','')[-14:])
    else:
        print(k, 'T  ', r.get('v','')[:30])
