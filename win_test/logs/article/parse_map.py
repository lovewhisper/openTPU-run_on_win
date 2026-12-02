import sys, json
raw = sys.stdin.read()
i = raw.find('{')
d = json.loads(raw[i:])
print('imgs total', d['total'])
for r in d['rows']:
    if r['k'].startswith('IMG'):
        print('IMG ', r.get('src', '')[:50])
    else:
        t = r.get('v', '')
        if t[:2] in ('一、','二、','三、','四、','五、') or t[:6] in ('openTPU','一片 Kin'):
            print('SEC ', t[:22])
