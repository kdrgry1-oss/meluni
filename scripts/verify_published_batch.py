#!/usr/bin/env python3
"""Verify published gallery URLs on the public API and every CDN JPEG by SHA-256."""
import concurrent.futures
import hashlib
import json
import sys
import urllib.request
from pathlib import Path

batch_no = int(sys.argv[1])
root = Path(f'publication/bulk/batch-{batch_no}')
payload = json.loads((root / 'payload.json').read_text())
result = json.loads((root / 'result.json').read_text())
published = {p['product_id']: p for p in result['products']}
headers = {'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36',
           'Referer': 'https://meluni.com.tr/'}


def get(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=25) as response:
        return response.status, response.read()


def verify_product(product):
    pid = product['product_id']
    record = published.get(pid)
    if not record:
        return {'product_id': pid, 'api_ok': False, 'cdn_ok': False, 'error': 'not in publication result'}
    try:
        status, data = get('https://api.meluni.com.tr/api/products/' + pid)
        doc = json.loads(data)
        gallery = [v if isinstance(v, str) else v.get('url') for v in doc.get('images') or []]
        expected = record['urls']
        removed = product.get('remove_original_size_chart_urls') or []
        if product.get('replace_existing_size_chart'):
            removed = removed + [product['replace_existing_size_chart']['url']]
        removed = removed + [x['url'] for x in product.get('remove_verified_legacy_size_chart_records') or []]
        api_ok = (status == 200 and doc.get('is_active') is True and
                  float(doc.get('stock') or 0) > 0 and
                  all(url in gallery for url in expected.values()) and
                  all(url not in gallery for url in removed))
        cdn = {}
        for role, asset in product['assets'].items():
            status, image = get(expected[role])
            cdn[role] = status == 200 and hashlib.sha256(image).hexdigest() == asset['sha256']
        return {'product_id': pid, 'api_ok': api_ok, 'cdn_ok': all(cdn.values()), 'views': cdn}
    except Exception as exc:
        return {'product_id': pid, 'api_ok': False, 'cdn_ok': False, 'error': str(exc)}


with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
    checks = list(executor.map(verify_product, payload['products']))
passed = sum(p['api_ok'] and p['cdn_ok'] for p in checks)
report = {'batch': batch_no, 'checked': len(checks), 'passed': passed,
          'failed': [p for p in checks if not (p['api_ok'] and p['cdn_ok'])]}
(root / 'live-api-cdn-verification.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
print(json.dumps({k: report[k] for k in ('batch', 'checked', 'passed')}, ensure_ascii=False))
if passed != len(checks):
    raise SystemExit(1)
