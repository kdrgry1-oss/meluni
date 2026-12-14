"""N11 order preview/import endpoints for the Meluni OMS."""
import os
from datetime import datetime, timezone
from time import perf_counter
from typing import List

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from .deps import db, generate_id, require_permission
from .integrations_common import log_integration_event

router = APIRouter()

# n11 entegratör kaydı: n11 ayrı bir başvuru süreci istemiyor; servislere
# "integrator" parametresinde entegratör firma adı gönderilince kayıt oluşuyor
# (n11 entegrasyon ekibi, 11.12.2026). Resmî dokümanda POST gövdesinde
# payload.integrator olarak geçiyor; gövdesiz GET çağrılarında query + header
# olarak iletilir. Tüm gönderimlerde aynı isim kullanılmalı.
N11_INTEGRATOR = (os.environ.get("N11_INTEGRATOR_NAME") or "Rooftr").strip() or "Rooftr"


def _n11_headers(app_key: str, app_secret: str) -> dict:
    return {
        "appKey": app_key, "appSecret": app_secret,
        "integrator": N11_INTEGRATOR, "Accept": "application/json",
    }


class N11OrderImportRequest(BaseModel):
    orders: List[dict]


async def _credentials():
    account = await db.marketplace_accounts.find_one({"key": "n11"}, {"_id": 0})
    if not account or not account.get("enabled"):
        raise HTTPException(status_code=400, detail="N11 hesabı Marketplace Hub'da etkin değil.")
    creds = account.get("credentials") or {}
    app_key = str(creds.get("api_key") or creds.get("app_key") or "").strip()
    app_secret = str(creds.get("api_secret") or creds.get("app_secret") or "").strip()
    if not app_key or not app_secret:
        raise HTTPException(status_code=400, detail="N11 API Key ve API Secret eksik.")
    try:
        from security.crypto import decrypt
        app_key = decrypt(app_key) or app_key
        app_secret = decrypt(app_secret) or app_secret
    except Exception:
        pass
    return app_key, app_secret


def _packages(data):
    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        return []
    for key in ("content", "shipmentPackages", "data", "items"):
        value = data.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            for nested in ("content", "items", "shipmentPackages"):
                if isinstance(value.get(nested), list):
                    return value[nested]
    return []


@router.get("/n11/orders/preview")
async def preview_n11_orders(
    page: int = Query(0, ge=0),
    size: int = Query(20, ge=1, le=100),
    current_user: dict = Depends(require_permission("integrations.view")),
):
    """N11 paketlerini önizler; siparişleri henüz veritabanına yazmaz."""
    app_key, app_secret = await _credentials()
    started = perf_counter()
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                "https://api.n11.com/rest/delivery/v1/shipmentPackages",
                params={"page": page, "size": size, "integrator": N11_INTEGRATOR},
                headers=_n11_headers(app_key, app_secret),
            )
        response.raise_for_status()
        data = response.json()
        packages = _packages(data)
        await log_integration_event(
            "n11", "order_preview", "orders", "", "success",
            f"N11 sipariş önizlemesi alındı ({len(packages)} paket).",
            {"count": len(packages), "page": page, "size": size},
        )
        return {
            "success": True, "orders": packages, "count": len(packages),
            "page": page, "size": size,
            "totalPages": data.get("totalPages") if isinstance(data, dict) else None,
        }
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        await log_integration_event(
            "n11", "order_preview", "orders", "", "error",
            f"N11 API HTTP {code}.",
        )
        raise HTTPException(status_code=502, detail=f"N11 sipariş API'si HTTP {code} döndürdü.")
    except Exception as exc:
        await log_integration_event(
            "n11", "order_preview", "orders", "", "error",
            f"N11 sipariş önizlemesi başarısız: {type(exc).__name__}.",
        )
        raise HTTPException(status_code=502, detail="N11 siparişleri alınamadı; API bağlantısını kontrol edin.")


def _map_order(package: dict) -> dict:
    lines = package.get("lines") or package.get("orderItems") or package.get("items") or []
    items = []
    for line in lines:
        try:
            quantity = max(1, int(line.get("quantity") or line.get("amount") or 1))
        except (TypeError, ValueError):
            quantity = 1
        try:
            price = float(line.get("sellerInvoiceAmount") or line.get("salePrice")
                          or line.get("price") or line.get("unitPrice") or 0)
        except (TypeError, ValueError):
            price = 0.0
        items.append({
            "product_id": str(line.get("productId") or line.get("n11ProductId") or ""),
            "product_name": line.get("productName") or line.get("title") or line.get("productTitle") or "N11 ürünü",
            "quantity": quantity, "unit_price": price, "price": price,
            "barcode": str(line.get("barcode") or ""),
            "stock_code": str(line.get("sellerStockCode") or line.get("stockCode") or ""),
            "currency": line.get("currencyCode") or "TRY",
        })
    raw_total = package.get("totalPrice") or package.get("totalAmount") or package.get("grossAmount")
    try:
        total = float(raw_total) if raw_total is not None else sum(i["price"] * i["quantity"] for i in items)
    except (TypeError, ValueError):
        total = sum(i["price"] * i["quantity"] for i in items)
    recipient = package.get("shipmentAddress") or package.get("shippingAddress") or package.get("deliveryAddress") or {}
    invoice = package.get("invoiceAddress") or package.get("billingAddress") or {}
    first = package.get("customerFirstName") or package.get("firstName") or ""
    last = package.get("customerLastName") or package.get("lastName") or ""
    name = str(recipient.get("fullName") or recipient.get("recipientName") or (first + " " + last)).strip()
    order_no = str(package.get("orderNumber") or package.get("orderId") or package.get("id") or "").strip()
    date = package.get("orderDate") or package.get("createDate") or package.get("createdAt")
    if isinstance(date, (int, float)):
        try:
            date = datetime.fromtimestamp(date / 1000 if date > 10**11 else date, tz=timezone.utc).isoformat()
        except Exception:
            date = datetime.now(timezone.utc).isoformat()
    elif not date:
        date = datetime.now(timezone.utc).isoformat()
    phone = recipient.get("gsm") or recipient.get("phone") or package.get("customerPhone") or ""
    return {
        "order_number": order_no, "platform": "n11",
        "customer_name": name or "N11 müşterisi",
        "email": package.get("customerEmail") or package.get("email") or "",
        "phone": phone, "items": items, "subtotal": total,
        "shipping_cost": float(package.get("shippingAmount") or package.get("cargoPrice") or 0),
        "discount_amount": float(package.get("discountAmount") or package.get("totalDiscount") or 0),
        "total": total, "payment_method": "marketplace", "payment_status": "paid",
        "status": "processing",
        "marketplace_status": package.get("status") or package.get("shipmentPackageStatus") or "",
        "marketplace_order_date": date,
        "shipping_address": {
            "full_name": name,
            "address": recipient.get("address") or recipient.get("addressDetail") or recipient.get("fullAddress") or "",
            "city": recipient.get("city") or "",
            "district": recipient.get("district") or recipient.get("town") or "",
            "postal_code": recipient.get("postalCode") or "", "phone": phone,
        },
        "billing_address": {
            "full_name": invoice.get("fullName") or name,
            "address": invoice.get("address") or invoice.get("addressDetail") or "",
            "city": invoice.get("city") or "",
            "district": invoice.get("district") or invoice.get("town") or "",
            "postal_code": invoice.get("postalCode") or "",
        },
        "cargo_tracking_number": package.get("cargoTrackingNumber") or package.get("trackingNumber") or "",
        "cargo_provider_name": package.get("cargoProviderName") or package.get("cargoCompany") or "",
    }


@router.post("/n11/orders/import-selected")
async def import_selected_n11_orders(
    req: N11OrderImportRequest,
    current_user: dict = Depends(require_permission("integrations.view")),
):
    """Yalnız seçilen N11 paketlerini OMS'e alır; aynı siparişi ikinci kez eklemez."""
    imported = updated = 0
    errors = []
    for raw in req.orders[:100]:
        number = str(raw.get("orderNumber") or raw.get("orderId") or raw.get("id") or "").strip()
        if not number:
            errors.append({"orderNumber": "", "error": "Sipariş/paket numarası bulunamadı."})
            continue
        try:
            order = _map_order(raw)
            existing = await db.orders.find_one({"order_number": number, "platform": "n11"})
            if existing:
                update = {k: v for k, v in order.items() if k not in ("status", "payment_status")}
                await db.orders.update_one({"_id": existing["_id"]}, {"$set": update})
                updated += 1
            else:
                order["id"] = generate_id()
                order["created_at"] = order["marketplace_order_date"]
                await db.orders.insert_one(order)
                imported += 1
            await log_integration_event(
                "n11", "import_order", "order", number, "success",
                "N11 siparişi Meluni siparişlerine aktarıldı.",
                {"item_count": len(order["items"])},
            )
        except Exception as exc:
            errors.append({"orderNumber": number, "error": str(exc)[:300]})
            await log_integration_event(
                "n11", "import_order", "order", number, "error",
                f"N11 sipariş aktarımı başarısız: {type(exc).__name__}.",
            )
    return {"success": not errors, "imported": imported, "updated": updated, "errors": errors}
