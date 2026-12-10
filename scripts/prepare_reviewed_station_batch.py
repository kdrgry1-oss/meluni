#!/usr/bin/env python3
"""Prepare only per-view QA-approved, unpublished station masters from the live snapshot."""
import hashlib
import json
import os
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
OUT = Path('publication/bulk')
ROLE = {'front': 'front', 'back': 'back', 'model': 'fashion_model',
        'fashion_model': 'fashion_model', 'chart': 'size_chart',
        'size-chart': 'size_chart', 'size_chart': 'size_chart'}


def dimensions(path):
    raw = subprocess.check_output(['sips', '-g', 'pixelWidth', '-g', 'pixelHeight', str(path)], text=True)
    w = re.search(r'pixelWidth: (\d+)', raw)
    h = re.search(r'pixelHeight: (\d+)', raw)
    return (int(w.group(1)), int(h.group(1))) if w and h else None


def qa_assets(product):
    pid = product['id']
    folder = BASE / ('product-' + pid)
    qa_path = folder / 'qa.json'
    if not qa_path.is_file():
        return {}, None
    qa = json.loads(qa_path.read_text())
    views = qa.get('views')
    if not isinstance(views, dict):
        return {}, None
    approved = {}
    for key, value in views.items():
        if key not in ROLE or not isinstance(value, dict):
            continue
        status = str(value.get('generation_qa') or value.get('status') or '').lower()
        if status not in {'pass', 'passed'} or value.get('publish_ready') is not True:
            continue
        paths = value.get('masters') or []
        if not isinstance(paths, list):
            paths = []
        jpeg = next((Path(p) for p in paths if str(p).lower().endswith(('.jpg', '.jpeg')) and Path(p).is_file()), None)
        if not jpeg or dimensions(jpeg) != (1200, 1800):
            continue
        approved[ROLE[key]] = jpeg
    chart_url = None
    if 'size_chart' in approved:
        audit_path = folder / 'source-audit.json'
        sources_path = folder / 'sources.json'
        audit = json.loads(audit_path.read_text()) if audit_path.is_file() else {}
        sources = json.loads(sources_path.read_text()) if sources_path.is_file() else {}
        raw = str(audit.get('chart_source', audit.get('chart', '')))
        m = re.search(r'source[-_ ]?0*(\d+)', raw, re.I)
        if not m and raw.strip().isdigit():
            m = re.search(r'(\d+)', raw)
        idx = int(m.group(1)) - 1 if m else -1
        gallery = product.get('images') or []
        refs = sources.get('references') or []
        if 0 <= idx < len(gallery) and idx < len(refs) and gallery[idx] == refs[idx] and isinstance(gallery[idx], str):
            chart_url = gallery[idx]
        else:
            approved.pop('size_chart')
    return approved, chart_url


def main():
    rows = []
    skipped = []
    for product in SNAP['products']:
        pid = product['id']
        if pid in DELETED or pid in LIVE_AI or str(product.get('gender')) != 'Kadın':
            continue
        if product.get('is_active') is not True or float(product.get('stock') or 0) <= 0:
            continue
        approved, chart_url = qa_assets(product)
        if not approved:
            continue
        rows.append((product, approved, chart_url))
    rows.sort(key=lambda row: row[0]['id'])
    for batch_no, chunk in enumerate((rows[:40], rows[40:80]), start=1537):
        if not chunk:
            continue
        batch = OUT / f'batch-{batch_no}'
        assets_root = batch / 'assets'
        if batch.exists():
            raise SystemExit(f'Batch already exists: {batch}')
        assets_root.mkdir(parents=True)
        products = []
        for p, assets, chart_url in chunk:
            pid = p['id']
            records = {}
            for role, source in assets.items():
                target = assets_root / pid / f'{role}.jpg'
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
                records[role] = {'file': f'{pid}/{role}.jpg',
                                 'sha256': hashlib.sha256(target.read_bytes()).hexdigest(),
                                 'qa_status': 'visual_source_fidelity_pass',
                                 'source_master': str(source),
                                 'source_qa': str(BASE / ('product-' + pid) / 'qa.json')}
            row = {'product_id': pid, 'name': p['name'],
                   'active_at_poll': True, 'stock_at_poll': p['stock'],
                   'expected_original_images': p.get('images') or [],
                   'assets': records}
            if chart_url:
                row['remove_original_size_chart_urls'] = [chart_url]
            products.append(row)
        payload = {'schema_version': 1,
                   'publication_id': f'meluni-images-20261110-v3-{batch_no}',
                   'created_at': datetime.now(timezone.utc).isoformat(),
                   'publish_authorized_by_user': True, 'products': products}
        (batch / 'payload.json').write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n')
        print(batch_no, len(products), sum(len(p['assets']) for p in products),
              sum('size_chart' in p['assets'] for p in products))
    if len(rows) > 80:
        raise SystemExit(f'More than 80 candidate products: {len(rows)}')
    print('eligible', len(rows), 'skipped', len(skipped))


if __name__ == '__main__':
    main()
