#!/usr/bin/env python3
"""Back up and permanently remove four male shorts mislabelled as women's products."""
import asyncio
import gzip
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from bson import json_util

sys.path.insert(0, os.getcwd())
from routes.deps import client, db  # noqa: E402


async def main():
    payload = json.loads(Path(sys.argv[1]).read_text())
    report_path = Path(sys.argv[2])
    backup_dir = Path(sys.argv[3])
    rows = payload['products']
    ids = [row['id'] for row in rows]
    if payload.get('schema_version') != 1 or len(ids) != 4 or len(set(ids)) != 4:
        raise SystemExit('Expected exactly four distinct reviewed products')
    docs = await db.products.find({'id': {'$in': ids}}).to_list(length=None)
    found = {doc['id']: doc for doc in docs}
    if len(found) != 4:
        raise SystemExit('Live product count changed; no deletion')
    for row in rows:
        doc = found[row['id']]
        if (doc.get('name') != row['name'] or
                str(doc.get('gender', '')).casefold() != 'kadın' or
                not re.search(r'<p>\s*Erkek Keten Kumaş Cepli Rahat Kesim Bel Lastikli Şort\b',
                              str(doc.get('description', '')), re.I) or
                row['description_prefix'] not in str(doc.get('description', '')) or
                not doc.get('supplier_key')):
            raise SystemExit(f'Product evidence changed for {row["id"]}; no deletion')
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f'misgendered-male-shorts-{datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")}.json.gz'
    with gzip.open(backup, 'wt', encoding='utf-8') as out:
        out.write(json_util.dumps(docs, ensure_ascii=False))
    os.chmod(backup, 0o600)
    if backup.stat().st_size < 1000:
        raise SystemExit('Backup unexpectedly small; no deletion')
    now = datetime.now(timezone.utc).isoformat()
    async with await client.start_session() as session:
        async with session.start_transaction():
            for row in rows:
                doc = found[row['id']]
                await db.supplier_blocklist.update_one(
                    {'supplier_key': doc['supplier_key']},
                    {'$setOnInsert': {'supplier_key': doc['supplier_key'], 'product_id': row['id'],
                                      'name': doc['name'], 'supplier': doc.get('supplier', ''),
                                      'blocked_by': 'owner catalog policy',
                                      'reason': 'misgendered_male_short_20261212', 'created_at': now}},
                    upsert=True, session=session)
            result = await db.products.delete_many({'id': {'$in': ids}}, session=session)
            if result.deleted_count != 4:
                raise RuntimeError(f'Expected four deletions, got {result.deleted_count}')
    remaining = await db.products.count_documents({'id': {'$in': ids}})
    blocked = await db.supplier_blocklist.count_documents(
        {'supplier_key': {'$in': [found[pid]['supplier_key'] for pid in ids]}})
    report = {'status': 'verified' if remaining == 0 and blocked == 4 else 'verification_failed',
              'deleted_products': result.deleted_count, 'remaining_products': remaining,
              'blocked_supplier_keys': blocked, 'product_ids': ids,
              'backup_path': str(backup), 'completed_at_utc': now}
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps(report, ensure_ascii=False))
    client.close()
    if report['status'] != 'verified':
        raise SystemExit(1)


asyncio.run(main())
