#!/usr/bin/env python3
"""Read-only snapshot for the explicitly requested catalog cleanup."""
import asyncio
import json
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.join(os.getcwd(), "backend"))
from routes.deps import db, client  # noqa: E402


async def main():
    categories = await db.categories.find({}, {"_id": 0}).to_list(length=None)
    products = await db.products.find(
        {"is_deleted": {"$ne": True}},
        {"_id": 0, "id": 1, "name": 1, "gender": 1, "category_id": 1,
         "category_ids": 1, "category_name": 1, "variants": 1,
         "sizes": 1, "is_active": 1, "stock": 1, "supplier_key": 1,
         "images": 1, "ai_images_published_assets": 1},
    ).to_list(length=None)
    report = {
        "category_count": len(categories),
        "categories": [{k: c.get(k) for k in ("id", "name", "slug", "parent_id", "is_active")}
                       for c in categories],
        "product_count": len(products),
        "gender_values": dict(Counter(str(p.get("gender")) for p in products)),
        "sample_products": products[:8],
    }
    with open("catalog-cleanup-audit.json", "w") as f:
        json.dump(report, f, ensure_ascii=False, indent=2, default=str)
    print(json.dumps({k: report[k] for k in ("category_count", "product_count", "gender_values")}))
    client.close()


asyncio.run(main())
