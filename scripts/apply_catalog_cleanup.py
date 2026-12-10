#!/usr/bin/env python3
"""One-time, backed-up live catalog deletion requested on 2026-12-10."""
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
from routes.deps import db, client  # noqa: E402

STD = {"STD", "STANDART", "STANDARD", "TEK BEDEN", "TEKBEDEN", "ONE SIZE", "ONESIZE", "TEK"}


def sizes(p):
    return sorted({" ".join(str(v.get("size") or "").upper().split())
                   for v in p.get("variants") or [] if isinstance(v, dict) and str(v.get("size") or "").strip()})


def selected(p):
    sex = str(p.get("gender") or "").casefold()
    name = str(p.get("name") or "")
    ss = sizes(p)
    return sex in ("erkek", "unisex") or re.search(r"\b(erkek|unisex)\b", name, re.I) or bool(set(ss) & STD) or len(ss) < 3


async def main():
    payload = json.loads(Path(sys.argv[1]).read_text())
    report_path = Path(sys.argv[2])
    backup_dir = Path(sys.argv[3])
    rows = payload["candidates"]
    if payload.get("schema_version") != 1 or len(rows) != 3033 or len({r["id"] for r in rows}) != len(rows):
        raise SystemExit("Cleanup payload shape/count changed")
    ids = [r["id"] for r in rows]
    docs = await db.products.find({"id": {"$in": ids}}, {"_id": 0}).to_list(length=None)
    found = {p["id"]: p for p in docs}
    mismatches = []
    for r in rows:
        p = found.get(r["id"])
        if not p or p.get("name") != r["name"] or p.get("gender") != r["gender"] or sizes(p) != r["sizes"] or p.get("supplier_key") != r["supplier_key"] or not selected(p):
            mismatches.append(r["id"])
    if mismatches:
        raise SystemExit(f"Live cleanup preconditions changed for {len(mismatches)} products; no deletion")
    cats = await db.categories.find({}, {"_id": 0, "id": 1, "parent_id": 1, "name": 1}).to_list(length=None)
    male = {str(c["id"]) for c in cats if str(c.get("name") or "").casefold() == "erkek" and not c.get("parent_id")}
    if male != {"8972"}:
        raise SystemExit(f"Unexpected male root category: {male}")
    while True:
        expanded = male | {str(c["id"]) for c in cats if str(c.get("parent_id")) in male}
        if expanded == male:
            break
        male = expanded
    if len(male) != 16:
        raise SystemExit(f"Unexpected male category count: {len(male)}")
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = backup_dir / f"catalog-cleanup-{stamp}.jsonl.gz"
    if backup.exists():
        raise SystemExit("Backup path already exists")
    with gzip.open(backup, "wt", encoding="utf-8") as f:
        for p in docs:
            f.write(json_util.dumps(p, ensure_ascii=False) + "\n")
    os.chmod(backup, 0o600)
    if backup.stat().st_size < 1000:
        raise SystemExit("Backup unexpectedly small")
    now = datetime.now(timezone.utc).isoformat()
    deleted = 0
    for off in range(0, len(ids), 100):
        batch_ids = ids[off:off + 100]
        async with await client.start_session() as session:
            async with session.start_transaction():
                for pid in batch_ids:
                    p = found[pid]
                    key = p.get("supplier_key")
                    if key:
                        await db.supplier_blocklist.update_one(
                            {"supplier_key": key},
                            {"$setOnInsert": {"supplier_key": key, "product_id": pid,
                                              "name": p.get("name") or "", "supplier": p.get("supplier") or "",
                                              "blocked_by": "owner catalog cleanup 2026-12-10",
                                              "reason": "catalog_policy_20261210", "created_at": now}},
                            upsert=True, session=session)
                result = await db.products.delete_many({"id": {"$in": batch_ids}}, session=session)
                if result.deleted_count != len(batch_ids):
                    raise RuntimeError(f"Batch {off}: expected {len(batch_ids)} deletions, got {result.deleted_count}")
                deleted += result.deleted_count
    result = await db.categories.update_many({"id": {"$in": list(male)}},
                                              {"$set": {"is_active": False, "updated_at": now}})
    remaining = await db.products.count_documents({"id": {"$in": ids}})
    active_male = await db.categories.count_documents({"id": {"$in": list(male)}, "is_active": {"$ne": False}})
    report = {"status": "verified" if remaining == 0 and active_male == 0 else "verification_failed",
              "deleted_products": deleted, "remaining_selected_products": remaining,
              "male_categories_deactivated": result.modified_count, "active_male_categories": active_male,
              "backup_path": str(backup), "completed_at_utc": now}
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(report, ensure_ascii=False))
    client.close()
    if report["status"] != "verified":
        raise SystemExit(1)


asyncio.run(main())
