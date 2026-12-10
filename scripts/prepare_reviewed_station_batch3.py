#!/usr/bin/env python3
"""Stage QA-passed legacy per-view masters; identify replaced source charts by OCR."""
import hashlib
import json
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

BASE = Path('/Users/kdrgry/Documents/ChatGPT/meluni-photo-assets-20261012')
SNAP = json.loads((BASE / 'live-audit-20261210-full/catalog-cleanup-audit.json').read_text())
DELETED = {p['id'] for p in json.loads((BASE / 'live-audit-20261210-full/delete-candidates.json').read_text())}
LIVE_AUDIT = json.loads((BASE / 'live-completion-audit-2026-12-10.json').read_text())
LIVE_AI = set(LIVE_AUDIT['full_ids']) | {p['id'] for p in LIVE_AUDIT['partial']}
ALREADY = set()
for n in (1537, 1538, 1539):
    ALREADY.update(p['product_id'] for p in json.loads(Path(f'publication/bulk/batch-{n}/payload.json').read_text())['products'])
ROLE = {'front': 'front', 'back': 'back', 'fashion_model': 'fashion_model', 'size_chart': 'size_chart'}


def dimensions(path):
    raw = subprocess.check_output(['sips', '-g', 'pixelWidth', '-g', 'pixelHeight', str(path)], text=True)
    w = re.search(r'pixelWidth: (\d+)', raw)
    h = re.search(r'pixelHeight: (\d+)', raw)
    return (int(w.group(1)), int(h.group(1))) if w and h else None


def chart_url(folder, product):
    sources_path = folder / 'sources.json'
    if not sources_path.is_file():
        return None
    refs = json.loads(sources_path.read_text()).get('references') or []
    gallery = product.get('images') or []
    if refs != gallery:
        return None
    files = sorted(folder.glob('source-*.jpg'))
    zero_based = any(re.fullmatch(r'source-0+\.jpg', p.name) for p in files)
    hits = []
    for source in files:
        m = re.search(r'source-(\d+)\.jpg', source.name)
        if not m:
            continue
        text = subprocess.check_output(['tesseract', str(source), 'stdout', '--psm', '6'],
                                       stderr=subprocess.DEVNULL, text=True).upper()
        if 'BEDEN' in text and len(re.findall(r'\d', text)) >= 8:
            idx = int(m.group(1)) if zero_based else int(m.group(1)) - 1
            if 0 <= idx < len(refs):
                hits.append(idx)
    return gallery[hits[0]] if len(hits) == 1 and isinstance(gallery[hits[0]], str) else None


def main():
    rows = []
    skipped_charts = 0
    for product in SNAP['products']:
        pid = product['id']
        if pid in DELETED or pid in LIVE_AI or pid in ALREADY or product.get('gender') != 'Kadın':
            continue
        if product.get('is_active') is not True or float(product.get('stock') or 0) <= 0:
            continue
        folder = BASE / ('product-' + pid)
        if (folder / 'qa.json').is_file():
            continue
        assets = {}
        for role in ROLE:
            qa_path = folder / (role + '-qa.json')
            if not qa_path.is_file():
                continue
            qa = json.loads(qa_path.read_text())
            status = str(qa.get('qa_status') or qa.get('status') or '').lower()
            if 'pass' not in status or any(x in status for x in ('fail', 'open', 'insufficient', 'unverified')):
                continue
            if qa.get('publishable') is False or qa.get('publication_allowed') is False:
                continue
            master = Path(qa.get('master_path') or folder / (role + '-1200x1800.jpg'))
            if master.suffix.lower() == '.png':
                master = master.with_suffix('.jpg')
            if master.is_file() and dimensions(master) == (1200, 1800):
                assets[role] = master
        old_chart = None
        if 'size_chart' in assets:
            old_chart = chart_url(folder, product)
            if not old_chart:
                assets.pop('size_chart')
                skipped_charts += 1
        if assets:
            rows.append((product, assets, old_chart))
    if len(rows) > 40:
        raise SystemExit(f'Too many candidates: {len(rows)}')
    root = Path('publication/bulk/batch-1540')
    if root.exists():
        raise SystemExit(f'Batch exists: {root}')
    assets_root = root / 'assets'
    assets_root.mkdir(parents=True)
    products = []
    for product, assets, old_chart in sorted(rows, key=lambda r: r[0]['id']):
        pid = product['id']
        recs = {}
        for role, source in assets.items():
            target = assets_root / pid / f'{role}.jpg'
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            recs[role] = {'file': f'{pid}/{role}.jpg',
                          'sha256': hashlib.sha256(target.read_bytes()).hexdigest(),
                          'qa_status': 'visual_source_fidelity_pass',
                          'source_master': str(source),
                          'source_qa': str(BASE / ('product-' + pid) / (role + '-qa.json'))}
        row = {'product_id': pid, 'name': product['name'], 'active_at_poll': True,
               'stock_at_poll': product['stock'],
               'expected_original_images': product.get('images') or [], 'assets': recs}
        if old_chart:
            row['remove_original_size_chart_urls'] = [old_chart]
        products.append(row)
    payload = {'schema_version': 1, 'publication_id': 'meluni-images-20261110-v3-1540',
               'created_at': datetime.now(timezone.utc).isoformat(),
               'publish_authorized_by_user': True, 'products': products}
    (root / 'payload.json').write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n')
    print('products', len(products), 'views', sum(len(p['assets']) for p in products),
          'charts', sum('size_chart' in p['assets'] for p in products),
          'skipped_charts', skipped_charts)


if __name__ == '__main__':
    main()
