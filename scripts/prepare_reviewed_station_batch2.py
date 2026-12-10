#!/usr/bin/env python3
"""Prepare additional reviewed station views with heterogeneous QA schemas."""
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
ALREADY = set()
for n in (1537, 1538):
    ALREADY.update(p['product_id'] for p in json.loads(Path(f'publication/bulk/batch-{n}/payload.json').read_text())['products'])
ROLES = {'front': 'front', 'back': 'back', 'model': 'fashion_model',
         'fashion_model': 'fashion_model', 'chart': 'size_chart',
         'size-chart': 'size_chart', 'size_chart': 'size_chart'}
PASS = {'pass', 'passed', 'passed_after_one_correction',
        'passed_verified_reuse', 'passed_reused_verified'}


def load(path):
    return json.loads(path.read_text()) if path.is_file() else {}


def dimensions(path):
    raw = subprocess.check_output(['sips', '-g', 'pixelWidth', '-g', 'pixelHeight', str(path)], text=True)
    w = re.search(r'pixelWidth: (\d+)', raw)
    h = re.search(r'pixelHeight: (\d+)', raw)
    return (int(w.group(1)), int(h.group(1))) if w and h else None


def statuses(qa):
    out = {}
    views = qa.get('views')
    if isinstance(views, dict):
        for key, value in views.items():
            if key not in ROLES:
                continue
            if isinstance(value, dict):
                if value.get('publish_ready') is False:
                    continue
                s = value.get('generation_qa') or value.get('status')
            else:
                s = value
            out[ROLES[key]] = str(s or '').lower()
    fieldmap = {'front_status': 'front', 'back_status': 'back',
                'model_status': 'fashion_model', 'fashion_model_status': 'fashion_model',
                'size_chart_status': 'size_chart', 'chart_status': 'size_chart'}
    for key, role in fieldmap.items():
        if key in qa:
            out[role] = str(qa[key]).lower()
    if isinstance(qa.get('qa'), dict):
        for key, value in qa['qa'].items():
            if key in ROLES:
                out[ROLES[key]] = str(value if isinstance(value, str) else value.get('status', '') if isinstance(value, dict) else '').lower()
    return {role for role, status in out.items() if status in PASS}


def master_for(folder, qa, role):
    aliases = {role}
    if role == 'fashion_model':
        aliases |= {'model'}
    if role == 'size_chart':
        aliases |= {'chart', 'size-chart'}
    candidates = []
    for key, value in (qa.get('views') or {}).items() if isinstance(qa.get('views'), dict) else []:
        if ROLES.get(key) == role and isinstance(value, dict):
            candidates.extend(value.get('masters') or [])
            candidates.extend([value.get('master_jpg'), value.get('master_png')])
    for field in ('masters', 'master_paths'):
        values = qa.get(field)
        if isinstance(values, dict):
            for key, value in values.items():
                if ROLES.get(key) == role:
                    if isinstance(value, str):
                        candidates.append(value)
                    elif isinstance(value, dict):
                        candidates.extend([value.get('jpg'), value.get('png')])
        elif isinstance(values, list):
            candidates.extend(v for v in values if isinstance(v, str) and any(Path(v).name.lower().startswith(a) for a in aliases))
    for alias in aliases:
        candidates.extend(str(p) for p in folder.glob(f'{alias}*1200x1800.jpg'))
    for item in candidates:
        if not item:
            continue
        p = Path(item)
        if p.suffix.lower() == '.png':
            p = p.with_suffix('.jpg')
        if p.is_file() and p.suffix.lower() == '.jpg' and dimensions(p) == (1200, 1800):
            return p
    return None


def original_chart_url(folder, qa, product):
    source_audit = load(folder / 'source-audit.json')
    measurements = load(folder / 'verified-measurements.json')
    candidates = [str(source_audit.get('chart_source') or ''),
                  str(source_audit.get('chart') or ''),
                  str(measurements.get('source') or ''),
                  str(qa.get('source_audit') or '')]
    idx = None
    for value in candidates:
        match = re.search(r'(?:chart\s*source\s*|source[-_ ]?0*)(\d+)', value, re.I)
        if match:
            idx = int(match.group(1)) - 1
            break
    if idx is None:
        return None
    gallery = product.get('images') or []
    if not 0 <= idx < len(gallery) or not isinstance(gallery[idx], str):
        return None
    sources = load(folder / 'sources.json')
    refs = sources.get('references') or []
    source_map = load(folder / 'source-map.json')
    mapped = source_map.get('sources') or []
    if refs and (idx >= len(refs) or gallery[idx] != refs[idx]):
        return None
    if mapped and (idx >= len(mapped) or gallery[idx] != mapped[idx].get('url')):
        return None
    if not refs and not mapped:
        return None
    return gallery[idx]


def main():
    rows = []
    skipped_chart = 0
    for product in SNAP['products']:
        pid = product['id']
        if pid in DELETED or pid in LIVE_AI or pid in ALREADY or product.get('gender') != 'Kadın':
            continue
        if product.get('is_active') is not True or float(product.get('stock') or 0) <= 0:
            continue
        folder = BASE / ('product-' + pid)
        qa = load(folder / 'qa.json')
        if not qa:
            continue
        approved = {}
        for role in statuses(qa):
            master = master_for(folder, qa, role)
            if master:
                approved[role] = master
        chart_url = None
        if 'size_chart' in approved:
            chart_url = original_chart_url(folder, qa, product)
            if not chart_url:
                approved.pop('size_chart')
                skipped_chart += 1
        if approved:
            rows.append((product, approved, chart_url))
    rows.sort(key=lambda row: row[0]['id'])
    if len(rows) > 80:
        raise SystemExit(f'Too many products: {len(rows)}')
    for batch_no, chunk in enumerate((rows[:40], rows[40:80]), start=1539):
        if not chunk:
            continue
        root = Path(f'publication/bulk/batch-{batch_no}')
        if root.exists():
            raise SystemExit(f'Batch exists: {root}')
        assets_root = root / 'assets'
        assets_root.mkdir(parents=True)
        products = []
        for product, assets, chart_url in chunk:
            pid = product['id']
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
            row = {'product_id': pid, 'name': product['name'], 'active_at_poll': True,
                   'stock_at_poll': product['stock'],
                   'expected_original_images': product.get('images') or [],
                   'assets': records}
            if chart_url:
                row['remove_original_size_chart_urls'] = [chart_url]
            products.append(row)
        payload = {'schema_version': 1,
                   'publication_id': f'meluni-images-20261110-v3-{batch_no}',
                   'created_at': datetime.now(timezone.utc).isoformat(),
                   'publish_authorized_by_user': True, 'products': products}
        (root / 'payload.json').write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n')
        print(batch_no, len(products), sum(len(p['assets']) for p in products),
              sum('size_chart' in p['assets'] for p in products))
    print('eligible', len(rows), 'skipped_chart', skipped_chart)


if __name__ == '__main__':
    main()
