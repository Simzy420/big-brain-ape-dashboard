#!/usr/bin/env python3
"""Convert inline base64 photos in work-orders.json into real files under wo-photos/."""
import base64
import hashlib
import json
import os
import re

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JSON = os.path.join(BASE, 'work-orders.json')
PHOTOS = os.path.join(BASE, 'wo-photos')
PAGES = 'https://simzy420.github.io/big-brain-ape-dashboard/wo-photos/'

data = json.load(open(JSON))
os.makedirs(PHOTOS, exist_ok=True)
converted = 0

for w in data:
    for p in (w.get('photos') or []):
        blob = p.get('data') or ''
        if not blob.startswith('data:image'):
            continue
        mime = re.match(r'data:image/([a-zA-Z0-9.+-]+);base64,', blob)
        if not mime:
            continue
        ext = {'jpeg': 'jpeg', 'jpg': 'jpg', 'png': 'png', 'webp': 'webp'}.get(mime.group(1).lower(), 'jpg')
        raw = base64.b64decode(blob.split(',', 1)[1])
        safe = re.sub(r'[^a-zA-Z0-9._-]', '_', str(w.get('number') or 'wo'))
        safe = safe + '-' + re.sub(r'[^a-zA-Z0-9._-]', '_', str(p.get('name') or 'photo'))
        if not safe.lower().endswith('.' + ext):
            safe += '.' + ext
        path = os.path.join(PHOTOS, safe)
        if os.path.exists(path):
            same = hashlib.md5(open(path, 'rb').read()).hexdigest() == hashlib.md5(raw).hexdigest()
            if not same:
                stem, _, e = safe.rpartition('.')
                safe = stem + '-b64.' + e
                path = os.path.join(PHOTOS, safe)
                open(path, 'wb').write(raw)
        else:
            open(path, 'wb').write(raw)
        p['url'] = PAGES + safe
        del p['data']
        converted += 1
        print('wrote', safe, len(raw), 'bytes')

json.dump(data, open(JSON, 'w'), indent=2)
print('converted', converted, 'file now', os.path.getsize(JSON), 'bytes')
