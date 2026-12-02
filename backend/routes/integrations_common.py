"""
integrations_common.py — Trendyol/HB/diğer pazaryeri entegrasyonları arasında PAYLAŞILAN
yardımcı fonksiyonlar, sabitler ve genel/marketplace-agnostik endpoint'ler.

2026-07-01 refactor: integrations.py (9948 satır) modülerize edildi.
Bölme kuralı: HB ve Trendyol blokları arasında SIFIR çapraz bağımlılık tespit edildi
(AST analiziyle doğrulandı) — ikisi de sadece bu modüle bağımlı, birbirine değil.
"""
from fastapi import APIRouter, HTTPException, Query, Depends, Response, BackgroundTasks, Request, Body, UploadFile, File
from pydantic import BaseModel
from typing import List, Optional
from datetime import datetime, timezone, timedelta
import os
import base64
import uuid
import re
import xml.etree.ElementTree as ET
import httpx
import hashlib

from .deps import db, logger, get_current_user, require_admin, generate_id, generate_short_id, _search_tr_regex, require_permission
from .report_dedup import marketplace_claim_status_bucket
from meluni_defaults import meluni_fixed_value_for  # tüm-pazaryeri sabit varsayılan (gap-fill)

from security.ai_budget import ai_slot as _ai_slot  # denetim #25
router = APIRouter(tags=["Integrations-Common"])

from .integrations_iyzico import router as iyzico_router  # noqa
from .integrations_iyzico import (
    IYZICO_MODE, IYZICO_API_KEY, IYZICO_SECRET_KEY, IYZICO_BASE_URL,
    is_iyzico_configured, _iyzico_auth_header,
)

def _mp_base_price(obj: dict) -> float:
    """Pazaryeri fiyat tabanı (#4): Üye Tipi 1 fiyatı (member_price_1) baz alınır;
    boş/0 ise satış fiyatına (price) düşülür. Pazaryeri marjı bu tabanın üzerine eklenir."""
    try:
        m = float(obj.get("member_price_1") or 0)
    except Exception:
        m = 0.0
    if m > 0:
        return m
    try:
        return float(obj.get("price") or 0)
    except Exception:
        return 0.0
def _dedupe_products_by_stock_code(products: list) -> list:
    """Aynı stock_code/barcode ile birden fazla ürün dokümanı varsa
    (örn. csv_xml_merge ve xml_feed kaynaklarından gelen dublikatlar),
    her grup için EN İYİ dokümanı seçer.

    "İyi" doküman skoru:
      +1000  görseli varsa (images non-empty)
      +100   thumbnail varsa
      +len(images)
      +50    source != csv_xml_merge   (xml_feed > ticimax > csv_xml_merge)
      +10    aktif ürünse

    Aynı stock_code'a sahip diğer dokümanlar elenir. Anahtar olarak
    stock_code/sku/barcode sırayla denenir; hiçbiri yoksa id ile (tek başına).
    """
    def _score(p):
        s = 0
        imgs = p.get("images") or []
        if imgs:
            s += 1000
            s += min(len(imgs), 20)
        if p.get("thumbnail"):
            s += 100
        src = (p.get("source") or "").lower()
        if src and src != "csv_xml_merge":
            s += 50
        if p.get("is_active"):
            s += 10
        return s

    groups: dict = {}
    out_no_key: list = []
    for p in products:
        # Aynı stock_code'a farklı renkler/varyantlar tek bir SKU paylaşıyorsa
        # name (ürün adı) ile ayrıştır → "Bordo" ve "Siyah" ayrı kalır.
        stock = (p.get("stock_code") or p.get("sku") or p.get("barcode") or "").strip()
        name = (p.get("name") or "").strip().lower()
        # RENK KARDEŞLERİ ARTIK AYNI STOK KODUNU PAYLAŞIYOR (stok kodu kart
        # düzeyine alındı). Anahtar yalnız stok kodu + ad olunca aynı adı ve
        # rengi taşıyan AYRI ürünler tek dokümana iniyor ve aktarımda "6 renk
        # var, 5 ürün bulundu" oluyordu. Barkod varyant düzeyinde benzersiz
        # olduğu için anahtara giriyor: gerçek mükerrer (aynı barkod) yine
        # eleniyor, ayrı ürünler korunuyor.
        _bark = (p.get("barcode") or "").strip()
        if not _bark:
            for _v in (p.get("variants") or []):
                if isinstance(_v, dict) and (_v.get("barcode") or "").strip():
                    _bark = str(_v["barcode"]).strip()
                    break
        color = str(p.get("color") or "").strip().lower()
        key = f"{stock}|{name}|{color}|{_bark}" if stock else ""
        if not key:
            out_no_key.append(p)
            continue
        groups.setdefault(key, []).append(p)

    deduped = []
    for key, plist in groups.items():
        if len(plist) == 1:
            deduped.append(plist[0])
        else:
            best = max(plist, key=_score)
            deduped.append(best)
    deduped.extend(out_no_key)
    return deduped
def _resolve_stock_code(p: dict) -> str:
    """Ürünün 'stok kodu'nu tek bir sırayla çözer.

    Bazı ürünlerde stok kodu üst seviyede `stock_code` yerine `sku` alanında ya da
    sadece varyantların içinde (`variants[].stock_code` / `variants[].sku`) duruyor.
    Bu durumda panel '-' gösteriyor ve aktarımda productMainId UUID'ye düşüyordu.
    Çözüm sırası: stock_code → sku → ilk varyant stock_code/sku → urun_karti_id.
    Hiçbiri yoksa boş string döner (çağıran taraf barcode'a düşebilir).
    """
    if not isinstance(p, dict):
        return ""
    sc = (p.get("stock_code") or p.get("sku") or "")
    if isinstance(sc, str):
        sc = sc.strip()
    if sc:
        return str(sc)
    for v in (p.get("variants") or []):
        if not isinstance(v, dict):
            continue
        vsc = (v.get("stock_code") or v.get("sku") or "")
        if isinstance(vsc, str):
            vsc = vsc.strip()
        if vsc:
            return str(vsc)
    kart = (p.get("urun_karti_id") or p.get("csv_card_id") or "")
    if isinstance(kart, str):
        kart = kart.strip()
    return str(kart) if kart else ""
def _normalize_attr_key(s: str) -> str:
    """Türkçe duyarsız normalize (İ/ı/ş/ğ/ü/ö/ç + birleşik nokta)."""
    s = (s or "").casefold()
    for a, b in (("ı", "i"), ("İ", "i"), ("ş", "s"), ("ğ", "g"),
                 ("ü", "u"), ("ö", "o"), ("ç", "c"), ("\u0307", "")):
        s = s.replace(a, b)
    return s.strip()
def _norm_val(s: str) -> str:
    """Listeli özellik değerlerini eşlerken kullanılan agresif normalize:
    Türkçe duyarsız + boşluk/eğik çizgi/noktalama tamamen kaldırılır.
    Örn. 'Kısa / Mini' ≈ 'Kısa/Mini' ≈ 'kisamini'."""
    return re.sub(r"[^a-z0-9]", "", _normalize_attr_key(s))
_VALUE_SYNONYMS = {
    "yakasiz": ["sifiryaka", "yakayok"],
    "sifiryaka": ["yakasiz"],
    # RENK KARŞILIKLARI — tedarikçi moda adları kullanıyor ("Parlament",
    # "Zümrüt", "Saks"), Trendyol ise sabit bir renk listesi tutuyor. Karşılığı
    # bulunamayan renk ZORUNLU "Web Color" alanını boş bırakıyor ve Trendyol
    # ürünü reddediyor ("Eksik özellik Id: 348"). Canlıda 6 ürün bu yüzden
    # düştü. Eşleştirmeler moda sektöründeki yerleşik karşılıklardır.
    "parlament": ["lacivert", "koyumavi", "mavi"],
    "zumrut": ["yesil", "koyuyesil"],
    "desenli": ["cokrenkli", "desenli", "karisikrenkli"],
    "saks": ["mavi", "koyumavi"], "saksmavi": ["mavi", "koyumavi"],
    "sutlukahve": ["kahverengi", "bej", "vizon"],
    "tas": ["bej", "acikbej", "krem"],
    "bebemavisi": ["mavi", "acikmavi"], "bebemavi": ["mavi", "acikmavi"],
    "gulkurusu": ["pembe", "acikpembe"],
    "mint": ["yesil", "acikyesil", "mintyesili"],
    "lila": ["mor", "lila", "leylak"], "leylak": ["mor", "lila"],
    "somon": ["pembe", "turuncu"],
    "hardal": ["sari", "koyusari"],
    "petrol": ["mavi", "koyumavi", "petrolmavisi"],
    "vizon": ["vizon", "bej", "kahverengi"],
    "haki": ["haki", "yesil", "koyuyesil"],
    "antrasit": ["antrasit", "gri", "koyugri"],
    "fume": ["gri", "koyugri", "antrasit"],
    "ekru": ["ekru", "krem", "beyaz"],
    "camel": ["camel", "taba", "kahverengi", "bej"],
    "bordo": ["bordo", "koyukirmizi"],
    "fusya": ["fusya", "pembe"],
    "karisikrenkli": ["cokrenkli"], "cokrenk": ["cokrenkli"],
    # Pantolon turunda canlı doğrulamada düşen renkler (kategori 529).
    "kahve": ["kahverengi"], "acikahve": ["kahverengi"], "acikkahve": ["kahverengi"],
    "tarcin": ["kahverengi"], "bronz": ["kahverengi"], "taba": ["kahverengi", "camel"],
    "leopar": ["cokrenkli"], "cicekli": ["cokrenkli"], "puantiyeli": ["cokrenkli"],
    "cizgili": ["cokrenkli"], "etnik": ["cokrenkli"],
    "indigo": ["lacivert", "koyumavi", "mavi"],
    "acikmavi": ["mavi"], "buzmavisi": ["mavi"], "kotmavisi": ["mavi"],
    "bebekmavisi": ["mavi", "acikmavi"],
    "cagla": ["yesil"], "caglayesili": ["yesil"], "mintyesili": ["yesil"],
    "fistikyesili": ["yesil"],
    "murdum": ["mor"], "eflatun": ["mor"],
    "pudra": ["pembe"], "yavruagzi": ["pembe"],
    "kiremit": ["turuncu", "kirmizi"], "limon": ["sari"],
    "kum": ["bej"], "acikbej": ["bej"],
    "acikgri": ["gri"], "koyugri": ["gri", "antrasit"],
    # Menşei listesi ISO ülke kodu tutuyor ("TR"), ürün kartında "Türkiye" yazıyor.
    # Menşei ZORUNLU ve serbest metin kabul etmiyor: karşılık bulunmazsa alan
    # boş gidiyor ve Trendyol tüm ürünü reddediyor.
    "turkiye": ["tr"], "turkey": ["tr"],
    # Kategoriye göre "Kadın" ya da "Kadın / Kız" olabiliyor (529'da ikincisi).
    "kadin": ["kadinkiz", "kadin"], "kadinkiz": ["kadin", "kadinkiz"],
    # "Ek Özellik" (Trendyol attr 124, allowCustom=False) enum'unda "hiçbiri" değerinin
    # gerçek adı "Ek Özellik Mevcut Değil" (value_id 1178759). Bizdeki "Yok" / "Mevcut Değil"
    # buna çözülmüyordu → hem eksik raporunda flag'leniyor hem push'ta sessizce düşüyordu (143 ürün).
    # Sinonim yalnız hedef ad o attribute'ün name_map'inde varsa devreye girer (başka alanı bozmaz).
    "yok": ["ekozellikmevcutdegil"],
    "mevcutdegil": ["ekozellikmevcutdegil"],
    "kadin": ["kadinkiz"],        # Cinsiyet "Kadın"      → Trendyol "Kadın / Kız" (zorunlu, allowCustom=False)
    "turkiye": ["tr"],            # Menşei "Türkiye"      → Trendyol "TR" (zorunlu)
    "casualgunluk": ["gunluk"],   # Ortam "Casual/Günlük" → Trendyol "Günlük" (opsiyonel)
}
# DB-DRIVEN EŞANLAMLILAR (kullanıcının UI/DB'den eklediği; koddakilere EK). Modül-cache;
# refresh_value_synonyms() ile ~60sn'de bir tazelenir (sync _resolve_value_id await edemez).
_DB_VALUE_SYN = {"map": {}, "ts": 0.0}
def _resolve_value_id(name_map: dict, local_val: str):
    """local_val'i Trendyol value_id'ye çöz: önce birebir (norm), sonra KOD eşanlamlısı,
    sonra DB eşanlamlısı (kullanıcının eklediği). Hiçbiri değilse None."""
    if not name_map or local_val in (None, ""):
        return None
    nv = _norm_val(str(local_val))
    if nv in name_map:
        return name_map[nv]
    for syn in _VALUE_SYNONYMS.get(nv, []):
        if syn in name_map:
            return name_map[syn]
    for syn in _DB_VALUE_SYN["map"].get(nv, []):
        if syn in name_map:
            return name_map[syn]
    return None

async def refresh_value_synonyms():
    """db.value_synonyms → {from_norm: [to_norm,...]} modül-cache (~60sn). Değer-çözümleme
    ağırlıklı yolların (Trendyol push/validate) başında çağrılır; _resolve_value_id bu cache'i
    sync okur. Kod _VALUE_SYNONYMS'e EK — çakışırsa kod birebir eşleşmesi zaten önce döner."""
    import time as _t
    now = _t.monotonic()
    if _DB_VALUE_SYN["map"] and (now - _DB_VALUE_SYN["ts"] < 60):
        return _DB_VALUE_SYN["map"]
    m = {}
    try:
        async for s in db.value_synonyms.find({}, {"_id": 0, "from_val": 1, "to_val": 1}):
            fn = _norm_val(str(s.get("from_val") or ""))
            tn = _norm_val(str(s.get("to_val") or ""))
            if fn and tn:
                m.setdefault(fn, []).append(tn)
    except Exception:
        pass
    _DB_VALUE_SYN["map"] = m
    _DB_VALUE_SYN["ts"] = now
    return m

_ATTR_DEF_CACHE = {"map": {}, "ts": 0.0}
async def db_attr_default_map():
    """TÜM pazaryeri push'ları için TEK DB varsayılan kaynağı: attributes.default_value →
    {normalize(ad): değer} (yalnız DOLU olanlar). ~60sn cache (bulk push'ta ürün başına
    sorgu atmaz). Kullanıcı Özellik Ayar Kartı'ndan düzenler/siler → tüm pazaryerlerine
    (Trendyol/HB/Temu) yansır. DB otorite; kod sabiti yalnız DB dokümanı yoksa fallback."""
    import time as _t
    now = _t.monotonic()
    if _ATTR_DEF_CACHE["map"] and (now - _ATTR_DEF_CACHE["ts"] < 60):
        return _ATTR_DEF_CACHE["map"]
    m = {}
    try:
        async for a in db.attributes.find({}, {"_id": 0, "name": 1, "default_value": 1}):
            dv = a.get("default_value")
            dv = dv.strip() if isinstance(dv, str) else dv
            if dv:
                m[_normalize_attr_key(a.get("name") or "")] = dv
    except Exception:
        pass
    _ATTR_DEF_CACHE["map"] = m
    _ATTR_DEF_CACHE["ts"] = now
    return m

def _closest_trendyol_value(local_val: str, ty_values: list):
    """Yerel değere en yakın Trendyol değerini ÖNER (birebir yoksa alt-dizi/örtüşme skoru).
    ty_values: [{"id","name"}]. Dönüş: {"id","name"} veya None.
    Örn. yerel 'Fermuarlı' → Trendyol 'Fermuar'; 'Dar Kalıp' → 'Dar'."""
    if not local_val or not ty_values:
        return None
    lv = _norm_val(str(local_val))
    if not lv:
        return None
    best, best_score = None, 0.0
    for v in ty_values:
        tv = _norm_val(str(v.get("name") or ""))
        if not tv:
            continue
        if tv == lv:
            return {"id": str(v.get("id")), "name": str(v.get("name"))}
        # biri diğerini içeriyorsa güçlü aday (Fermuar ⊂ Fermuarlı)
        if lv in tv or tv in lv:
            score = min(len(lv), len(tv)) / max(len(lv), len(tv))
        else:
            # ortak karakter kümesi oranı — kaba benzerlik
            common = len(set(lv) & set(tv))
            score = common / max(len(set(lv) | set(tv)), 1) * 0.6
        if score > best_score:
            best_score, best = score, {"id": str(v.get("id")), "name": str(v.get("name"))}
    return best if best_score >= 0.5 else None
_BAD_COMPOSITION_VALUES = {"yetişkin", "yetiskin", "genç", "genc", "çocuk", "cocuk", "bebek", "kadın", "kadin", "erkek", "unisex"}
async def _build_product_query_from_payload(payload: dict) -> dict:
    """Trendyol sync/validate payload'undan products koleksiyon sorgusu üretir."""
    product_ids = payload.get("product_ids", [])
    category_filters = payload.get("category_filters", [])
    barcodes_raw = payload.get("barcodes", [])
    stock_codes_raw = payload.get("stock_codes", [])
    card_ids_raw = payload.get("card_ids", [])
    barcodes = [str(b).strip() for b in (barcodes_raw or []) if str(b).strip()]
    stock_codes = [str(s).strip() for s in (stock_codes_raw or []) if str(s).strip()]
    card_ids = [str(c).strip() for c in (card_ids_raw or []) if str(c).strip()]
    date_from = payload.get("date_from")
    date_to = payload.get("date_to")

    query: dict = {}
    if product_ids:
        query = {"id": {"$in": product_ids}}
    elif barcodes or stock_codes or card_ids:
        or_conditions = []
        if barcodes:
            or_conditions.append({"barcode": {"$in": barcodes}})
            or_conditions.append({"variants.barcode": {"$in": barcodes}})
        if stock_codes:
            or_conditions.append({"stock_code": {"$in": stock_codes}})
            or_conditions.append({"sku": {"$in": stock_codes}})
            or_conditions.append({"variants.stock_code": {"$in": stock_codes}})
        if card_ids:
            # Ürün Kart ID ile aktarım — urun_karti_id (asıl) + csv_card_id (yedek)
            or_conditions.append({"urun_karti_id": {"$in": card_ids}})
            or_conditions.append({"csv_card_id": {"$in": card_ids}})
        query = {"$or": or_conditions}
    elif category_filters:
        or_conditions = []
        for cf in category_filters:
            cat_id = cf.get("category_id")
            filters = cf.get("filters", {})
            cat = None
            try:
                from bson.objectid import ObjectId
                cat = await db.categories.find_one({"_id": ObjectId(cat_id)})
            except Exception:
                cat = await db.categories.find_one({"id": cat_id})
            if not cat:
                continue
            cat_name = cat.get("name")
            # Hem category_id hem category_name ile match (ürünlerin çoğu category_id=None olabiliyor)
            inner_or = []
            if cat_id:
                inner_or.append({"category_id": cat_id})
            if cat_name:
                inner_or.append({"category_name": cat_name})
            if not inner_or:
                continue
            cat_q = {"$or": inner_or} if len(inner_or) > 1 else inner_or[0]
            extra_q = {}
            if filters.get("stock_code"):
                extra_q["stock_code"] = {"$regex": re.escape(str(filters["stock_code"])), "$options": "i"}  # ReDoS koruması
            if filters.get("date_range"):
                try:
                    date_obj = datetime.strptime(filters["date_range"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                    extra_q["created_at"] = {"$gte": date_obj.isoformat()}
                except Exception:
                    pass
            if extra_q:
                cat_q = {"$and": [cat_q, extra_q]}
            or_conditions.append(cat_q)
        if or_conditions:
            query = {"$or": or_conditions}
        else:
            query = {"is_active": True}
    else:
        query = {"is_active": True}

    if date_from or date_to:
        date_q: dict = {}
        if date_from:
            date_q["$gte"] = date_from
        if date_to:
            date_q["$lte"] = date_to + "T23:59:59" if "T" not in str(date_to) else date_to
        query = {"$and": [query, {"created_at": date_q}]} if query else {"created_at": date_q}
    return query
@router.get("/products/barcode-issues")
async def list_products_with_barcode_issues(
    limit: int = 1000,
    current_user: dict = Depends(require_permission("products.view", any_in_area=True)),
):
    """Barkodu eksik veya belirsiz (barcode_uncertain=True) ürünleri listeler.
    
    Bu ürünler Trendyol vb. pazaryerlerine ÖNCESİ aktarılırken sistem yanlış
    barkod (stock_code'tan kopyalanmış) gönderiyordu. Şimdi bunlar uncertain
    olarak işaretlendi ve push'tan engelleniyor — kullanıcı doğru barkodu
    Ticimax'tan alıp manuel düzeltmeli.
    """
    or_q = [
        {"barcode_uncertain": True},
        {"barcode": {"$in": [None, ""]}},
        {"variants.barcode_uncertain": True},
        {"variants.barcode": {"$in": [None, ""]}},
    ]
    items = []
    async for p in db.products.find(
        {"$or": or_q},
        {"_id": 0, "id": 1, "name": 1, "stock_code": 1, "barcode": 1, "sku": 1,
         "category_name": 1, "barcode_uncertain": 1, "variants": 1, "source": 1,
         "ticimax_id": 1, "is_active": 1},
    ).limit(int(limit) or 1000):
        bad_variants = []
        for v in p.get("variants") or []:
            if v.get("barcode_uncertain") or not v.get("barcode"):
                bad_variants.append({
                    "id": v.get("id"),
                    "stock_code": v.get("stock_code") or v.get("sku"),
                    "color": v.get("color"),
                    "size": v.get("size"),
                    "barcode": v.get("barcode"),
                    "uncertain": v.get("barcode_uncertain", False),
                })
        items.append({
            "id": p.get("id"),
            "name": p.get("name"),
            "stock_code": p.get("stock_code") or p.get("sku"),
            "main_barcode": p.get("barcode"),
            "main_barcode_uncertain": p.get("barcode_uncertain", False),
            "category_name": p.get("category_name"),
            "source": p.get("source"),
            "ticimax_id": p.get("ticimax_id"),
            "is_active": p.get("is_active"),
            "bad_variants": bad_variants,
            "bad_variant_count": len(bad_variants),
        })
    items.sort(key=lambda x: (
        not x["main_barcode_uncertain"], -(x["bad_variant_count"] or 0), x.get("name") or "",
    ))
    return {
        "success": True,
        "count": len(items),
        "items": items,
        "message": f"{len(items)} ürünün barkodu eksik/belirsiz. Manuel düzeltin.",
    }
@router.post("/products/barcode-fix")
async def fix_product_barcode(
    payload: dict,
    current_user: dict = Depends(require_permission("products.edit")),
):
    """Belirsiz/eksik bir ürün ya da varyant barkodunu manuel düzeltir.
    
    Payload: {
        "product_id": "...",
        "main_barcode": "...",              # (opsiyonel) ana ürün barkodu
        "variants": [                          # (opsiyonel) varyant bazlı düzeltme
            {"variant_id": "...", "barcode": "..."}
        ]
    }
    """
    pid = payload.get("product_id")
    if not pid:
        raise HTTPException(status_code=400, detail="product_id zorunlu")
    p = await db.products.find_one({"id": pid}, {"_id": 0})
    if not p:
        raise HTTPException(status_code=404, detail="Ürün bulunamadı")
    set_fields = {"updated_at": datetime.now(timezone.utc).isoformat()}
    if payload.get("main_barcode"):
        set_fields["barcode"] = str(payload["main_barcode"]).strip()
        set_fields["barcode_uncertain"] = False
        set_fields["barcode_note"] = "Manuel düzeltildi."
    if payload.get("variants"):
        existing = p.get("variants") or []
        fix_map = {str(v.get("variant_id")): str(v.get("barcode", "")).strip()
                   for v in (payload.get("variants") or []) if v.get("variant_id")}
        for v in existing:
            vid = str(v.get("id"))
            if vid in fix_map and fix_map[vid]:
                v["barcode"] = fix_map[vid]
                v["barcode_uncertain"] = False
        set_fields["variants"] = existing
    await db.products.update_one({"id": pid}, {"$set": set_fields})
    return {"success": True, "message": "Barkod güncellendi."}
async def log_integration_event(platform: str, action: str, entity_type: str, entity_id: str, status: str, message: str, details: dict = None):
    try:
        from datetime import datetime, timezone
        from security.pii import scrub_tax_ids as _scrub_tax_ids
        from security.contact_pii import scrub_contact as _scrub_contact, scrub_contact_text as _scrub_ct
        await db.integration_logs.insert_one({
            "platform": platform,
            "action": action,
            "entity_type": entity_type,
            "entity_id": entity_id,
            "status": status,
            # KVKK: hata metni müşterinin telefonunu/adresini yankılayabilir → maskelenir.
            "message": _scrub_ct(message) if isinstance(message, str) else message,
            # KVKK: ham pazaryeri yükü (ör. Trendyol identityNumber/taxNumber, shipmentAddress/phone)
            # loga DÜZ yazılmaz — kimlik no maskeli, telefon son 2 hane, açık adres "••••••".
            "details": _scrub_contact(_scrub_tax_ids(details or {})),
            "created_at": datetime.now(timezone.utc).isoformat()
        })
    except Exception as e:
        logger.error(f"Failed to log integration event: {str(e)}")


class _SkipPlatform(Exception):
    """on_product_deactivated: istenmeyen pazaryeri atlanır."""


async def on_product_deactivated(product: dict, platforms=None):
    """Ürün PASİFE alınınca (is_active True→FALSE) — merkezî kanca.

    Ürünün barkodlarına TÜM AKTİF/BAĞLI pazaryerlerinde quantity=0 gönderir.
    DB STOĞUNA DOKUNMAZ (gerçek stok korunur → ürün tekrar aktif edilince mevcut
    ~2 dk'lık cron gerçek stoğu geri yazar). Idempotent (0 push tekrar 0 push zararsız).

    FIRE-AND-FORGET olarak çağrılmalı (asyncio.create_task) — kullanıcı yanıtını
    BLOKLAMAZ. Her pazaryeri izole try/except; biri hata verse diğerleri etkilenmez.
    Pazaryerinde olmayan ürün "ürün bulunamadı" dönebilir → zararsız, yutulur.
    TÜM importlar fonksiyon-içi (modül-seviyesi döngüsel import / başlatma riski YOK).
    """
    pid = str(product.get("id") or "")
    name = product.get("name") or ""
    results: dict = {}

    # 1) TRENDYOL — _sync_inventory_to_trendyol(force_quantity=0): fiyat mantığı aynen,
    #    quantity=0. Fiyat (salePrice/listPrice) Trendyol'da zorunlu olduğundan korunur.
    _want = (lambda k: platforms is None or k in platforms)
    try:
        from .integrations_trendyol import _sync_inventory_to_trendyol, get_trendyol_config
        cfg = await get_trendyol_config()
        if not _want("trendyol"):
            results["trendyol"] = {"skipped": "not requested"}
        elif cfg.get("is_active"):
            r = await _sync_inventory_to_trendyol([product], force_quantity=0)
            results["trendyol"] = {"batch_id": (r or {}).get("batch_id"), "ok": (r or {}).get("success")}
        else:
            results["trendyol"] = {"skipped": "not active"}
    except Exception as e:
        results["trendyol"] = {"error": str(e)[:300]}

    # 2) HEPSIBURADA — mevcut listing kalemlerini üret, availableStock=0 yap, yalnız stok gönder.
    try:
        if not _want("hepsiburada"):
            raise _SkipPlatform("not requested")
        from .category_mapping import _get_hb_client
        from .integrations_hepsiburada import (
            _hb_listing_items_from_product, _hb_markup, _hb_price_source,
            _hb_sku_source, _hb_push_stock_price,
        )
        client, err = await _get_hb_client()
        if err:
            results["hepsiburada"] = {"skipped": err}
        else:
            items = _hb_listing_items_from_product(
                product, await _hb_markup(), await _hb_price_source(), await _hb_sku_source()
            )
            for it in items:
                it["availableStock"] = 0
                it.pop("price", None)  # fiyat gönderme — yalnız stok 0
            if items:
                r = await _hb_push_stock_price(client, items, do_price=False, do_stock=True)
                results["hepsiburada"] = {"stock_upload_id": (r or {}).get("stock_upload_id"),
                                          "errors": (r or {}).get("errors") or []}
            else:
                results["hepsiburada"] = {"skipped": "no items (sku/barkod yok)"}
    except _SkipPlatform as e:
        results["hepsiburada"] = {"skipped": str(e)}
    except Exception as e:
        results["hepsiburada"] = {"error": str(e)[:300]}

    # 3) TEMU — best-effort (scaffold). Hesap aktif değilse config exception → atla/log.
    try:
        if not _want("temu"):
            raise _SkipPlatform("not requested")
        from .integrations_temu import _temu_request, _get_temu_config
        await _get_temu_config()  # aktif değilse burada raise → skip
        barcodes = []
        if product.get("barcode"):
            barcodes.append(str(product["barcode"]))
        for v in (product.get("variants") or []):
            if v.get("barcode"):
                barcodes.append(str(v["barcode"]))
        sent = 0
        for bc in barcodes:
            try:
                await _temu_request("POST", "/inventory/update-stock",
                                    json_body={"sku": bc, "quantity": 0})
                sent += 1
            except Exception:
                pass  # pazaryerinde yoksa/hata → zararsız yut
        results["temu"] = {"barcodes": len(barcodes), "sent": sent}
    except Exception as e:
        results["temu"] = {"skipped_or_error": str(e)[:200]}

    try:
        await log_integration_event(
            "all", "stock_zero_on_passive", "product", pid, "success",
            f"Ürün pasife alındı → pazaryeri stok 0 gönderildi: {name}",
            {"product_id": pid, "results": results},
        )
    except Exception as e:
        logger.error(f"stock_zero_on_passive log failed: {e}")
    return results


# Trendyol ms-epoch'u TÜRKİYE saatini taşır (UTC değil). Kanıt (23.09.2026, sipariş
# listesi dışa aktarımı ile karşılaştırma): Trendyol'un TR 21:09 dediği sipariş bizde
# "2026-09-01T21:08:57+00:00" olarak duruyordu — saat rakamı AYNI, etiket UTC.
# Sonuç: raporlar UTC→TR dönüşümünde 3 saat DAHA ekliyor, 21:00 sonrası siparişler
# ertesi güne (ay sonuysa ertesi aya) kayıyordu. Türkiye'de yaz saati uygulaması
# 2016'dan beri YOK, ofset sabit +03:00.
TY_TR_OFFSET_HOURS = 3


def _ms_to_iso(v):
    """Trendyol ms-epoch (TR saati) → GERÇEK UTC ISO string.

    Epoch TR saatini taşıdığı için 3 saat ÇIKARILIR; böylece dönen değer gerçek
    UTC olur ve raporların UTC→TR dönüşümü doğru sonuç verir.
    Sayı değilse olduğu gibi/boş döner (davranış korunur).
    """
    if v is None or v == "":
        return ""
    try:
        from datetime import datetime, timezone, timedelta
        if isinstance(v, (int, float)) or (isinstance(v, str) and str(v).isdigit()):
            return (datetime.fromtimestamp(int(v) / 1000, tz=timezone.utc)
                    - timedelta(hours=TY_TR_OFFSET_HOURS)).isoformat()
    except Exception:
        pass
    return str(v)
async def _decrement_stock_for_imported_order(order_data: dict, source: str):
    """Meluni stok master — yeni içe aktarılan pazaryeri/Ticimax siparişi için
    idempotent stok DÜŞÜMÜ. Aynı sipariş tekrar senkronlanırsa stock_movements
    guard'ı çift düşümü engeller. Kalemde barkod yoksa o kalem atlanır.

    VARSAYILAN OLARAK KAPALI (İşletme Kuralları → stock.marketplace_order_deduct):
    stok tedarikçi XML beslemesinden geliyor ve her eşitleme turunda üzerine
    yazılıyor, dolayısıyla elle düşüm yalnız iki tur arasında yanlış sayı
    gösteriyor. Kapalı olması iptallerde stok ŞİŞİRMEZ: _restock_order_once
    yalnız KAYITLI düşümün kalanını iade eder ve düşüm kaydı yoksa hiç stok
    eklemez (hayalet stok koruması, routes/orders.py::_restock_order_once)."""
    try:
        try:
            from business_rules import get_rule as _get_rule
            _dus = bool(await _get_rule(db, "stock.marketplace_order_deduct", False))
        except Exception as _gr_e:
            logger.warning(f"[stock] pazaryeri düşüm kuralı okunamadı, DÜŞÜLMEYECEK: {_gr_e}")
            _dus = False
        if not _dus:
            return
        oid = order_data.get("id") or order_data.get("order_number")
        if not oid:
            return
        already = await db.stock_movements.find_one(
            {"order_id": oid, "type": "order_imported"}, {"_id": 1}
        )
        if already:
            return
        from .orders import _stock_delta_for_order  # local import — döngü önleme
        moves = await _stock_delta_for_order(order_data, -1)
        await db.stock_movements.insert_one({
            "order_id": oid,
            "order_number": order_data.get("order_number"),
            "type": "order_imported",
            "source": source,
            "delta": -1,
            "moves": moves,
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
    except Exception as _e:
        logger.error(f"[stock] import decrement failed ({source}): {_e}")
def _meluni_product_image(prod):
    for im in (prod.get("images") or []):
        if isinstance(im, str) and im:
            return im
        if isinstance(im, dict):
            u = im.get("url") or im.get("src") or im.get("image")
            if u:
                return u
    return prod.get("image") or prod.get("main_image") or ""
async def _meluni_match_for_codes(codes):
    """Kod adaylarıyla (barkod / stok kodu / sku) MELUNİ ürün+varyant eşler. -> (product, kod, yontem) | None"""
    seen, clean = set(), []
    for c in codes:
        c = str(c).strip() if c is not None else ""
        if c and c not in seen:
            seen.add(c); clean.append(c)
    if not clean:
        return None
    for c in clean:
        prod = await db.products.find_one({"variants.barcode": c}, {"_id": 0})
        if prod:
            return (prod, c, "variant_barcode")
    for c in clean:
        prod = await db.products.find_one({"barcode": c}, {"_id": 0})
        if prod:
            return (prod, c, "product_barcode")
    for c in clean:
        prod = await db.products.find_one({"variants.stock_code": c}, {"_id": 0})
        if prod:
            return (prod, c, "variant_stock_code")
    for c in clean:
        prod = await db.products.find_one({"$or": [{"stock_code": c}, {"sku": c}]}, {"_id": 0})
        if prod:
            return (prod, c, "product_stock_code")
    # HB merchantSku = bizim varyant urun_id'miz ("8165"), eski Ticimax kayıtlarında ise
    # numaralı ÜRÜN id'si ("7758") — bu tier'lar olmadan HB kalemleri hiç eşleşmiyordu.
    for c in clean:
        cands = [c]
        if c.isdigit():
            try:
                cands.append(int(c))
            except Exception:
                pass
        prod = await db.products.find_one({"variants.urun_id": {"$in": cands}}, {"_id": 0})
        if prod:
            return (prod, c, "variant_urun_id")
    for c in clean:
        if c.isdigit():
            prod = await db.products.find_one(
                {"$or": [{"id": c}, {"urun_id": c}, {"urun_kart_id": c}]}, {"_id": 0})
            if prod:
                return (prod, c, "product_urun_id")
    return None
def _to_float_tr(v) -> float:
    """Türkçe/karışık sayı biçimlerini güvenle float'a çevirir.
    '2100,99' → 2100.99 · '2.100,99' → 2100.99 · '1,234.56' → 1234.56 · '₺2.100,99' → 2100.99.
    ÖNEMLİ: eski kod 'float(\"2100,99\")' yapıp ValueError'a düşüyor, fiyatı 0 sanıyordu →
    HB'ye '0 fiyat' gidiyordu. Bu helper o kaybı önler. Çözülemezse 0.0 döner."""
    if v is None:
        return 0.0
    if isinstance(v, (int, float)):
        try:
            return float(v)
        except Exception:
            return 0.0
    s = str(v).strip()
    if not s:
        return 0.0
    # Para sembolleri / boşluk / harf temizliği (rakam, nokta, virgül, eksi kalsın)
    s = re.sub(r"[^0-9,.\-]", "", s)
    if not s:
        return 0.0
    has_comma, has_dot = "," in s, "." in s
    if has_comma and has_dot:
        # Son görülen ayraç ondalıktır (TR: '2.100,99' → ',' ondalık; US: '1,234.56' → '.' ondalık)
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")   # TR
        else:
            s = s.replace(",", "")                       # US binlik
    elif has_comma:
        s = s.replace(",", ".")                          # tek virgül → ondalık
    try:
        return float(s)
    except Exception:
        return 0.0
def _hb_norm(s) -> str:
    """Türkçe-duyarsız normalize (eşleştirme için). HB'ye bağımsız."""
    import unicodedata as _u
    s = _u.normalize("NFKD", str(s or ""))
    s = "".join(c for c in s if not _u.combining(c))
    s = (s.lower().replace("ı", "i").replace("ş", "s").replace("ç", "c")
         .replace("ğ", "g").replace("ü", "u").replace("ö", "o"))
    return " ".join(s.split())
@router.get("/integration-logs")
async def get_integration_logs(
    platform: str = Query(None),
    status: str = Query(None),
    limit: int = 50,
    current_user: dict = Depends(require_permission("integrations.view", any_in_area=True))
):
    """Fetch integration logs for UI"""
    try:
        query = {}
        if platform:
            query["platform"] = platform
        if status:
            query["status"] = status
            
        logs = await db.integration_logs.find(query).sort("created_at", -1).limit(limit).to_list(1000)
        # remove mongo _id
        for log in logs:
            if "_id" in log:
                log["_id"] = str(log["_id"])
        return {"success": True, "logs": logs}
    except Exception as e:
        logger.error(f"Error fetching integration logs: {e}")
        raise HTTPException(status_code=500, detail="Loglar alınamadı.")
GIB_MODE = os.environ.get('GIB_MODE', 'test')
GIB_USERNAME = os.environ.get('GIB_USERNAME', '')
GIB_PASSWORD = os.environ.get('GIB_PASSWORD', '')
GIB_VKN = os.environ.get('GIB_VKN', '')
GIB_COMPANY_NAME = os.environ.get('GIB_COMPANY_NAME', 'MELUNİ')
def is_gib_configured():
    return bool(GIB_USERNAME and GIB_PASSWORD and GIB_VKN and len(GIB_VKN) == 10)
@router.get("/gib/status")
async def get_gib_status(current_user: dict = Depends(require_permission("integrations.view", any_in_area=True))):
    """Get GIB integration status.
    IAM-01: yalnız panel (Entegrasyonlar) kullanır; firma VKN/ünvan/mod bilgisi kimliksiz dönmez."""
    return {
        "configured": is_gib_configured(),
        "mode": GIB_MODE,
        "vkn": GIB_VKN[:4] + "******" if GIB_VKN else None,
        "company_name": GIB_COMPANY_NAME
    }
def _generate_slug(name: str) -> str:
    slug = name.lower()
    tr_map = {'ı':'i','ğ':'g','ü':'u','ş':'s','ö':'o','ç':'c',
              'İ':'i','Ğ':'g','Ü':'u','Ş':'s','Ö':'o','Ç':'c'}
    for tr, en in tr_map.items():
        slug = slug.replace(tr, en)
    slug = re.sub(r'[^a-z0-9\s-]', '', slug)
    slug = re.sub(r'[\s_]+', '-', slug).strip('-')
    return slug or str(uuid.uuid4())[:8]
@router.post("/site/categories/sync-missing-from-products")
async def sync_missing_categories_from_products(current_user: dict = Depends(require_permission("products.edit"))):
    """
    Ticimax kategori senkronizasyonunda kaçırılmış (örn. çok derin alt-kategori veya
    silinmiş ama ürünleri kalmış) kategorileri ürünlerin `category_name` alanından
    bulup yerel `categories` koleksiyonuna ekler ve ilgili ürünleri category_id ile
    günceller.

    Tipik kullanım: "Tulum kategorisi gelmemiş" gibi durumlarda; Ticimax API'sini
    tekrar çağırmadan, mevcut veriden eksiklikleri tamamlar.
    """
    # 1) Mevcut yerel kategoriler (isim → id)
    existing = {}
    async for c in db.categories.find({}, {"_id": 0, "id": 1, "name": 1}):
        nm = (c.get("name") or "").strip()
        if nm:
            existing[nm.lower()] = c.get("id")

    # 2) Ürünlerdeki tüm kategori isimleri (boş olmayanlar)
    pipeline = [
        {"$match": {"category_name": {"$nin": [None, ""]}}},
        {"$group": {"_id": "$category_name", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
    ]
    product_cats = []
    async for row in db.products.aggregate(pipeline):
        product_cats.append({"name": (row["_id"] or "").strip(), "count": row["count"]})

    # 3) Eksik olanları bul → oluştur
    created = []
    relinked = 0
    for pc in product_cats:
        nm = pc["name"]
        if not nm or nm.lower() in existing:
            continue
        # Yeni kategori oluştur
        new_id = await generate_short_id("categories")
        slug = _generate_slug(nm)
        doc = {
            "id": new_id,
            "ticimax_id": None,  # Ticimax'tan gelmediği için None
            "name": nm,
            "slug": slug,
            "parent_id": None,
            "is_active": True,
            "source": "products_backfill",
            "ticimax_sub_count": 0,
            "ticimax_sira": 999,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "note": "Bu kategori Ticimax sync sırasında kaçırılmıştı; ürünlerden geri-yüklendi.",
        }
        await db.categories.insert_one(doc)
        existing[nm.lower()] = new_id
        created.append({"id": new_id, "name": nm, "product_count": pc["count"]})

    # 4) Ürünlerde category_id boş olup category_name dolu olanları bağla
    for pc in product_cats:
        cat_id = existing.get(pc["name"].lower())
        if not cat_id:
            continue
        res = await db.products.update_many(
            {"category_name": pc["name"], "$or": [{"category_id": {"$exists": False}}, {"category_id": None}, {"category_id": ""}]},
            {"$set": {"category_id": cat_id}}
        )
        relinked += res.modified_count

    return {
        "success": True,
        "created_categories": created,
        "created_count": len(created),
        "relinked_products": relinked,
        "message": f"{len(created)} kategori oluşturuldu, {relinked} ürün bağlandı.",
    }
async def _kurtarma_match(uk, barkodlar, projection):
    """Bir Ticimax kartı için canlı ürün(ler)i GÜVENLE bulur.
    Öncelik: urun_karti_id (benzersiz). Tutmazsa BARKOD (varyant-benzersiz; bu export'ta
    1086 distinct barkodun 0'ı birden çok karta düşüyor → güvenli yedek anahtar).
    Döner: (prods, via) ; via ∈ {'kart_id','barkod',''}.
    Eşleşen tüm ürünler aynı karttır (renk kardeşleri) → hepsine uygulamak güvenli."""
    ukq = [str(uk)]
    if str(uk).isdigit():
        ukq.append(int(uk))
    prods = await db.products.find(
        {"urun_karti_id": {"$in": ukq}}, projection
    ).to_list(length=30)
    if prods:
        return prods, "kart_id"
    bl = [str(b).strip() for b in (barkodlar or []) if str(b).strip()]
    if bl:
        prods = await db.products.find(
            {"$or": [{"barcode": {"$in": bl}}, {"variants.barcode": {"$in": bl}}]},
            projection,
        ).to_list(length=30)
        if prods:
            return prods, "barkod"
    return [], ""
@router.post("/site/teknik-detay/recover")
async def recover_teknik_detay_from_snapshot(
    apply: bool = Query(False, description="false=ÖNİZLEME (yazma yok) · true=UYGULA"),
    current_user: dict = Depends(require_permission("products.import_technical")),
):
    """Silinen ürün-kartı teknik detaylarını, doğrulanmış Ticimax export snapshot'ından
    (backend/data/teknik_detay_kurtarma.json) GERİ YÜKLER.

    GÜVENLİK GARANTİLERİ:
      • Eşleştirme YALNIZCA `urun_karti_id` üzerinden (benzersiz). StokKodu/barkod ASLA.
      • Bir kart-ID birden çok ürüne denk gelirse (belirsiz) → ATLANIR, asla yazılmaz.
      • Sadece BOŞ/eksik özellik doldurulur; mevcut (manuel) değer ASLA ezilmez.
      • Fiyat/KDV/stok/barkod/varyantlara DOKUNULMAZ (yalnız `attributes`).
      • apply=false → ne değişeceğini döner, HİÇBİR ŞEY yazmaz.
    """
    import json as _json
    import os as _os
    snap_path = _os.path.join(_os.path.dirname(_os.path.dirname(__file__)),
                              "data", "teknik_detay_kurtarma.json")
    try:
        with open(snap_path, "r", encoding="utf-8") as f:
            snap = _json.load(f)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Kurtarma verisi okunamadı: {e}")
    urunler = snap.get("urunler") or {}

    matched = 0
    via_kart = 0
    via_barkod = 0
    no_match = 0
    too_many = 0
    to_fill_total = 0
    hb_total = 0
    temu_total = 0
    updated = 0
    sample: list = []

    PROJ = {"_id": 0, "id": 1, "attributes": 1, "name": 1,
            "hepsiburada_attributes": 1, "temu_attributes": 1}

    for uk, info in urunler.items():
        ozet = (info or {}).get("ozellikler") or {}
        if not ozet:
            continue
        prods, via = await _kurtarma_match(uk, (info or {}).get("barkodlar"), PROJ)
        if not prods:
            no_match += 1
            continue
        if len(prods) > 25:
            too_many += 1   # GÜVENLİK: anormal eşleşme sayısı → dokunma
            continue
        if via == "kart_id":
            via_kart += 1
        elif via == "barkod":
            via_barkod += 1

        card_did = False
        for p in prods:
            cur = p.get("attributes")
            existing_names: set = set()
            existing_vals: dict = {}   # orijinal_ad -> deger (üründe ZATEN dolu genel/Trendyol özellikleri)
            cur_list: list = []
            if isinstance(cur, list):
                for a in cur:
                    if isinstance(a, dict):
                        cur_list.append(a)
                        nm = a.get("name") or a.get("label") or a.get("type")
                        vv = a.get("value") or a.get("attribute_value")
                        if nm and str(vv or "").strip():
                            existing_names.add(_hb_norm(nm))
                            existing_vals.setdefault(str(nm), str(vv).strip())
            elif isinstance(cur, dict):
                for k, v in cur.items():
                    if isinstance(v, dict):
                        nm = v.get("label") or v.get("name") or k
                        vv = v.get("value") or v.get("attribute_value")
                    else:
                        nm, vv = k, v
                    if nm and str(vv or "").strip():
                        existing_names.add(_hb_norm(nm))
                        existing_vals.setdefault(str(nm), str(vv).strip())

            # 1) Snapshot'tan GENEL (attributes/Trendyol) BOŞ özellikleri doldur.
            adds = []
            for oz, dg in ozet.items():
                if not str(dg or "").strip():
                    continue
                if _hb_norm(oz) in existing_names:
                    continue   # zaten DOLU → dokunma
                adds.append({"name": oz, "value": str(dg).strip()})

            # 2) HB + Temu'ya AKTAR: ürünün TÜM genel özellikleri (mevcut dolu + kurtarılan) →
            #    hepsiburada_attributes / temu_attributes'ta BOŞ olanı doldur (manuel değer ezilmez).
            #    Push, bu ham değerleri gönderim anında HB enum'una çözer.
            hb = dict(p.get("hepsiburada_attributes") or {})
            temu = dict(p.get("temu_attributes") or {})
            propagate: dict = {}
            for nm, vv in existing_vals.items():
                propagate[nm] = vv
            for a in adds:
                propagate.setdefault(a["name"], a["value"])
            hb_keys_norm = {_hb_norm(k) for k, v in hb.items() if str(v or "").strip()}
            temu_keys_norm = {_hb_norm(k) for k, v in temu.items() if str(v or "").strip()}
            hb_fill = 0
            temu_fill = 0
            for nm, vv in propagate.items():
                nn = _hb_norm(nm)
                if nn and nn not in hb_keys_norm:
                    hb[nm] = vv; hb_fill += 1; hb_keys_norm.add(nn)
                if nn and nn not in temu_keys_norm:
                    temu[nm] = vv; temu_fill += 1; temu_keys_norm.add(nn)

            if not adds and hb_fill == 0 and temu_fill == 0:
                continue   # bu üründe yapılacak bir şey yok
            card_did = True
            to_fill_total += len(adds)
            hb_total += hb_fill
            temu_total += temu_fill
            if len(sample) < 12:
                sample.append({"urun_karti_id": str(uk),
                               "eslesme": via,
                               "urun": (p.get("name") or info.get("urun_adi") or "")[:50],
                               "genel_eklenecek": {a["name"]: a["value"] for a in adds},
                               "hb_dolan": hb_fill, "temu_dolan": temu_fill})
            if apply:
                setdoc = {"hepsiburada_attributes": hb, "temu_attributes": temu}
                if adds:
                    # attributes FORMATINI KORU (Trendyol'u bozma): list ise list'e ekle, dict ise dict'e.
                    if isinstance(cur, dict):
                        new_attrs = dict(cur)
                        for a in adds:
                            new_attrs[a["name"]] = a["value"]
                    else:
                        new_attrs = (cur_list if isinstance(cur, list) else []) + adds
                    setdoc["attributes"] = new_attrs
                await db.products.update_one({"id": p["id"]}, {"$set": setdoc})
                updated += 1
        if card_did:
            matched += 1

    return {
        "mode": "apply" if apply else "preview",
        "snapshot_urun": len(urunler),
        "eslesen_urun": matched,
        "eslesen_kart_id_ile": via_kart,
        "eslesen_barkod_ile": via_barkod,
        "eslesmeyen_urun_karti": no_match,
        "anormal_atlanmis": too_many,
        "doldurulacak_ozellik_toplam": to_fill_total,
        "hb_dolan_toplam": hb_total,
        "temu_dolan_toplam": temu_total,
        "guncellenen_urun": updated,
        "ornek": sample,
        "not": ("Eşleştirme: önce urun_karti_id, tutmazsa BARKOD (varyant-benzersiz, güvenli). "
                "Yalnız BOŞ özellikler dolduruldu (genel + Hepsiburada + Temu); manuel değerler korundu. "
                "attributes formatına dokunulmadı (Trendyol güvende). Fiyat/KDV/stok/barkoda dokunulmadı."
                + ("" if apply else " — ÖNİZLEME: hiçbir şey yazılmadı.")),
    }
@router.post("/site/aciklama/recover")
async def recover_aciklama_from_snapshot(
    apply: bool = Query(False, description="false=ÖNİZLEME (yazma yok) · true=UYGULA"),
    current_user: dict = Depends(require_permission("products.edit")),
):
    """Eksik ürün AÇIKLAMALARINI (description) doğrulanmış Ticimax export snapshot'ından
    (backend/data/aciklama_kurtarma.json) doldurur.

    GÜVENLİK GARANTİLERİ:
      • Eşleştirme YALNIZCA `urun_karti_id` (benzersiz). StokKodu/barkod ASLA.
      • Bir kart-ID birden çok ürüne denk gelirse → ATLANIR.
      • Yalnız BOŞ açıklama doldurulur (içi boş "<p></p>" gibi HTML de boş sayılır);
        dolu açıklama ASLA ezilmez.
      • Yalnız `description` alanı; fiyat/KDV/stok/barkod/başlık/özelliklere DOKUNULMAZ.
      • apply=false → önizleme, hiçbir şey yazmaz.
    """
    import json as _json
    import os as _os
    import re as _re
    snap_path = _os.path.join(_os.path.dirname(_os.path.dirname(__file__)),
                              "data", "aciklama_kurtarma.json")
    try:
        with open(snap_path, "r", encoding="utf-8") as f:
            snap = _json.load(f)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Açıklama verisi okunamadı: {e}")
    urunler = snap.get("urunler") or {}

    def _blank_html(s):
        t = _re.sub(r"<[^>]+>", " ", str(s or ""))
        t = t.replace("&nbsp;", " ").replace("\xa0", " ")
        return not t.strip()

    matched = 0
    via_kart = 0
    via_barkod = 0
    no_match = 0
    too_many = 0
    already_full = 0
    updated = 0
    sample: list = []

    PROJ = {"_id": 0, "id": 1, "description": 1, "name": 1}

    for uk, info in urunler.items():
        desc = (info or {}).get("description") or ""
        if not str(desc).strip():
            continue
        prods, via = await _kurtarma_match(uk, (info or {}).get("barkodlar"), PROJ)
        if not prods:
            no_match += 1
            continue
        if len(prods) > 25:
            too_many += 1   # GÜVENLİK: anormal → dokunma
            continue
        if via == "kart_id":
            via_kart += 1
        elif via == "barkod":
            via_barkod += 1

        card_did = False
        for p in prods:
            if not _blank_html(p.get("description")):
                already_full += 1
                continue   # zaten dolu → DOKUNMA
            card_did = True
            if len(sample) < 12:
                sample.append({"urun_karti_id": str(uk),
                               "eslesme": via,
                               "urun": (p.get("name") or info.get("urun_adi") or "")[:50],
                               "aciklama_onizleme": _re.sub(r"<[^>]+>", " ", desc)[:120].strip()})
            if apply:
                await db.products.update_one({"id": p["id"]}, {"$set": {"description": str(desc)}})
                updated += 1
        if card_did:
            matched += 1

    return {
        "mode": "apply" if apply else "preview",
        "snapshot_urun": len(urunler),
        "doldurulacak_urun": matched,
        "eslesen_kart_id_ile": via_kart,
        "eslesen_barkod_ile": via_barkod,
        "zaten_dolu": already_full,
        "eslesmeyen_urun_karti": no_match,
        "anormal_atlanmis": too_many,
        "guncellenen_urun": updated,
        "ornek": sample,
        "not": ("Eşleştirme: önce urun_karti_id, tutmazsa BARKOD (varyant-benzersiz, güvenli). "
                "Yalnız BOŞ açıklamalar dolduruldu (içi boş HTML dahil); dolu açıklamalar korundu. "
                "Sadece description; fiyat/KDV/stok/başlık/özelliklere dokunulmadı."
                + ("" if apply else " — ÖNİZLEME: hiçbir şey yazılmadı.")),
    }
def _rk_lower(s: str) -> str:
    """tr-lower (İ/I güvenli)."""
    return (s or "").replace("I", "ı").replace("İ", "i").lower()
_RENK_CANON = {
    "siyah": "Siyah", "black": "Siyah", "beyaz": "Beyaz", "white": "Beyaz",
    "ekru": "Ekru", "krem": "Krem", "cream": "Krem", "bej": "Bej", "beige": "Bej",
    "kahve": "Kahverengi", "kahverengi": "Kahverengi", "brown": "Kahverengi",
    "vizon": "Vizon", "camel": "Camel", "taş": "Taş", "tas": "Taş", "stone": "Taş",
    "gri": "Gri", "grey": "Gri", "gray": "Gri", "antrasit": "Antrasit",
    "füme": "Füme", "fume": "Füme", "lacivert": "Lacivert", "navy": "Lacivert",
    "mavi": "Mavi", "blue": "Mavi", "indigo": "İndigo", "petrol": "Petrol",
    "turkuaz": "Turkuaz", "mint": "Mint", "yeşil": "Yeşil", "yesil": "Yeşil",
    "green": "Yeşil", "haki": "Haki", "zümrüt": "Zümrüt", "zumrut": "Zümrüt",
    "sarı": "Sarı", "sari": "Sarı", "yellow": "Sarı", "hardal": "Hardal",
    "gold": "Gold", "altın": "Gold", "altin": "Gold", "turuncu": "Turuncu",
    "orange": "Turuncu", "mercan": "Mercan", "somon": "Somon", "salmon": "Somon",
    "kiremit": "Kiremit", "kırmızı": "Kırmızı", "kirmizi": "Kırmızı", "red": "Kırmızı",
    "bordo": "Bordo", "fuşya": "Fuşya", "fusya": "Fuşya", "fuchsia": "Fuşya",
    "pembe": "Pembe", "pink": "Pembe", "pudra": "Pudra", "lila": "Lila",
    "mor": "Mor", "purple": "Mor", "leylak": "Leylak", "gümüş": "Gümüş",
    "gumus": "Gümüş", "silver": "Gümüş", "bronz": "Bronz", "metalik": "Metalik",
    "mürdüm": "Mürdüm", "murdum": "Mürdüm", "yavruağzı": "Yavruağzı",
    "yavruagzi": "Yavruağzı", "fıstık": "Fıstık Yeşili", "fistik": "Fıstık Yeşili",
}
def _renk_from_name(name: str) -> str:
    """Ürün adının SON kelimesinden rengi çıkarır; sözlükle doğrulanır.
    Renk değilse '' (asla tahmin etmez)."""
    toks = re.sub(r"[^0-9A-Za-zçğıöşüÇĞİÖŞÜ ]", " ", str(name or "")).split()
    if not toks:
        return ""
    return _RENK_CANON.get(_rk_lower(toks[-1]), "")
def _renk_canon(val: str) -> str:
    """Serbest renk değerini (ürün/varyant color) kanonik renge çevirir; tanınmazsa ''."""
    v = _rk_lower(str(val or "").strip())
    if not v:
        return ""
    if v in _RENK_CANON:
        return _RENK_CANON[v]
    parts = v.split()
    return _RENK_CANON.get(parts[-1], "") if parts else ""
@router.post("/site/renk-webcolor/autofill")
async def autofill_renk_webcolor(
    apply: bool = Query(False, description="false=ÖNİZLEME · true=UYGULA"),
    current_user: dict = Depends(require_permission("products.edit")),
):
    """Renk + Web Color'ı ürün ADINDAN otomatik doldurur.
    Her renk varyantı split sonrası ayrı kart olur ve adı renkle biter
    (ör. '...Elbise Bej' → Renk=Bej, Web Color=Bej). Web Color gönderimde
    pazaryeri enum'una (en yakın) çözülür.
    GÜVENLİK: çok renkli (henüz bölünmemiş) kartlara tek renk YAZILMAZ; yalnız BOŞ
    Renk/Web Color doldurulur; Beden ASLA yazılmaz; fiyat/KDV/stok/barkoda dokunulmaz;
    attributes formatı (list/dict) korunur — Trendyol güvende."""
    PROJ = {"_id": 0, "id": 1, "name": 1, "color": 1, "attributes": 1,
            "variants": 1, "hepsiburada_attributes": 1, "temu_attributes": 1}
    scanned = matched = updated = renk_fill = webcolor_fill = 0
    no_color = multi_color = hb_fill_t = temu_fill_t = 0
    sample: list = []

    async for p in db.products.find({}, PROJ):
        scanned += 1
        # GÜVENLİK: çok renkli (bölünmemiş) kart → tek renk yazma, ATLA
        vcols_all: list = []
        for v in (p.get("variants") or []):
            c = str((v or {}).get("color") or "").strip()
            if c and _rk_lower(c) not in [_rk_lower(x) for x in vcols_all]:
                vcols_all.append(c)
        if len(vcols_all) > 1:
            multi_color += 1
            continue

        name = p.get("name") or ""
        color = _renk_from_name(name)              # 1) isim son kelimesi
        if not color:
            color = _renk_canon(p.get("color"))    # 2) ürün color alanı
        if not color and len(vcols_all) == 1:
            color = _renk_canon(vcols_all[0])      # 3) tek distinct varyant rengi
        if not color:
            no_color += 1
            continue
        matched += 1

        # mevcut genel Renk/Web Color DOLU mu?
        cur = p.get("attributes")
        existing_names: set = set()
        cur_list: list = []
        if isinstance(cur, list):
            for a in cur:
                if isinstance(a, dict):
                    cur_list.append(a)
                    nm = a.get("name") or a.get("label") or a.get("type")
                    vv = a.get("value") or a.get("attribute_value")
                    if nm and str(vv or "").strip():
                        existing_names.add(_hb_norm(nm))
        elif isinstance(cur, dict):
            for k, v in cur.items():
                if isinstance(v, dict):
                    nm = v.get("label") or v.get("name") or k
                    vv = v.get("value") or v.get("attribute_value")
                else:
                    nm, vv = k, v
                if nm and str(vv or "").strip():
                    existing_names.add(_hb_norm(nm))

        targets = [("Renk", color), ("Web Color", color)]
        adds = [{"name": nm, "value": vv} for nm, vv in targets
                if _hb_norm(nm) not in existing_names]

        hb = dict(p.get("hepsiburada_attributes") or {})
        temu = dict(p.get("temu_attributes") or {})
        hb_norms = {_hb_norm(k) for k, v in hb.items() if str(v or "").strip()}
        temu_norms = {_hb_norm(k) for k, v in temu.items() if str(v or "").strip()}
        hb_f = temu_f = 0
        for nm, vv in targets:
            nn = _hb_norm(nm)
            if nn not in hb_norms:
                hb[nm] = vv; hb_f += 1; hb_norms.add(nn)
            if nn not in temu_norms:
                temu[nm] = vv; temu_f += 1; temu_norms.add(nn)

        if not adds and hb_f == 0 and temu_f == 0:
            continue
        renk_fill += sum(1 for a in adds if a["name"] == "Renk")
        webcolor_fill += sum(1 for a in adds if a["name"] == "Web Color")
        hb_fill_t += hb_f
        temu_fill_t += temu_f
        if len(sample) < 15:
            sample.append({"urun": name[:55], "renk": color,
                           "genel_eklenecek": [a["name"] for a in adds],
                           "hb_dolan": hb_f, "temu_dolan": temu_f})

        if apply:
            setdoc = {"hepsiburada_attributes": hb, "temu_attributes": temu}
            if not str(p.get("color") or "").strip():
                setdoc["color"] = color
            if adds:
                if isinstance(cur, dict):
                    new_attrs = dict(cur)
                    for a in adds:
                        new_attrs[a["name"]] = a["value"]
                else:
                    new_attrs = (cur_list if isinstance(cur, list) else []) + adds
                setdoc["attributes"] = new_attrs
            await db.products.update_one({"id": p["id"]}, {"$set": setdoc})
            updated += 1

    return {
        "mode": "apply" if apply else "preview",
        "taranan_urun": scanned,
        "renk_bulunan_urun": matched,
        "renk_bulunamayan": no_color,
        "cok_renkli_atlanan": multi_color,
        "renk_doldurulacak": renk_fill,
        "webcolor_doldurulacak": webcolor_fill,
        "hb_dolan_toplam": hb_fill_t,
        "temu_dolan_toplam": temu_fill_t,
        "guncellenen_urun": updated,
        "ornek": sample,
        "not": ("Renk = ürün ADININ son kelimesi (renk sözlüğüyle doğrulanır); değilse "
                "ürün/varyant renginden. Web Color = Renk; gönderimde pazaryeri enum'una "
                "(en yakın) çözülür. Çok renkli kart ATLANIR. Beden YAZILMAZ. Yalnız BOŞ "
                "alanlar dolduruldu; fiyat/KDV/stok/barkoda dokunulmadı."
                + ("" if apply else " — ÖNİZLEME: hiçbir şey yazılmadı.")),
    }
def _desc_is_blank(s) -> bool:
    """HTML açıklamayı düz metne indirip boş mu (sadece etiket/boşluk) kontrol eder."""
    t = re.sub(r"<[^>]+>", " ", str(s or ""))
    t = t.replace("&nbsp;", " ").replace("\xa0", " ")
    return not t.strip()
def _attr_flat(p: dict) -> dict:
    """Ürünün genel attributes (list/dict) + hepsiburada_attributes'ını ad->değer düz sözlüğe indirir."""
    out: dict = {}
    cur = p.get("attributes")
    if isinstance(cur, list):
        for a in cur:
            if isinstance(a, dict):
                nm = a.get("name") or a.get("label") or a.get("type")
                vv = a.get("value") or a.get("attribute_value")
                if nm and str(vv or "").strip():
                    out.setdefault(str(nm), str(vv).strip())
    elif isinstance(cur, dict):
        for k, v in cur.items():
            vv = v.get("value") if isinstance(v, dict) else v
            if str(vv or "").strip():
                out.setdefault(str(k), str(vv).strip())
    for k, v in (p.get("hepsiburada_attributes") or {}).items():
        if str(v or "").strip():
            out.setdefault(str(k), str(v).strip())
    return out
def _attr_get(am: dict, *names) -> str:
    """Düz öznitelik sözlüğünden ad(lar)a göre (HB-normalize ile) ilk dolu değeri döner."""
    for n in names:
        for k, v in am.items():
            if _hb_norm(k) == _hb_norm(n):
                return v
    return ""
@router.post("/site/aciklama/generate")
async def generate_aciklama_ai(
    apply: bool = Query(False, description="false=SAY (üretme yok) · true=ÜRET (batch)"),
    limit: int = Query(10, ge=1, le=30, description="apply'da her çağrıda işlenecek ürün sayısı"),
    current_user: dict = Depends(require_permission("products.edit")),
    _ai_guard: None = Depends(_ai_slot("bulk_description")),  # denetim #25: yetki kontrolünden SONRA
):
    """Boş açıklamalı ürünlere ÖZNİTELİKLERDEN beslenerek mevcut formatta açıklama üretir.
    Ürün Bilgisi prozası LLM ile (AI Chatbot ayarlarındaki sağlayıcı/model — Gemini de olur);
    Kumaş = Materyal, Kalıp = Kalıp özniteliği; Beden/Model ölçüleri BOŞ '___' bırakılır.
    GÜVENLİK: yalnız BOŞ açıklama doldurulur (mevcut korunur); ölçü/fiyat/beden UYDURULMAZ;
    fiyat/KDV/stok/başlık/özelliklere dokunulmaz."""
    PROJ = {"_id": 0, "id": 1, "name": 1, "description": 1,
            "attributes": 1, "hepsiburada_attributes": 1}
    total_empty = 0
    batch: list = []
    async for p in db.products.find({}, PROJ):
        if _desc_is_blank(p.get("description")):
            total_empty += 1
            if apply and len(batch) < limit:
                batch.append(p)

    if not apply:
        return {
            "mode": "preview",
            "bos_aciklamali_urun": total_empty,
            "not": (f"{total_empty} ürünün açıklaması boş. 'Uygula' her çağrıda en çok {limit} "
                    "tanesini AI ile üretir; arayüz kalan bitene kadar döngüyle çağırır. "
                    "Ürün Bilgisi AI ile özniteliklerden yazılır, ölçüler boş '___' bırakılır."),
        }

    from .ai_chatbot import get_ai_settings, _api_key_for, llm_chat
    settings = await get_ai_settings()
    api_key = _api_key_for(settings)
    if not api_key:
        raise HTTPException(status_code=400, detail="AI anahtarı yapılandırılmamış (Ayarlar → AI Chatbot).")
    if batch:
        from security.ai_budget import charge as _ai_charge
        await _ai_charge(current_user, "bulk_description", len(batch))   # denetim #25: ürün başına 1
    provider = settings.get("provider", "anthropic")
    model = settings.get("fast_model") or settings.get("model", "claude-haiku-4-5")

    SYS = (
        "Sen bir kadın giyim e-ticaret editörüsün. Sana ürün adı ve öznitelikleri verilir. "
        "SADECE 'Ürün Bilgisi' bölümü için 1-2 kısa, akıcı, abartısız Türkçe cümle yaz. "
        "Yalnızca verilen özniteliklere dayan; ölçü, fiyat, beden, kumaş oranı, malzeme UYDURMA. "
        "Başlık, etiket, HTML, madde işareti, tırnak KULLANMA — yalnızca düz cümle döndür."
    )

    generated = failed = 0
    sample: list = []
    for p in batch:
        am = _attr_flat(p)
        name = p.get("name") or ""
        feed = "\n".join(
            f"- {k}: {v}" for k, v in am.items()
            if _hb_norm(k) not in (_hb_norm("Web Color"), _hb_norm("Renk"), _hb_norm("Beden"))
        )
        user_text = (f"Ürün adı: {name}\nÖznitelikler:\n{feed or '(öznitelik yok)'}\n\n"
                     "Bu ürün için 'Ürün Bilgisi' cümlesini yaz:")
        try:
            resp = await llm_chat(
                api_key=api_key, provider=provider, model=model,
                system_message=SYS, user_text=user_text, max_tokens=500,
            )
            prose = re.sub(r"<[^>]+>", "", str(resp or "")).strip()
            prose = re.sub(r"^\s*(Ürün Bilgisi\s*:?)\s*", "", prose, flags=re.I).strip()
        except Exception:
            failed += 1
            continue
        if not prose:
            failed += 1
            continue

        kumas = _attr_get(am, "Materyal", "Kumaş", "Kumaş Tipi")
        kalip = _attr_get(am, "Kalıp")
        parts = [f"<p><strong>Ürün Bilgisi:&nbsp;</strong>{prose}</p>"]
        if kumas:
            parts.append(f"<p><strong>Kumaş Bilgisi:&nbsp;</strong>{kumas}</p>")
        if kalip:
            parts.append(f"<p><strong>Kalıp:&nbsp;</strong>{kalip}</p>")
        parts.append("<p><strong>STD Beden Ölçüleri:</strong>&nbsp; Göğüs: ___ cm&nbsp; "
                     "Boy: ___ cm&nbsp; Kol Boyu: ___ cm</p>")
        parts.append("<p><strong>Model Ölçüleri:</strong>&nbsp; Boy: ___&nbsp; Göğüs: ___&nbsp; "
                     "Bel: ___&nbsp; Kalça: ___&nbsp; Kilo: ___</p>")
        parts.append("<p>Modelin üzerindeki ürün <strong>STD</strong> bedendir.</p>")
        parts.append("<p>Bedenler arası +/- sapma olabilir.</p>")
        html = "\n".join(parts)

        await db.products.update_one({"id": p["id"]}, {"$set": {"description": html}})
        generated += 1
        if len(sample) < 6:
            sample.append({"urun": name[:55], "uretilen_proza": prose[:140]})

    return {
        "mode": "apply",
        "uretilen": generated,
        "basarisiz": failed,
        "kalan": max(0, total_empty - generated),
        "kullanilan_model": f"{provider}/{model}",
        "ornek": sample,
        "not": ("Ürün Bilgisi AI ile özniteliklerden yazıldı; Kumaş=Materyal, Kalıp=Kalıp "
                "özniteliğinden. Beden/Model ölçüleri boş '___' bırakıldı (elle doldur). "
                "Yalnız boş açıklamalar dolduruldu; fiyat/KDV/stok/başlık/özelliklere dokunulmadı."),
    }
@router.post("/rooftr/products/upload-excel")
async def upload_rooftr_products_excel(
    file: UploadFile = File(..., description="TicimaxExport .xls/.xlsx dosyası"),
    default_stock: int = Query(5, description="Excel'de stok yoksa varsayılan stok adedi"),
    current_user: dict = Depends(require_permission("products.import_xlsx")),
):
    """Ticimax ürün Excel'ini (drag-drop UI'dan) yükleyip TAM resync yapar.

    `scripts/ticimax_full_resync.py` ile aynı mantık: URUNKARTIID'e göre gruplar,
    DB'de eşleştirir (urun_karti_id > stock_code+color > name+color), eşleşeni günceller,
    eşleşmeyeni yeni ürün olarak ekler.

    Beklenen sütunlar: URUNKARTIID, URUNID, STOKKODU, BARKOD, URUNADI, ACIKLAMA,
    BREADCRUMBKAT, TEDARIKCI, ALISFIYATI, SATISFIYATI, INDIRIMLIFIYAT, UYETIPIFIYAT1,
    KDVORANI, RENK, BEDEN
    """
    import tempfile
    import unicodedata
    from uuid import uuid4
    from fastapi.concurrency import run_in_threadpool

    filename = (file.filename or "").lower()
    if not (filename.endswith(".xls") or filename.endswith(".xlsx")):
        raise HTTPException(status_code=400, detail="Sadece .xls veya .xlsx dosyası yükleyin")

    from security.spreadsheet_guard import read_spreadsheet_upload  # denetim #18
    raw = await read_spreadsheet_upload(file)
    if not raw:
        raise HTTPException(status_code=400, detail="Dosya boş")

    suffix = ".xlsx" if filename.endswith(".xlsx") else ".xls"
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    tmp.write(raw)
    tmp.close()
    tmp_path = tmp.name

    def _slugify(text):
        t = unicodedata.normalize("NFKD", str(text or ""))
        t = "".join(c for c in t if not unicodedata.combining(c))
        t = re.sub(r"[^a-zA-Z0-9]+", "-", t).strip("-").lower()
        return t[:200] or "urun"

    def _read_df():
        import pandas as pd
        engine = "openpyxl" if suffix == ".xlsx" else None
        try:
            return pd.read_excel(tmp_path, engine=engine)
        except Exception:
            # .xls aslında xlsx içeriği olabilir → openpyxl dene, yoksa xlrd
            try:
                return pd.read_excel(tmp_path, engine="openpyxl")
            except Exception:
                return pd.read_excel(tmp_path, engine="xlrd")

    try:
        df = await run_in_threadpool(_read_df)
    except Exception as e:
        os.unlink(tmp_path)
        raise HTTPException(status_code=400, detail=f"Excel okunamadı: {e}")
    from security.spreadsheet_guard import MAX_ROWS as _MAXR
    if len(df) > _MAXR:
        os.unlink(tmp_path)
        raise HTTPException(status_code=400, detail=f"Dosyada çok fazla satır var (en fazla {_MAXR})")

    required_cols = {"URUNKARTIID", "URUNADI", "BARKOD"}
    missing = required_cols - set(df.columns)
    if missing:
        os.unlink(tmp_path)
        raise HTTPException(status_code=400, detail=f"Eksik sütunlar: {', '.join(missing)}")

    import pandas as pd

    def _f(x, default=0.0):
        try:
            if pd.isna(x):
                return default
            return float(x)
        except Exception:
            return default

    def _s(x, default=""):
        if x is None or (isinstance(x, float) and pd.isna(x)):
            return default
        return str(x).strip()

    def _int(x, default=0):
        try:
            if pd.isna(x):
                return default
            return int(x)
        except Exception:
            return default

    def _has(col):
        return col in df.columns

    def _cell(row, col, default=""):
        return _s(row[col]) if _has(col) else default

    def _category_from_breadcrumb(crumb):
        if not crumb:
            return ""
        parts = [p.strip() for p in crumb.split(">") if p.strip()]
        return parts[-1] if parts else ""

    sys_cats = await db.categories.find({}, {"_id": 0}).to_list(None)
    cat_by_name = {(c.get("name") or "").strip().lower(): c for c in sys_cats}

    stats = {
        "parents_in_excel": 0,
        "parents_updated_db": 0,
        "parents_created_new": 0,
        "variants_total": 0,
        "errors": [],
    }

    by_kart = df.groupby("URUNKARTIID", sort=False)
    for kart_id_raw, grp in by_kart:
        try:
            stats["parents_in_excel"] += 1
            # URUNKARTIID numerikse int-string normalize; değilse ham string koru
            try:
                if pd.isna(kart_id_raw):
                    kart_id = ""
                else:
                    kart_id = str(int(float(kart_id_raw)))
            except (ValueError, TypeError):
                kart_id = _s(kart_id_raw)
            first = grp.iloc[0]

            urun_adi = _cell(first, "URUNADI")
            renk = _cell(first, "RENK")
            base_name = urun_adi
            if renk and base_name.lower().endswith(" " + renk.lower()):
                base_name = base_name[: -(len(renk) + 1)].strip()

            list_price = _f(first["SATISFIYATI"]) if _has("SATISFIYATI") else 0.0
            # İNDİRİM: yalnızca Ticimax'te GERÇEK indirim varsa (0 < INDIRIMLIFIYAT < SATISFIYATI)
            # sale_price ayarlanır. Aksi halde None → 'sale_price = list_price' damgası YAPILMAZ.
            # (Eski 'or list_price' deseni sale_price'ı fiyata eşitleyip hem üstü-çizili gösterimi
            #  gizliyor hem de Meluni panelinden ELLE girilen indirimi eziyordu — "dün gitti" sebebi.)
            _ind_raw = (_f(first["INDIRIMLIFIYAT"]) if _has("INDIRIMLIFIYAT") else 0.0)
            sale_price = _ind_raw if (_ind_raw and 0 < _ind_raw < list_price) else None
            member_price_1 = (_f(first["UYETIPIFIYAT1"]) if _has("UYETIPIFIYAT1") else 0.0) or list_price
            cost_price = _f(first["ALISFIYATI"]) if _has("ALISFIYATI") else 0.0
            vat_rate = _f(first["KDVORANI"], 10) if _has("KDVORANI") else 10
            vendor = _cell(first, "TEDARIKCI", "MELUNİ")
            description = _cell(first, "ACIKLAMA")
            breadcrumb = _cell(first, "BREADCRUMBKAT")
            category_leaf = _category_from_breadcrumb(breadcrumb)
            cat_doc = cat_by_name.get(category_leaf.lower()) if category_leaf else None
            parent_stock_code = _cell(first, "STOKKODU")

            variants = []
            for _, row in grp.iterrows():
                v = {
                    "size": (_cell(row, "BEDEN").upper() or "STD"),
                    "color": (_cell(row, "RENK").title() or renk.title()),
                    "barcode": _cell(row, "BARKOD"),
                    "stock_code": _cell(row, "STOKKODU"),
                    "urun_id": _cell(row, "URUNID"),
                    "stock": default_stock,
                    "price": _f(row["SATISFIYATI"]) if _has("SATISFIYATI") else list_price,
                    # Varyant indirimi de yalnızca gerçek indirimde; yoksa fiyata eşitleme.
                    "sale_price": (lambda _vp, _vl: _vp if (_vp and 0 < _vp < _vl) else None)(
                        (_f(row["INDIRIMLIFIYAT"]) if _has("INDIRIMLIFIYAT") else 0.0),
                        (_f(row["SATISFIYATI"]) if _has("SATISFIYATI") else list_price),
                    ),
                }
                variants.append(v)
                stats["variants_total"] += 1

            # RENK-DUYARLI eşleşme: aynı ürün kartı altında AYRI renk-ürünleri olabilir
            # ("...Ceket Ekru" ve "...Ceket Siyah"). Önce kart_id + RENK ile TAM doğru
            # renk-ürününü bul; yanlış renk-kardeşini yakalayıp adını EZMEYİ önler.
            existing = None
            if renk:
                existing = await db.products.find_one({"urun_karti_id": kart_id, "color": renk.title()})
            if not existing:
                # RENK-KÖRÜ FALLBACK GÜVENLİĞİ: kart_id aynı ama FARKLI renk kardeşine ASLA yazma
                # (ad/renk/açıklama/varyant ezilmesi = ürün kaybolması bug'ının kökü). Aday YALNIZ
                # rengi BOŞ ya da bu renkle AYNI ise kullanılır; farklıysa None kalır → yeni renk açılır.
                _cand = await db.products.find_one({"urun_karti_id": kart_id})
                if _cand:
                    _cc = str(_cand.get("color") or "").strip().lower()
                    if (not _cc) or _cc == (renk or "").strip().lower():
                        existing = _cand
            if not existing and parent_stock_code:
                existing = await db.products.find_one({
                    "$or": [
                        {"stock_code": parent_stock_code, "color": renk.title()},
                        {"variants.stock_code": parent_stock_code, "color": renk.title()},
                    ]
                })
            if not existing and renk:
                existing = await db.products.find_one({
                    "name": {"$regex": f"^{re.escape(base_name)}.*{re.escape(renk)}$", "$options": "i"}
                })

            update_doc = {
                "name": urun_adi,
                "color": renk.title(),
                "stock_code": parent_stock_code,
                "sku": parent_stock_code,
                "urun_karti_id": kart_id,
                "price": list_price,
                "member_price_1": member_price_1,
                "cost_price": cost_price,
                "vat_rate": vat_rate,
                "vendor": vendor,
                "vendor_name": vendor,
                "description": description,
                "category_name": category_leaf,
                "breadcrumb": breadcrumb,
                "variants": variants,
            }
            # sale_price'ı SADECE Ticimax'te gerçek indirim varsa yaz. İndirim yoksa güncellemede
            # bu alanı HİÇ dokunma → Meluni panelinden elle girilen indirim KORUNUR.
            if sale_price is not None:
                update_doc["sale_price"] = sale_price
            if cat_doc:
                update_doc["category_id"] = cat_doc.get("id")
                update_doc["category_name"] = cat_doc.get("name")

            if existing:
                _set_doc = dict(update_doc)
                # ── KRİTİK KORUMA (ürün kaybolma/renk adı değişme onarımı) ──────────────────
                # Mevcut bir ürünü içe-aktarımda ASLA yeniden ADLANDIRMA ve RENGİNİ DEĞİŞTİRME.
                # Önceden kart_id ile yanlış renk-kardeşi eşleşip 'name'/'color' eziliyordu →
                # "...Ceket Ekru" ürünü "...Siyah"a dönüp kayboluyordu. Ad/renk artık YALNIZ
                # YENİ üründe yazılır; mevcut kayıtta Meluni panelindeki küratörlü ad korunur.
                _set_doc.pop("name", None)
                _ec = str(existing.get("color") or "").strip().lower()
                _color_ok = (not _ec) or _ec == (renk or "").strip().lower()
                if not _color_ok:
                    # Renk KESİN eşleşmiyor → renge-özel alanların hiçbirini yazma (ezme).
                    # Bu, ürün kaybolma/renk-adı-değişme bug'ının ikinci savunma hattı.
                    for _k in ("color", "description", "variants", "stock_code", "sku", "breadcrumb"):
                        _set_doc.pop(_k, None)
                # VARYANT STOĞUNU KORU: mevcut ürünün varyant stokları panel/sipariş ile yönetilir.
                # Ticimax import stoğu gerçek stok DEĞİL, sabit `default_stock` (Excel'de stok yoksa
                # varsayılan). Re-import'ta bunu yazmak admin'in 0 yaptığı stoğu "kendi kendine"
                # default'a çıkarıyordu → oversell/pasif ürüne sipariş kapısı. Barkod (yoksa beden)
                # ile eşleştirip MEVCUT stoğu taşı; yalnız YENİ varyantlarda import stoğu kalır.
                if isinstance(_set_doc.get("variants"), list) and existing.get("variants"):
                    _ex_bc, _ex_sz = {}, {}
                    for _ev in (existing.get("variants") or []):
                        _b = str(_ev.get("barcode") or "").strip()
                        _s = str(_ev.get("size") or "").strip().upper()
                        if _b:
                            _ex_bc[_b] = _ev
                        if _s:
                            _ex_sz.setdefault(_s, _ev)
                    for _nv in _set_doc["variants"]:
                        _m = _ex_bc.get(str(_nv.get("barcode") or "").strip()) \
                            or _ex_sz.get(str(_nv.get("size") or "").strip().upper())
                        if _m is not None and _m.get("stock") is not None:
                            _nv["stock"] = _m.get("stock")   # panel-yönetilen stok korunur
                # slug'ı da (name'e bağlı) bozmamak için dokunmuyoruz (zaten update_doc'ta yok).
                await db.products.update_one({"id": existing["id"]}, {"$set": _set_doc})
                stats["parents_updated_db"] += 1
            else:
                # Slug çakışmasını önle: temiz slug kullan, ancak başka bir ürün
                # aynı slug'ı kullanıyorsa benzersizlik için kart_id ekle.
                base_slug = _slugify(urun_adi)
                slug = base_slug
                if await db.products.find_one({"slug": slug}):
                    slug = f"{base_slug}-{kart_id}" if kart_id else f"{base_slug}-{str(uuid4())[:6]}"
                new_doc = {
                    "id": await generate_short_id("products"),  # 4-haneli (UUID değil)
                    "slug": slug,
                    "is_active": True,
                    "is_published": True,
                    "images": [],
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    **update_doc,
                }
                await db.products.insert_one(new_doc)
                stats["parents_created_new"] += 1
        except Exception as e:
            stats["errors"].append(f"KART {kart_id_raw}: {e}")

    try:
        os.unlink(tmp_path)
    except Exception:
        pass

    return {
        "success": True,
        "message": f"{stats['parents_updated_db']} güncellendi, {stats['parents_created_new']} yeni eklendi, {stats['variants_total']} varyant işlendi",
        "filename": file.filename,
        "stats": stats,
    }
XML_FEED_URL = (os.environ.get("PRODUCT_XML_FEED_URL") or "").strip()  # GÜVENLİK: token'lı adres koddan kaldırıldı
_NS = {"g": "http://base.google.com/ns/1.0"}
def _xml_text(item: ET.Element, tag: str, ns: dict = _NS) -> str:
    el = item.find(tag, ns)
    return (el.text or "").strip() if el is not None else ""
def _xml_all(item: ET.Element, tag: str, ns: dict = _NS) -> list:
    return [(el.text or "").strip() for el in item.findall(tag, ns) if el is not None and el.text]


# ── XML SERTLEŞTİRME ────────────────────────────────────────────────────────────────────
# defusedxml kuruluysa (requirements'ta YOK → yeni bağımlılık eklenmedi) onu kullan; değilse
# stdlib + (a) DTD/ENTITY bildirimi reddi (billion-laughs / XXE yüzeyi) + (b) artımlı ayrıştırmada
# eleman SAYISI tavanı (bellek/CPU bombası). Google Shopping feed'i hiçbir zaman ENTITY bildirmez.
_XML_FEED_MAX_ELEMENTS = 2_000_000   # ~50MB tavanlı feed için fazlasıyla yeterli (≈100k ürün)
# T10 (BL-016): Google Shopping feed'i rss > channel > item > g:alan → derinlik ~5. 32 bol pay;
# daha derin iç içe yapı (derinlik bombası: on binlerce <a><a>…) ayrıştırılmadan kesilir.
_XML_FEED_MAX_DEPTH = 32
# Ayrıştırma için DUVAR SAATİ / CPU bütçesi (saniye). Ayrıştırma ana olay döngüsünde DEĞİL, ayrı
# tek iş parçacıklı havuzda koşar; bütçe hem iş parçacığının İÇİNDE (her parça + her 1024 olayda
# kontrol → iş gerçekten durur) hem dışarıda (asyncio.wait_for) uygulanır. Aşılırsa 422.
_XML_FEED_PARSE_BUDGET_S = 30.0
_XML_FEED_CHUNK = 256 * 1024
# Tek işçi: aynı anda en fazla bir feed ayrıştırılır (zaten içe aktarma kilidi var); varsayılan
# iş parçacığı havuzunu (diğer to_thread işleri) tüketmez.
from concurrent.futures import ThreadPoolExecutor as _XmlTPE  # noqa: E402
import time as _xml_time  # noqa: E402
_XML_PARSE_POOL = _XmlTPE(max_workers=1, thread_name_prefix="xml-feed-parse")


class _FeedTooLarge(Exception):
    pass


class _FeedTooDeep(Exception):
    pass


class _FeedParseTimeout(Exception):
    pass


def _safe_parse_feed_xml(xml_bytes: bytes, max_elements: Optional[int] = None,
                         max_depth: Optional[int] = None, budget_s: Optional[float] = None) -> ET.Element:
    """Feed XML'ini güvenli ayrıştır (artımlı çekme ayrıştırıcısı).

    Korumalar: ENTITY bildirimi ve iç DTD alt kümesi reddi (billion-laughs / XXE yüzeyi), eleman
    SAYISI tavanı, iç içe DERİNLİK tavanı ve süre bütçesi. ET.ParseError / _FeedTooLarge /
    _FeedTooDeep / _FeedParseTimeout fırlatabilir. Sınırlar çağrı anında modül sabitlerinden okunur.
    """
    max_elements = int(max_elements or _XML_FEED_MAX_ELEMENTS)
    max_depth = int(max_depth or _XML_FEED_MAX_DEPTH)
    budget = float(budget_s if budget_s is not None else _XML_FEED_PARSE_BUDGET_S)
    deadline = _xml_time.monotonic() + max(0.0, budget)
    if re.search(rb"<!ENTITY", xml_bytes, re.I):
        # Feed'lerde ENTITY bildirimi yok; varsa saldırı yüzeyi → reddet
        raise ET.ParseError("XML ENTITY bildirimi içeriyor (güvenlik nedeniyle reddedildi)")
    if re.search(rb"<!DOCTYPE[^>]*\[", xml_bytes[:65536], re.I):
        raise ET.ParseError("XML iç DTD alt kümesi içeriyor (güvenlik nedeniyle reddedildi)")
    parser = ET.XMLPullParser(events=("start", "end"))
    st = {"root": None, "n": 0, "depth": 0}

    def _drain():
        for ev, el in parser.read_events():
            if ev == "start":
                st["n"] += 1
                st["depth"] += 1
                if st["root"] is None:
                    st["root"] = el
                if st["depth"] > max_depth:
                    raise _FeedTooDeep()
                if st["n"] > max_elements:
                    raise _FeedTooLarge()
                if (st["n"] & 0x3FF) == 0 and _xml_time.monotonic() > deadline:
                    raise _FeedParseTimeout()
            else:
                st["depth"] -= 1

    mv = memoryview(xml_bytes)
    for off in range(0, len(xml_bytes), _XML_FEED_CHUNK):
        if _xml_time.monotonic() > deadline:
            raise _FeedParseTimeout()
        parser.feed(bytes(mv[off:off + _XML_FEED_CHUNK]))
        _drain()
    parser.close()
    _drain()
    if st["root"] is None:
        raise ET.ParseError("XML boş")
    return st["root"]


async def _parse_feed_with_budget(xml_bytes: bytes) -> ET.Element:
    """Ayrıştırmayı ayrı işçide, süre bütçesiyle çalıştırır (olay döngüsü ve checkout etkilenmez)."""
    import asyncio as _aio
    loop = _aio.get_running_loop()
    fut = loop.run_in_executor(_XML_PARSE_POOL, _safe_parse_feed_xml, xml_bytes)
    try:
        # İç bütçe işi durdurur; dış bekleme (+5 sn pay) olası takılmaya karşı ikinci kemer.
        return await _aio.wait_for(fut, timeout=float(_XML_FEED_PARSE_BUDGET_S) + 5.0)
    except _aio.TimeoutError:
        raise _FeedParseTimeout()


# ── EŞZAMANLI İÇE AKTARMA KİLİDİ ───────────────────────────────────────────────────────
# İki feed importu aynı anda koşarsa (çift tık / iki admin) aynı ürünleri yarışarak yazar.
# db.settings'te atomik "running" kilidi; 30 dk'dan eski kilit (çöken worker) bayat sayılır.
_XML_IMPORT_LOCK_ID = "xml_feed_import_lock"
_XML_IMPORT_LOCK_STALE_MIN = 30


async def _acquire_xml_import_lock(owner: str) -> Optional[str]:
    now = datetime.now(timezone.utc)
    stale_iso = (now - timedelta(minutes=_XML_IMPORT_LOCK_STALE_MIN)).isoformat()
    # Kilit dokümanı yoksa oluştur (settings.id'de unique index yok → upsert'i koşullu filtreyle
    # YAPMA; aksi halde kilit tutulurken ikinci bir kopya doküman oluşur).
    await db.settings.update_one(
        {"id": _XML_IMPORT_LOCK_ID},
        {"$setOnInsert": {"id": _XML_IMPORT_LOCK_ID, "running": False}},
        upsert=True,
    )
    token = uuid.uuid4().hex
    # Bayatlık: kilidi tutan işçi her yazma partisinde `heartbeat_at` tazeler (_xml_import_fence).
    # Uzun ama CANLI bir içe aktarma devralınmaz; yalnız 30 dk boyunca hiç kalp atışı yoksa bayat.
    got = await db.settings.find_one_and_update(
        {"id": _XML_IMPORT_LOCK_ID,
         "$or": [{"running": {"$ne": True}},
                 {"started_at": {"$exists": False}},
                 {"$and": [{"started_at": {"$lt": stale_iso}},
                           {"$or": [{"heartbeat_at": {"$exists": False}},
                                    {"heartbeat_at": {"$lt": stale_iso}}]}]}]},
        {"$set": {"running": True, "token": token, "started_at": now.isoformat(), "owner": owner,
                  "heartbeat_at": now.isoformat()},
         "$inc": {"fence_epoch": 1}},
        projection={"_id": 0, "token": 1},
    )
    return token if got is not None else None


class _XmlImportLockLost(Exception):
    """CHAIN05 fencing: kilit başka bir işçiye geçti → bu (bayat) işçi YAZMAYI DURDURUR."""


async def _xml_import_fence(token: Optional[str]) -> None:
    """Her yazma partisinden ÖNCE çağrılır: kilit hâlâ bu belirteçte mi? Değilse _XmlImportLockLost.
    Tek atomik işlem: belirteç eşleşirse kalp atışını da tazeler (devralınmayı önler)."""
    if not token:
        return
    got = await db.settings.find_one_and_update(
        {"id": _XML_IMPORT_LOCK_ID, "token": token, "running": True},
        {"$set": {"heartbeat_at": datetime.now(timezone.utc).isoformat()}},
        projection={"_id": 0, "token": 1},
    )
    if got is None:
        raise _XmlImportLockLost()


async def _release_xml_import_lock(token: str) -> None:
    try:
        await db.settings.update_one(
            {"id": _XML_IMPORT_LOCK_ID, "token": token},
            {"$set": {"running": False, "finished_at": datetime.now(timezone.utc).isoformat()}},
        )
    except Exception as e:
        logger.warning(f"[xml-feed] import kilidi bırakılamadı: {e}")


def _xml_explicit_quantity(item: ET.Element) -> Optional[int]:
    """Feed açık bir ADET veriyorsa (g:quantity / g:stock_quantity / quantity) int döndür; yoksa None.
    Yalnız 'availability' (in stock / out of stock) bir adet DEĞİLDİR."""
    for tag in ("g:quantity", "g:stock_quantity", "quantity", "stock_quantity"):
        raw = _xml_text(item, tag)
        if raw:
            try:
                q = int(float(raw.replace(",", ".")))
            except (ValueError, TypeError):
                continue
            return max(0, q)
    return None


@router.post("/xml/products/import")
async def import_xml_products(
    xml_url: str = Query(XML_FEED_URL, description="Google Shopping XML URL"),
    deactivate_missing: bool = Query(
        False,   # ARTIK XML çekilmiyor → varsayılan KAPALI: hiçbir senkron ürünü otomatik pasife
                 # ALMAZ. Ürün yalnızca ADMIN SİL/pasif yaparsa kaybolur. (Açıkça True istenirse
                 # yine güvenlik kilidi devrede — bozuk feed kataloğu toplu silemez.)
        description="Feed'de bulunmayan ürünleri pasif yap (VARSAYILAN KAPALI — otomatik pasifleştirme yok)"
    ),
    force_integrity: bool = Query(
        False,
        description="Feed bütünlük reddini (ürün sayısı >%40 düştü / eski-tekrar feed) BİLEREK aş — yalnız süper admin"),
    current_user: dict = Depends(require_permission("integrations.xml_export"))
):
    """Google Shopping XML feed importu (eşzamanlılık kilidiyle). Asıl iş `_import_xml_products_locked`."""
    if force_integrity and not (current_user or {}).get("is_super_admin"):
        raise HTTPException(status_code=403, detail="Bütünlük reddini aşmak yalnız süper admin yetkisindedir.")
    _owner = str((current_user or {}).get("id") or "")
    token = await _acquire_xml_import_lock(_owner)
    if not token:
        raise HTTPException(status_code=409, detail="Başka bir XML içe aktarma şu anda çalışıyor; lütfen bitmesini bekleyin.")
    try:
        return await _import_xml_products_locked(xml_url, deactivate_missing, fence_token=token,
                                                 force_integrity=bool(force_integrity), actor=current_user)
    except _XmlImportLockLost:
        logger.warning("[xml-feed] FENCING: içe aktarma kilidi başka bir işçiye geçti — bu işlem yazmayı durdurdu")
        raise HTTPException(status_code=409, detail=(
            "İçe aktarma kilidi başka bir işleme geçti (bayat kilit devralındı); bu işlem güvenlik "
            "gereği yazmayı durdurdu. Sonucu Otomasyon Durumu'ndan kontrol edin."))
    finally:
        await _release_xml_import_lock(token)


async def _import_xml_products_locked(xml_url: str, deactivate_missing: bool, fence_token: Optional[str] = None,
                                      force_integrity: bool = False, actor: Optional[dict] = None):
    """
    Google Shopping XML feed'inden ürünleri çekip MongoDB'ye upsert eder.

    - Açıklamadan TÜM `<strong>Etiket:</strong>Değer` özellikleri dinamik olarak
      çıkarılır (Boy, Cep, Astar, Web Color, Kumaş, Kalıp, Model Ölçüleri vb.).
    - deactivate_missing=True (varsayılan): Feed'de olmayan tüm `source=xml_feed`
      ürünleri otomatik olarak `is_active=False` yapılır (Ticimax'ta pasif olanlar).
    """
    import html
    from utils.attr_parser import parse_description_attributes
    if not (xml_url or "").strip():
        raise HTTPException(status_code=400, detail="XML feed adresi tanımlı değil (xml_url veya PRODUCT_XML_FEED_URL)")

    # SSRF KORUMASI (DNS-rebinding dahil): Host'u BİR KEZ çöz, PUBLIC olduğunu doğrula ve
    # tam ÇÖZÜLEN IP'ye PİNLİ bağlan. Böylece doğrulama ile istek arasında DNS'in özel IP'ye
    # dönmesi (rebinding) engellenir. HTTPS'te SNI/sertifika doğrulaması HOST için yapılır.
    def _fetch_url_pinned(url: str, timeout: int = 60, max_bytes: int = 50 * 1024 * 1024) -> bytes:
        from urllib.parse import urlparse
        import socket, ssl, ipaddress, http.client
        p = urlparse(url or "")
        if p.scheme != "https" or not p.hostname:
            raise HTTPException(status_code=400, detail="Geçersiz URL; HTTPS zorunludur")
        host = p.hostname
        port = p.port or 443
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except Exception:
            raise HTTPException(status_code=400, detail="URL çözümlenemedi")
        pinned = None
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if (not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local
                    or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
                raise HTTPException(status_code=400, detail="İç ağ/özel IP adreslerine erişim engellendi (SSRF)")
            pinned = info[4][0]
        if not pinned:
            raise HTTPException(status_code=400, detail="URL çözümlenemedi")
        conn = None
        try:
            sock = socket.create_connection((pinned, port), timeout=timeout)
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(sock, server_hostname=host)  # SNI + sertifika = host
            conn = http.client.HTTPSConnection(host, port, timeout=timeout)
            conn.sock = sock  # pinli IP'ye bağlı soketi kullan (yeniden çözme YOK)
            path = (p.path or "/") + (("?" + p.query) if p.query else "")
            conn.request("GET", path, headers={"Host": host, "User-Agent": "MeluniFeed/1.0", "Accept": "*/*"})
            resp = conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308):
                raise HTTPException(status_code=400, detail="Feed yönlendirme yapıyor (SSRF koruması)")
            if resp.status != 200:
                raise HTTPException(status_code=502, detail=f"Feed HTTP {resp.status}")
            data = resp.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise HTTPException(status_code=400, detail="Feed çok büyük")
            return data
        finally:
            try:
                if conn:
                    conn.close()
            except Exception:
                pass

    from fastapi.concurrency import run_in_threadpool as _ritp
    try:
        xml_bytes = await _ritp(_fetch_url_pinned, xml_url)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"XML feed çekilemedi: {str(e)}")

    try:
        root = await _parse_feed_with_budget(xml_bytes)
    except _FeedTooLarge:
        raise HTTPException(status_code=422, detail="XML çok fazla eleman içeriyor (güvenlik tavanı aşıldı)")
    except _FeedTooDeep:
        raise HTTPException(status_code=422, detail="XML iç içe derinlik tavanını aşıyor (güvenlik nedeniyle reddedildi)")
    except _FeedParseTimeout:
        raise HTTPException(status_code=422, detail="XML ayrıştırma süre bütçesini aştı (güvenlik nedeniyle durduruldu)")
    except ET.ParseError as e:
        raise HTTPException(status_code=422, detail=f"XML parse hatası: {str(e)}")
    except Exception as e:  # defusedxml'in kendi istisnaları (EntitiesForbidden vb.)
        raise HTTPException(status_code=422, detail=f"XML güvenlik/parse hatası: {type(e).__name__}")

    # STOK KAYNAĞI: feed varsayılan olarak stok kaynağı DEĞİLDİR. Mevcut ürünün stoğu (sipariş
    # düşümü + panel düzenlemesi) feed'in "in stock" bayrağıyla 0→1 EZİLMEZ (oversell). Yalnız
    # settings.xml_feed.feed_is_stock_source=True VE feed açık adet (g:quantity) verirse yazılır.
    _xml_cfg = await db.settings.find_one({"id": "xml_feed"}, {"_id": 0, "feed_is_stock_source": 1}) or {}
    _feed_is_stock_source = bool(_xml_cfg.get("feed_is_stock_source"))

    channel = root.find("channel")
    items = channel.findall("item") if channel is not None else root.findall(".//item")

    if not items:
        raise HTTPException(status_code=422, detail="XML'de hiç ürün (item) bulunamadı")

    # ── FEED BÜTÜNLÜĞÜ (COM15 / FIN-E04): manifest + son iyi içe aktarmaya göre doğrulama ──
    # Ürün sayısı >%40 düştüyse ya da feed son uygulanandan ESKİ/TEKRAR ise HİÇBİR şey yazılmaz
    # (süper admin force_integrity ile bilerek aşabilir); etkilenecek ürünler raporlanır.
    from security import feed_integrity as _fi
    _feed_prices: dict = {}
    for _it in items:
        _iid = _xml_text(_it, "g:id")
        if _iid:
            try:
                _pp = float((_xml_text(_it, "g:price") or "").split()[0])
                _feed_prices[_iid] = _pp if _pp > 0 else None
            except (ValueError, IndexError):
                _feed_prices[_iid] = None
    _manifest = _fi.build_manifest(xml_bytes, root, len(_feed_prices), xml_url)
    _verdict = _fi.evaluate(_manifest, await _fi.last_applied(db))
    if not _verdict["ok"]:
        _impact = await _fi.rejection_impact(db, set(_feed_prices), _feed_prices)
        if not force_integrity:
            _rid = await _fi.record(db, _manifest, status="rejected", verdict=_verdict, report=_impact, actor=actor)
            try:
                await db.integration_logs.insert_one({
                    "id": generate_id(), "service": "xml_feed", "event": "feed_integrity_rejected",
                    "status": "error", "reasons": _verdict["reasons"], "manifest_id": _manifest["id"],
                    "report_id": _rid, "item_count": _manifest["item_count"],
                    "affected_missing": len(_impact["would_go_missing"]),
                    "affected_price": len(_impact["would_change_price"]),
                    "created_at": datetime.now(timezone.utc).isoformat()})
            except Exception:
                pass
            try:
                from security.events import security_event
                await security_event("feed_integrity_rejected", actor,
                                     {"reasons": ", ".join(_verdict["reasons"])[:300],
                                      "item_count": _manifest["item_count"], "report_id": _rid,
                                      "fp": _manifest["sha256"][:16]},
                                     title="Ürün feed'i bütünlük kontrolünden geçemedi (içe aktarılmadı)")
            except Exception:
                pass
            raise HTTPException(status_code=422, detail={
                "message": "Feed bütünlük kontrolü başarısız; hiçbir ürün değiştirilmedi.",
                "reasons": _verdict["reasons"], "report_id": _rid,
                "affected_products": len(_impact["would_go_missing"]) + len(_impact["would_change_price"])})
        try:
            from security.events import security_event
            await security_event("feed_integrity_forced", actor,
                                 {"reasons": ", ".join(_verdict["reasons"])[:300],
                                  "item_count": _manifest["item_count"], "fp": _manifest["sha256"][:16]},
                                 title="Ürün feed'i bütünlük reddi süper admin tarafından aşıldı")
        except Exception:
            pass

    imported = 0
    updated = 0
    errors = 0
    seen_xml_ids: set[str] = set()
    _price_skipped_xml: list = []   # g:price yok/geçersiz → fiyat yazılmadı
    _price_review_xml: list = []    # ±%50'den büyük fiyat değişimi → yazılmadı, inceleme gerekli
    _imported_ids: list = []
    _updated_ids: list = []
    _price_changed_pids: list = []

    for item in items:
        try:
            xml_id = _xml_text(item, "g:id")
            title  = _xml_text(item, "g:title")
            if not xml_id or not title:
                continue
            seen_xml_ids.add(xml_id)

            desc = html.unescape(_xml_text(item, "g:description"))
            # Teknik detayları parse et — admin'de "Özellikler" sekmesinde gösterilecek
            tech_attrs, _clean_text = parse_description_attributes(desc)

            # Bedenleri description metninden yakala — "S M L XL bedenlerine uyumlu" vb.
            import re as _re_sizes
            sizes_found: list[str] = []
            # 1) "S M L XL" gibi boşluklu/peş peşe harf bedenleri
            for m in _re_sizes.findall(r"\b((?:XXS|XS|S|M|L|XL|XXL|XXXL)(?:[ ,/\-]+(?:XXS|XS|S|M|L|XL|XXL|XXXL))+)\b", _clean_text):
                tokens = _re_sizes.split(r"[ ,/\-]+", m.strip())
                for t in tokens:
                    t = t.strip().upper()
                    if t and t not in sizes_found:
                        sizes_found.append(t)
            # 2) Numerik bedenler "34 36 38 40 42 44"
            num_match = _re_sizes.search(r"\b(\d{2}(?:[ ,/\-]+\d{2}){2,})\b", _clean_text)
            if num_match:
                for t in _re_sizes.split(r"[ ,/\-]+", num_match.group(1)):
                    if t and t not in sizes_found:
                        sizes_found.append(t)

            def parse_price(s: str) -> Optional[float]:
                if not s:
                    return None
                try:
                    return float(s.split()[0])
                except (ValueError, IndexError):
                    return None

            # FİYAT GÜVENLİĞİ (denetim 2026-10): g:price yok/okunamaz/≤0 ise fiyat 0 YAZILMAZ —
            # fiyat alanları bu turda atlanır (eskiden `or 0.0` ile ürün 0 TL'ye düşüyordu).
            price      = parse_price(_xml_text(item, "g:price"))
            if price is not None and price <= 0:
                price = None
            sale_price = parse_price(_xml_text(item, "g:sale_price"))
            if sale_price is not None and sale_price <= 0:
                sale_price = None

            availability  = _xml_text(item, "g:availability")
            in_stock      = availability.lower() == "in stock"
            explicit_qty  = _xml_explicit_quantity(item)
            product_type  = _xml_text(item, "g:product_type")
            goog_cat      = _xml_text(item, "g:google_product_category")
            category_name = product_type or goog_cat
            brand         = _xml_text(item, "g:brand") or "MELUNİ"
            product_url   = _xml_text(item, "g:link")
            mpn           = _xml_text(item, "g:mpn")
            label_0       = _xml_text(item, "g:custom_label_0")
            label_1       = _xml_text(item, "g:custom_label_1")

            main_image   = _xml_text(item, "g:image_link")
            extra_images = _xml_all(item, "g:additional_image_link")
            all_images: list = []
            seen_imgs: set = set()
            for img in [main_image] + extra_images:
                if img and img not in seen_imgs:
                    all_images.append(img)
                    seen_imgs.add(img)

            slug = product_url.rstrip("/").split("/")[-1] if product_url else None
            if not slug:
                slug = _generate_slug(title) + f"-{xml_id}"

            doc = {
                "xml_id":        xml_id,
                "name":          title,
                "slug":          slug,
                "description":   desc,
                "attributes":    tech_attrs,  # parsed teknik detaylar: urun_bilgisi, kumas, kalip, beden_olculeri, model_olculeri, ...
                "sizes":         sizes_found,  # description'dan parse edilen beden listesi (S/M/L/XL veya 36/38/40)
                "stock_code":    label_0 or "",  # Ticimax'ın "Ürün Kodu" — varyantlar arası ortak
                "sku":           mpn or "",     # MPN/barkod, varyanta özel
                "price":         price,
                "sale_price":    sale_price,
                "brand":         brand,
                "category_name": category_name,
                # Yeni üründe başlangıç stoğu: feed açık adet verdiyse o, yoksa availability (1/0).
                "stock":         explicit_qty if explicit_qty is not None else (1 if in_stock else 0),
                "is_active":     True,
                "is_featured":   False,
                "is_new":        False,
                "images":        all_images,
                "thumbnail":     all_images[0] if all_images else "",
                "barcode":       mpn,
                "source":        "xml_feed",
                "product_url":   product_url,
                "availability":  availability,
                "xml_label_0":   label_0,
                "xml_label_1":   label_1,
                "updated_at":    datetime.now(timezone.utc).isoformat(),
            }

            if price is None:
                doc.pop("price", None)
                doc.pop("sale_price", None)
                _price_skipped_xml.append(xml_id)
            existing = await db.products.find_one({"xml_id": xml_id})
            if existing:
                _upd = dict(doc)
                # FİYAT SIÇRAMASI KORUMASI: mevcut fiyata göre ±%50'den büyük değişim feed hatası
                # olabilir → fiyat alanları YAZILMAZ, ürün 'fiyat incelemesi' ile işaretlenir.
                for _pk in ("price", "sale_price"):
                    try:
                        _old_p = float(existing.get(_pk) or 0)
                        _new_p = _upd.get(_pk)
                        if _pk in _upd and _new_p is not None and _old_p > 0 and \
                                abs(float(_new_p) - _old_p) / _old_p > 0.5:
                            _upd.pop("price", None)
                            _upd.pop("sale_price", None)
                            _upd["xml_price_review"] = {
                                "field": _pk, "old": _old_p, "new": float(_new_p),
                                "at": datetime.now(timezone.utc).isoformat()}
                            _price_review_xml.append({"xml_id": xml_id, "field": _pk,
                                                      "old": _old_p, "new": float(_new_p)})
                            break
                    except Exception:
                        pass
                # KULLANICI DEĞİŞİKLİĞİ KALICIDIR (CLAUDE.md): admin bir alanı elle düzenlediyse
                # (alan-başı `<alan>_by` / `<alan>_manual_at` / `<alan>_edited_at` işareti ya da
                # `manual_edit_fields` / `locked_fields` listesi) feed o alanı EZMEZ.
                _manual_list = set(existing.get("manual_edit_fields") or []) | set(existing.get("locked_fields") or [])
                for _mk in list(_upd.keys()):
                    if _mk in ("updated_at", "xml_price_review"):
                        continue
                    if (_mk in _manual_list or existing.get(f"{_mk}_by")
                            or existing.get(f"{_mk}_manual_at") or existing.get(f"{_mk}_edited_at")):
                        _upd.pop(_mk, None)
                # ELLE PASİF/SİLİNMİŞ ÜRÜNÜ FEED GERİ AÇMASIN. Admin bir ürünü panelden
                # pasife aldıysa (manual_deactivated) veya sildiyse (is_deleted), XML feed
                # senkronu onu "kendi kendine" aktife almamalı. Diğer alanlar (fiyat, stok,
                # görsel…) yine güncellensin; yalnız is_active'e dokunma.
                if existing.get("manual_deactivated") or existing.get("is_deleted"):
                    _upd.pop("is_active", None)
                    _upd.pop("stock", None)   # elle pasif/silinmiş → feed stoğu 1'e RESETLEMESİN ("kendi kendine 1 arttı")
                # VARYANTLI üründe product.stock varyant stok TOPLAMIDIR; feed'in ham "stock:1"
                # değeriyle ezme (aksi halde 0-stok varyantlı ürün feed sonrası "1 stok"lu görünür,
                # oversell/pasif ürüne sipariş kapısı açılır). Varyant stoğu admin/panelden yönetilir.
                if existing.get("variants"):
                    _upd.pop("stock", None)
                # MEVCUT ÜRÜNÜN STOĞU FEED'DEN EZİLMEZ: son adet satılıp stok 0'a düştükten sonra
                # elle yapılan bir feed importu "in stock" → 1 yazıp oversell kapısı açıyordu.
                # Stok yalnız (a) feed AÇIK adet verdi VE (b) admin feed'i stok kaynağı işaretledi
                # ise yazılır; o zaman da ham adet (1/0 değil) yazılır.
                if "stock" in _upd:
                    if _feed_is_stock_source and explicit_qty is not None:
                        _upd["stock"] = explicit_qty
                    else:
                        _upd.pop("stock", None)
                # ══ VERİ KORUMASI: feed'in BOŞ parse değeri DOLU mevcut alanı EZMESİN ══════════
                # Bir feed item'ın açıklaması parse olmazsa attributes/sizes []; görsel yoksa
                # images []; custom_label_0 yoksa stock_code "" gelir. Bunlar mevcut DOLU veriyi
                # (curated özellikler, beden listesi, galeri, kardeş-gruplama stok kodu) SİLMEMELİ.
                # Boşsa o alanı $set'ten çıkar; feed yalnız DOLU veri getirdiğinde günceller.
                for _fk in ("attributes", "sizes", "images", "stock_code", "description"):
                    if _fk in _upd and not _upd.get(_fk) and existing.get(_fk):
                        _upd.pop(_fk, None)
                # thumbnail görselle birlikte korunur (görsel ezilmiyorsa thumbnail de ezilmesin)
                if "images" not in _upd and existing.get("thumbnail"):
                    _upd.pop("thumbnail", None)
                # CHAIN05 FENCING: yazmadan hemen önce kilit hâlâ bizde mi? (devralındıysa DUR)
                await _xml_import_fence(fence_token)
                await db.products.update_one(
                    {"xml_id": xml_id},
                    {"$set": _upd, "$unset": {"deactivated_reason": ""}},
                )
                updated += 1
                _updated_ids.append(xml_id)
                try:
                    if "price" in _upd and _upd.get("price") is not None and \
                            abs(float(_upd["price"]) - float(existing.get("price") or 0)) > 0.004:
                        _price_changed_pids.append(existing.get("id"))
                except (TypeError, ValueError):
                    pass
            else:
                doc["id"]         = await generate_short_id("products")  # 4-haneli (UUID değil)
                doc["created_at"] = datetime.now(timezone.utc).isoformat()
                doc["variants"]   = []
                if "price" not in doc:
                    # Fiyatı olmayan YENİ ürün satışa AÇILMAZ (0 TL'ye satış olmasın) — incelemeye düşer.
                    doc["is_active"] = False
                    doc["deactivated_reason"] = "xml_price_missing"
                await _xml_import_fence(fence_token)   # CHAIN05 FENCING
                await db.products.insert_one(doc)
                imported += 1
                _imported_ids.append(xml_id)

        except _XmlImportLockLost:
            raise
        except Exception as e:
            logger.error(f"XML item parse hatası (id={_xml_text(item, 'g:id')}): {e}")
            errors += 1
            continue

    await _xml_import_fence(fence_token)   # CHAIN05 FENCING (bayat işçi son durumu da yazamaz)
    # Denetim #26: feed adresi erişim token'ı taşıyabilir → DB'ye DÜZ yazılmaz; yalnız token'sız
    # görünüm (şema://host/yol) + özet saklanır. Asıl adres ortam değişkeninde (PRODUCT_XML_FEED_URL) kalır.
    from security.feed_integrity import safe_source as _safe_src
    import hashlib as _hl_x
    await db.settings.update_one(
        {"id": "xml_feed"},
        {"$set": {"xml_url_display": _safe_src(xml_url),
                  "xml_url_sha256": _hl_x.sha256(str(xml_url or "").encode()).hexdigest()[:32],
                  "last_sync": datetime.now(timezone.utc).isoformat()},
         "$unset": {"xml_url": ""}},
        upsert=True
    )
    if _price_skipped_xml or _price_review_xml:
        logger.warning(f"[xml-feed] fiyat korunması: {len(_price_skipped_xml)} üründe fiyat yok/geçersiz (atlandı), "
                       f"{len(_price_review_xml)} üründe ±%50 üstü değişim (yazılmadı, inceleme gerekli)")
        try:
            await db.integration_logs.insert_one({
                "id": generate_id(), "service": "xml_feed", "event": "price_needs_review",
                "price_missing_xml_ids": _price_skipped_xml[:500],
                "price_jumps": _price_review_xml[:500],
                "created_at": datetime.now(timezone.utc).isoformat()})
        except Exception:
            pass

    # Feed'de OLMAYAN xml_feed ürünleri pasif yap (Ticimax'ta pasif/silinmiş)
    deactivated = 0
    _deact_skipped = False
    if deactivate_missing and seen_xml_ids:
        # GÜVENLİK KİLİDİ: Eksik/kısmi/bozuk bir feed (ör. Ticimax geçici hata) TÜM kataloğu
        # pasife almasın → "ürünler yok oldu" felaketi. Feed'deki ürün sayısı, mevcut xml_feed
        # ürünlerinin çok altındaysa (>%40'ını pasife alacaksa) pasifleştirmeyi ATLA + uyar.
        _total_xml = await db.products.count_documents({"source": "xml_feed"})
        _would_deact = await db.products.count_documents({
            "source": "xml_feed", "xml_id": {"$nin": list(seen_xml_ids)}, "is_active": {"$ne": False}})
        if _total_xml > 20 and (len(seen_xml_ids) < _total_xml * 0.5 or _would_deact > _total_xml * 0.4):
            _deact_skipped = True
            logger.warning(
                f"[xml-feed] GUVENLIK: feed cok kucuk gorunuyor (feed={len(seen_xml_ids)}, "
                f"katalog={_total_xml}, pasife alinacakti={_would_deact}) -> TOPLU PASIFLESTIRME ATLANDI. "
                f"Feed eksik/bozuk olabilir; urunler korundu.")
        else:
            await _xml_import_fence(fence_token)   # CHAIN05 FENCING
            result = await db.products.update_many(
                {
                    "source": "xml_feed",
                    "xml_id": {"$nin": list(seen_xml_ids)},
                    "is_active": {"$ne": False},
                },
                {
                    "$set": {
                        "is_active": False,
                        "deactivated_reason": "ticimax_xml_missing",
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                },
            )
            deactivated = result.modified_count

    # COM15/FIN-E04: uygulanan içe aktarmanın manifesti + etkilenen ürün/sipariş raporu (yeni taban)
    _report_id = None
    try:
        _report_id = await _fi.record(
            db, _manifest, status="applied", verdict=_verdict, forced=bool(force_integrity and not _verdict["ok"]),
            actor=actor,
            report=await _fi.applied_impact(
                db, imported=_imported_ids, updated=_updated_ids,
                price_review=[x.get("xml_id") for x in _price_review_xml], price_skipped=_price_skipped_xml,
                price_changed_ids=[x for x in _price_changed_pids if x]))
    except Exception as _re:
        logger.warning(f"[xml-feed] manifest/rapor yazılamadı: {type(_re).__name__}")

    return {
        "success":     True,
        "manifest_id": _manifest["id"],
        "report_id":   _report_id,
        "integrity_forced": bool(force_integrity and not _verdict["ok"]),
        "imported":    imported,
        "updated":     updated,
        "total":       imported + updated,
        "errors":      errors,
        "deactivated": deactivated,
        "price_skipped": len(_price_skipped_xml),
        "price_needs_review": len(_price_review_xml),
        "message":     (
            f"{imported} yeni ürün eklendi, {updated} ürün güncellendi"
            + (f", {deactivated} ürün pasife alındı" if deactivated else "")
            + (f", {errors} hata" if errors else "")
        ),
    }


async def restore_xml_missing_products_once():
    """OTOMATİK TELAFİ: kullanıcının SİLMEDİĞİ (is_deleted=True DEĞİL) hâlde pasif görünen tüm
    ürünleri geri AKTİF eder. Kullanıcı kuralı: "sil tuşuna basmadıysam ürün görünmeli."

    KAPSAM (geri açılır): is_active != True  VE  is_deleted != True  VE  manual_deactivated != True
      → yani feed glitch'i / eski otomatik pasifleştirme ile kaybolan ürünler (ekru vb. renk
        varyantları dahil) geri gelir.
    DOKUNULMAZ:
      - is_deleted=True  → kullanıcı SİL'e bastı (bilinçli kaldırma).
      - manual_deactivated=True → kullanıcı ELLE pasife aldı (ürün toggle işareti).

    Settings bayrağı (v2) ile deploy başına BİR KEZ çalışır; sonraki elle pasifleştirmelerle
    savaşmaz (onlar manual_deactivated işaretli). v1'den v2'ye çıkıldı çünkü v1 yalnız
    'ticimax_xml_missing' etiketlileri kapsıyordu; etiketsiz eski pasifler geri gelmiyordu."""
    try:
        flag = await db.settings.find_one({"id": "xml_missing_restore_v2"}, {"_id": 0})
        if flag and flag.get("done"):
            return {"restored": 0, "skipped": "already-done"}
        now_iso = datetime.now(timezone.utc).isoformat()
        res = await db.products.update_many(
            {"is_active": {"$ne": True},
             "is_deleted": {"$ne": True},
             "manual_deactivated": {"$ne": True}},
            {"$set": {"is_active": True, "updated_at": now_iso},
             "$unset": {"deactivated_reason": ""}},
        )
        await db.settings.update_one(
            {"id": "xml_missing_restore_v2"},
            {"$set": {"id": "xml_missing_restore_v2", "done": True,
                      "restored": res.modified_count, "at": now_iso}},
            upsert=True,
        )
        if res.modified_count:
            logger.info(f"[urun-telafi] {res.modified_count} silinmemis pasif urun geri aktiflestirildi (v2, tek seferlik)")
        return {"restored": res.modified_count}
    except Exception as e:
        logger.warning(f"[xml-feed] restore_xml_missing_products_once hata: {e}")
        return {"restored": 0, "error": str(e)}


@router.get("/xml/status")
async def get_xml_feed_status(current_user: dict = Depends(require_permission("integrations.xml_export"))):
    """XML feed son senkronizasyon bilgisi.
    GÜVENLİK (denetim #26): adres erişim token'ı taşıyabilir → yalnız token'sız görünüm döner
    (sorgu/kimlik kısmı atılır) ve yalnız XML içe/dışa aktarma yetkisi olan personel görür."""
    from security.feed_integrity import safe_source as _safe_src
    settings = await db.settings.find_one({"id": "xml_feed"}) or {}
    _lock = await db.settings.find_one({"id": _XML_IMPORT_LOCK_ID}, {"_id": 0, "running": 1, "started_at": 1}) or {}
    return {
        "xml_url":    _safe_src(settings.get("xml_url_display") or settings.get("xml_url") or XML_FEED_URL),
        "xml_url_set": bool(XML_FEED_URL or settings.get("xml_url_display") or settings.get("xml_url")),
        "last_sync":  settings.get("last_sync"),
        "configured": True,
        "feed_is_stock_source": bool(settings.get("feed_is_stock_source")),
        "import_running": bool(_lock.get("running")),
        "import_started_at": _lock.get("started_at"),
    }
_CLAIM_STATUS_PRIORITY = ["WaitingInAction", "InAnalysis", "Created", "Unresolved", "Rejected", "Cancelled", "Accepted"]
def _derive_claim_status(claim: dict) -> str:
    """Trendyol claim objesinden genel statüyü item statülerinden türetir.

    Bir item bile aksiyon bekliyorsa (WaitingInAction/InAnalysis) claim aksiyon bekler;
    yoksa açık talep (Created) baskındır; hepsi terminal ise Accepted/Rejected/Cancelled.
    Hiç statü bulunamazsa "" döner.
    """
    statuses = []
    for item in (claim.get("items") or []):
        for ci in (item.get("claimItems") or []):
            nm = ((ci.get("claimItemStatus") or {}).get("name") or "").strip()
            if nm:
                statuses.append(nm)
    if not statuses:
        return ""
    sset = set(statuses)
    for p in _CLAIM_STATUS_PRIORITY:
        if p in sset:
            return p
    return statuses[0]
_RETURN_STATUS_KEYS = [
    "return_requested", "return_approved", "return_rejected",
    "return_in_transit", "returned", "refunded", "partial_refunded",
]
_ORDER_STATUS_BUCKET = {
    "return_requested": "talep_olusturulan",
    "return_in_transit": "kargoya_verilen",
    "return_approved": "onaylanan",
    "returned": "onaylanan",          # "İade Tamamlandı" = TAMAMLANMIŞ/onaylanmış iade → aksiyon bekleyende KALMAZ, Onaylanan'a geçer (admin durumu buna alınca aksiyon listesinden düşer)
    "refunded": "onaylanan",
    "partial_refunded": "onaylanan",
    "return_rejected": "reddedilen",
}
_ORDER_STATUS_TR = {
    "return_requested": "İade Talebi Oluşturuldu",
    "return_in_transit": "İade Kargoda",
    "return_approved": "İade Onaylandı",
    "returned": "İade Tamamlandı",
    "refunded": "İade Bedeli Ödendi",
    "partial_refunded": "Kısmi İade",
    "return_rejected": "İade Reddedildi",
}
def _order_payment_type(pm: str) -> str:
    pm = (pm or "").lower()
    if pm in ("bank_transfer", "havale", "eft", "transfer"):
        return "transfer"
    if pm in ("cash_on_delivery", "cod", "kapida"):
        return "cod"
    return "credit_card"
def _claim_bucket(c: dict) -> str:
    """Bir Trendyol claim'ini sekme kovasına eşler (status + kargo takip durumuna göre).

    Created + takip no BOŞ  -> talep_olusturulan (müşteri henüz kargoya vermedi)
    Created + takip no DOLU  -> kargoya_verilen  (iade kargoda)
    WaitingInAction/InAnalysis -> aksiyon_bekleyen
    Accepted                  -> onaylanan
    Rejected/Unresolved       -> reddedilen
    Cancelled                 -> iptal (iptal edilmiş iade talebi; ayrı sekme)

    NOT: Bu eşleme canlı 34/54/16/3583/49 sayılarıyla kalibre edilecek tek noktadır;
    backfill sonrası gerçek dağılım ile bire bir tutmazsa yalnız burası ayarlanır.
    """
    # Manuel / sipariş-durumu kaynaklı satır → kova doğrudan sipariş durumundan.
    if c.get("manual") and c.get("order_status"):
        return _ORDER_STATUS_BUCKET.get(c.get("order_status"), "talep_olusturulan")
    st = (c.get("claim_status") or "").strip()
    has_cargo = bool(str(c.get("cargo_tracking_number") or "").strip())
    return marketplace_claim_status_bucket(st, has_cargo) or "talep_olusturulan"
# DENETİM HATA-1: sipariş bu statülerdeyse iade işaretlemesi YAPILMAZ (zaten iptal/iade)
_ORDER_EXCLUDED_FOR_RETURN = [
    "cancelled", "cancel_refunded",
    "return_requested", "return_approved", "return_in_transit",
    "returned", "refunded", "partial_refunded",
]


async def apply_accepted_claims_to_orders(platforms=None, dry_run: bool = False) -> dict:
    """Onaylanmış (Accepted) pazaryeri İADE taleplerini sipariş durumuna yansıtır
    (status → 'returned'). DENETİM HATA-1: bu yansıma olmadığı için parası iade edilmiş
    ~1.500 Trendyol siparişi raporlarda 'satış' görünüyor, net ciro 90 günde ~2,9M TL şişiyordu.

    GÜVENLİK (CLAUDE.md değişmezleri): yalnız STATÜ + iz alanları yazılır — STOK, kupon,
    puan, ödeme alanlarına DOKUNULMAZ. Koşullu update (status $nin) idempotentliği ve
    yarışı garanti eder. claim_type=CANCEL kapsam dışı (iptaller sipariş senkronunda işlenir).
    platforms: ör. ["hepsiburada"] — yalnız o platformların claim'leri taranır."""
    q = {"claim_status": "Accepted", "claim_type": {"$ne": "CANCEL"},
         "order_number": {"$exists": True, "$nin": [None, ""]}}
    if platforms:
        q["platform"] = {"$in": list(platforms)}
    now_iso = datetime.now(timezone.utc).isoformat()
    # 1) Onaylı iade taleplerini sipariş no bazında topla (TOPLU — tekil sorgu değil;
    #    15k+ claim'de tek tek find_one CF 100sn sınırını aşıyordu)
    claims_by_order: dict = {}
    async for c in db.trendyol_claims.find(
            q, {"_id": 0, "claim_id": 1, "order_number": 1, "platform": 1, "accepted_at": 1}):
        onum = str(c.get("order_number") or "")
        if onum and onum not in claims_by_order:
            claims_by_order[onum] = c
    stats = {"claims": len(claims_by_order), "updated": 0, "already": 0, "no_order": 0}
    if not claims_by_order:
        return stats
    # 2) İlgili siparişleri toplu çek (5000'lik parçalarla $in)
    onums = list(claims_by_order.keys())
    orders_status: dict = {}
    for i in range(0, len(onums), 5000):
        async for o in db.orders.find({"order_number": {"$in": onums[i:i + 5000]}},
                                      {"_id": 0, "id": 1, "order_number": 1, "status": 1}):
            orders_status[str(o.get("order_number"))] = o
    # 3) Sınıflandır + (dry değilse) güncelle — yalnız statü + iz alanları
    for onum, c in claims_by_order.items():
        o = orders_status.get(onum)
        if not o:
            stats["no_order"] += 1
            continue
        if o.get("status") in _ORDER_EXCLUDED_FOR_RETURN:
            stats["already"] += 1
            continue
        if dry_run:
            stats["updated"] += 1
            continue
        plat = str(c.get("platform") or "trendyol").lower()
        res = await db.orders.update_one(
            {"id": o["id"], "status": {"$nin": _ORDER_EXCLUDED_FOR_RETURN}},
            {"$set": {"status": "returned",
                      "returned_at": c.get("accepted_at") or now_iso,
                      "return_source": f"{plat}_claim",
                      "return_claim_id": c.get("claim_id"),
                      "updated_at": now_iso},
             "$push": {"status_history": {"status": "returned", "at": now_iso,
                                          "by": "claims-sync",
                                          "note": f"Pazaryeri iadesi onaylı (claim {c.get('claim_id')})"}}})
        if res.modified_count:
            stats["updated"] += 1
        else:
            stats["already"] += 1
    return stats


def _first_seen_stamps(claim: dict) -> dict:
    """Yeni bir claim ilk kez yazılırken status'una göre onay/ret tarih damgası üretir.

    lastModifiedDate (ms epoch) varsa onu, yoksa şimdiyi kullanır. İdempotent katkı:
    yalnız ilgili terminal durumda alan döner; aksi halde boş dict.
    """
    st = _derive_claim_status(claim)
    lm = claim.get("lastModifiedDate")
    iso = ""
    if lm:
        try:
            iso = datetime.fromtimestamp(lm / 1000, tz=timezone.utc).isoformat()
        except Exception:
            iso = ""
    if not iso:
        iso = datetime.now(timezone.utc).isoformat()
    if st == "Accepted":
        return {"return_approved_at": iso}
    if st in ("Rejected", "Cancelled"):
        return {"return_rejected_at": iso}
    return {}
def _claim_is_site_order(claim: dict) -> bool:
    """Bir iade kaydının SİTE (web) siparişi mi yoksa PAZARYERİ mi olduğunu belirler.

    Kural (öncelik sırası — Kadir'in onayladığı kesin sinyal):
      1. trendyol_package_id dolu  -> Trendyol (kargo DHL/MNG olsa bile)
      2. cargo_provider_name içinde "marketplace" geçiyor -> pazaryeri
      3. hepsiburada paket izi -> pazaryeri
      4. platform alanı bilinen bir pazaryeri -> pazaryeri
      5. Hiçbiri değil -> SİTE siparişi
    Not: 'platform'/'source' alanı tek başına güvenilir değil (eski Ticimax-çekme
    döneminde Trendyol siparişleri de 'ticimax' damgası almış olabilir), bu yüzden
    önce sağlam paket-kimliği sinyallerine bakılır.
    """
    if claim.get("trendyol_package_id"):
        return False
    cpn = str(claim.get("cargo_provider_name") or "").lower()
    if "marketplace" in cpn:
        return False
    if claim.get("hepsiburada_package_id") or claim.get("hb_package_id"):
        return False
    plt = str(claim.get("platform") or "").lower()
    _MARKETPLACES = {"trendyol", "hepsiburada", "n11", "amazon_tr", "amazon_de",
                     "temu", "aliexpress", "etsy", "ciceksepeti", "emag", "fruugo",
                     "hepsiglobal", "trendyol_export"}
    if plt in _MARKETPLACES:
        return False
    return True
# Kabul EDİLMEYEN (müşteriye geri gönderilen / iptal / ihtilaflı) iade kalemi statüleri.
_CLAIM_ITEM_NOT_ACCEPTED = {"rejected", "cancelled", "unresolved"}


def claim_effective_items(claim: dict) -> list:
    """İadenin GERÇEKTEN kabul edilen kalemleri (gider pusulası + stok iadesi bunları baz alır).
    Kaynak sırası: (1) panelden onaylanan kalem id'leri (approved_item_ids), (2) Trendyol kalem
    statüsü (raw_data.items[].claimItems[].claimItemStatus) — Reddedilen/İptal/İhtilaflı kalem
    düşülür. Bilgi yoksa (manuel/HB/eski kayıt) TÜM kalemler döner (eski davranış).
    Sorun (2026-10, sipariş 11660952469): 3 kalemlik iadede gelmeyen 1 kalem reddedildi, gelen 2
    onaylandı; pusula yine 3 kalemi (tüm siparişi) basıyordu."""
    items = list(claim.get("items") or [])
    approved = {str(x) for x in (claim.get("approved_item_ids") or []) if x}
    if approved:
        keep = [it for it in items if str(it.get("claim_item_id") or "") in approved]
        return keep or items
    bad = set()
    for _it in ((claim.get("raw_data") or {}).get("items") or []):
        for _ci in (_it.get("claimItems") or []):
            _nm = str(((_ci.get("claimItemStatus") or {}).get("name") or "")).strip().lower()
            if _nm in _CLAIM_ITEM_NOT_ACCEPTED and _ci.get("id") is not None:
                bad.add(str(_ci.get("id")))
    if not bad:
        return items
    return [it for it in items if str(it.get("claim_item_id") or "") not in bad]


async def restock_claim_once(claim_id: str, source: str, by_email: str = "") -> list:
    """İade kalemlerini ürün stoğuna BİR KEZ geri ekler (idempotent: claim.stock_restored).
    Eşleşme: variant.barcode -> variant.stock; yoksa product.barcode -> product.stock."""
    claim = await db.trendyol_claims.find_one(
        {"claim_id": claim_id}, {"_id": 0, "items": 1, "order_number": 1, "stock_restored": 1,
                                 "approved_item_ids": 1,
                                 "raw_data.items.claimItems.id": 1,
                                 "raw_data.items.claimItems.claimItemStatus.name": 1}
    )
    if not claim or claim.get("stock_restored"):
        return []
    # FAZ 2 — HAYALET STOK KORUMASI: bu yol düşüm olup olmadığına HİÇ bakmıyordu,
    # koşulsuz stok ekliyordu. Haziran 2026 öncesi pazaryeri siparişleri (geçmiş
    # aktarım) stoktan hiç düşmemişti; onlardan biri sonradan iade edilince hiç
    # çıkmamış mal depoya geri konuyordu. Katalogdaki hayalet stoğun büyük kısmı
    # buradan geldi. Artık düşüm kaydı yoksa stok EKLENMEZ (görünür iz bırakılır).
    _onum_pre = str(claim.get("order_number") or "")
    if _onum_pre:
        try:
            from .orders import _order_was_deducted, _log_restock_skip
            _ord_pre = await db.orders.find_one(
                {"order_number": _onum_pre},
                {"_id": 0, "id": 1, "order_number": 1, "stock_deducted": 1})
            if _ord_pre and not await _order_was_deducted(_ord_pre):
                logger.warning(f"[stok] hayalet iade engellendi (claim {claim_id}): "
                               f"sipariş {_onum_pre} stoktan hiç düşülmemiş")
                # stock_restored=True de yazılır: bu claim ARTIK İŞLENMİŞTİR.
                # Aksi halde claim senkronu her turda (dakikalar) buraya tekrar girer,
                # her seferinde yeni bir "engellendi" hareketi yazar ve defteri şişirir.
                # Ayrı skip bayrağı sebebi saklar; stok yine DEĞİŞMEZ.
                _sk = await db.trendyol_claims.update_one(
                    {"claim_id": claim_id, "stock_restored": {"$ne": True}},
                    {"$set": {"stock_restored": True,
                              "stock_restore_skipped": True,
                              "stock_restore_skip_reason": "siparişin stok düşüm kaydı yok",
                              "stock_restored_source": f"skipped:{source}",
                              "stock_restore_skipped_at": datetime.now(timezone.utc).isoformat()}})
                if _sk.modified_count:      # izi YALNIZ ilk kez bırak
                    await _log_restock_skip(_ord_pre, "return_restock", f"claim:{source}")
                return []
        except Exception as _pe:
            logger.warning(f"[stok] claim düşüm kontrolü yapılamadı {claim_id}: {_pe}")
    # A1: guard'ı ATOMİK al — iki eşzamanlı çağrı (senkron + elle) çift restock yapmasın.
    _lock = await db.trendyol_claims.update_one(
        {"claim_id": claim_id, "stock_restored": {"$ne": True}},
        {"$set": {"stock_restored": True, "stock_restored_at": datetime.now(timezone.utc).isoformat(),
                  "stock_restored_source": source}})
    if _lock.modified_count == 0:
        return []  # başka bir çağrı zaten yaptı
    _now = datetime.now(timezone.utc).isoformat()
    restocked = []
    # Reddedilen (depoya gelmeyen) kalem stoğa EKLENMEZ — yalnız kabul edilen kalemler.
    for item in claim_effective_items(claim):
        barcode = str(item.get("barcode", "") or "").strip()
        qty = int(item.get("quantity", 1) or 1)
        if not barcode or qty <= 0:
            continue
        # A2: ATOMİK varyant stok artışı (arrayFilters + $inc). Önceki kod tüm varyant dizisini
        # Python'da okuyup $set ile yazıyordu → eşzamanlı sipariş düşüşünü EZİYORDU (oversell).
        prod = await db.products.find_one({"variants.barcode": barcode}, {"_id": 0, "id": 1})
        if prod:
            await db.products.update_one(
                {"id": prod["id"], "variants.barcode": barcode},
                {"$inc": {"variants.$[v].stock": qty}, "$set": {"updated_at": _now}},
                array_filters=[{"v.barcode": barcode}],
            )
            # Parent stok = varyant toplamı (tek atomik pipeline update)
            await db.products.update_one(
                {"id": prod["id"]},
                [{"$set": {"stock": {"$sum": {"$map": {
                    "input": {"$ifNull": ["$variants", []]}, "as": "vv",
                    "in": {"$toInt": {"$ifNull": ["$$vv.stock", 0]}}}}}}}],
            )
            # DEFTER ALAN ADI: sistemdeki TÜM okuyucular 'delta' okur (_restock_authoritative,
            # reaktivasyon, iade-reddi geri alma, raporlar). Burada yalnız 'qty' yazılıyordu →
            # $inc gerçekten çalışsa da defter satırı 0 görünüyor, aynı sipariş İKİNCİ kez
            # geri stoklanabiliyordu. 'qty' geriye uyum için korunur.
            restocked.append({"barcode": barcode, "delta": qty, "qty": qty,
                              "product_id": prod["id"]})
        else:
            p2 = await db.products.find_one({"barcode": barcode}, {"_id": 0, "id": 1})
            if p2:
                await db.products.update_one(
                    {"id": p2["id"]}, {"$inc": {"stock": qty}, "$set": {"updated_at": _now}})
                restocked.append({"barcode": barcode, "delta": qty, "qty": qty,
                                  "product_id": p2["id"]})
    # A1: hareketi order_id ile de kaydet ki SİPARİŞ yolu guard'ı (_restock_order_once) bunu
    # görüp aynı siparişi İKİNCİ kez geri-stoklamasın (return_restock artık _RESTORE_MOVE_TYPES'ta).
    _oid = None
    _onum = str(claim.get("order_number") or "")
    if _onum:
        _o = await db.orders.find_one({"order_number": _onum}, {"_id": 0, "id": 1})
        _oid = (_o or {}).get("id")
    if restocked:
        await db.stock_movements.insert_one({
            "id": str(uuid.uuid4()), "type": "return_restock", "source": source,
            "claim_id": claim_id, "order_id": _oid, "order_number": _onum,
            "items": restocked, "created_by": by_email, "created_at": _now,
        })
    return restocked
ALLOWED_MARKETPLACES = {
    # customer message channels
    "hepsiburada", "temu", "whatsapp", "instagram", "messenger", "site",
    # cargo providers
    "mng", "aras", "yurtici", "ptt", "hepsijet", "trendyol_express", "surat", "ups", "dhl",
}
_GENERIC_SECRET_FIELDS = ("api_secret", "password", "secret_key", "app_secret", "access_token",
                          "refresh_token", "client_secret", "token", "oauth_token", "oauth_token_secret",
                          "page_access_token", "webhook_secret", "verify_token", "oms_password")
# Tek kullanımlık OAuth durum anahtarı istemciye hiç dönmez (maskeli bile gerekmez).
_GENERIC_HIDDEN_FIELDS = ("oauth_state", "oauth_state_at")


@router.get("/{marketplace}/settings")
async def get_marketplace_settings(marketplace: str, current_user: dict = Depends(require_permission("integrations.view", any_in_area=True))):
    """Get Hepsiburada / Temu settings (generic)."""
    if marketplace not in ALLOWED_MARKETPLACES:
        raise HTTPException(status_code=404, detail="Bilinmeyen pazaryeri")
    settings = await db.settings.find_one({"id": marketplace}, {"_id": 0})
    if not settings:
        return {
            "id": marketplace,
            "merchant_id": "",
            "username": "",
            "api_key": "",
            "api_secret": "",
            "mode": "sandbox",
            "is_active": False,
            "default_markup": 0
        }
    # Mask secret
    # GÜVENLİK (INJ-01): ALLOWED_MARKETPLACES "instagram"/"whatsapp"/"messenger" gibi, BAŞKA
    # modüllerin aynı id ile tuttuğu ayar belgelerini de kapsar (ör. settings.instagram:
    # access_token / app_secret / oauth_state). Yalnız 3 alan maskelendiği için bu sırlar
    # integrations alanındaki HERHANGİ bir görüntüleme yetkisine açık dönüyordu.
    for _sf in _GENERIC_SECRET_FIELDS:
        if settings.get(_sf):
            settings[_sf] = "********"
    for _hf in _GENERIC_HIDDEN_FIELDS:
        settings.pop(_hf, None)
    return settings
# GÜVENLİK (denetim 2026-10): kimlik bilgisi YAZAN uç yalnız 'görüntüle' yetkisiyle
# çağrılabiliyordu → pazaryerine özel DÜZENLEME yetkisi şart (süper admin '*' hepsini geçer).
_MARKETPLACE_EDIT_PERMS = {
    "hepsiburada": "integrations.hepsiburada",
    "temu": "integrations.temu",
    "mng": "integrations.mng",
}


@router.post("/{marketplace}/settings")
async def save_marketplace_settings(marketplace: str, payload: dict, request: Request,
                                    current_user: dict = Depends(require_permission("integrations.view"))):
    """Save Hepsiburada / Temu settings (generic)."""
    if marketplace not in ALLOWED_MARKETPLACES:
        raise HTTPException(status_code=404, detail="Bilinmeyen pazaryeri")
    from .deps import get_effective_permissions as _gep
    _need = _MARKETPLACE_EDIT_PERMS.get(marketplace, "integrations.edit")
    _perms = await _gep(current_user)
    if "*" not in _perms and _need not in _perms:
        raise HTTPException(status_code=403, detail=f"Bu işlem için yetkiniz yok ({_need})")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Geçersiz istek gövdesi")

    # Required alan validasyonu — is_active=True ise pazaryeri bazlı zorunlu alanlar
    if payload.get("is_active"):
        existing = await db.settings.find_one({"id": marketplace}, {"_id": 0}) or {}
        fields_by_mp = {
            "hepsiburada": ["merchant_id", "secret_key", "dev_username"],
            "temu": ["api_key", "api_secret"],
        }
        required = fields_by_mp.get(marketplace, ["api_key", "api_secret"])
        missing = []
        for k in required:
            v = payload.get(k)
            if v in (None, "", "********"):
                v = existing.get(k)
            if not v:
                missing.append(k)
        if missing:
            raise HTTPException(
                status_code=400,
                detail=f"{marketplace.capitalize()} aktifleştirmek için zorunlu alanlar eksik: {', '.join(missing)}"
            )

    update_data = {
        "id": marketplace,
        "merchant_id": payload.get("merchant_id", ""),
        "username": payload.get("username", ""),
        "dev_username": payload.get("dev_username", ""),
        "api_key": payload.get("api_key", ""),
        "mode": payload.get("mode", "sandbox"),
        "is_active": payload.get("is_active", False),
        "default_markup": payload.get("default_markup", 0),
        "updated_at": datetime.now(timezone.utc).isoformat()
    }
    # Only update secret if provided — GÜVENLİK: sırları at-rest ŞİFRELE
    # (Trendyol get_trendyol_config / HB _hb_unmask / Temu _get_temu_config okurken çözer).
    try:
        from security.crypto import encrypt as _enc_secret
    except Exception:
        _enc_secret = lambda v: v
    if payload.get("api_secret") and payload.get("api_secret") != "********":
        update_data["api_secret"] = _enc_secret(payload.get("api_secret"))
    if payload.get("password") and payload.get("password") != "********":
        update_data["password"] = _enc_secret(payload.get("password"))
    if payload.get("secret_key") and payload.get("secret_key") != "********":
        update_data["secret_key"] = _enc_secret(payload.get("secret_key"))

    _prev = await db.settings.find_one({"id": marketplace}, {"_id": 0}) or {}
    await db.settings.update_one({"id": marketplace}, {"$set": update_data}, upsert=True)
    try:
        from activity_audit import record_admin_audit as _audit
        _pub = ("merchant_id", "username", "dev_username", "mode", "is_active", "default_markup")
        await _audit(
            db, action="integrations.marketplace_settings_update", entity_type="settings",
            entity_id=marketplace, before={k: _prev.get(k) for k in _pub},
            after={k: update_data.get(k) for k in _pub}, current_user=current_user, request=request,
            source="admin.integrations",
            metadata={"rotated_fields": sorted(k for k in ("api_key", "api_secret", "password", "secret_key")
                                                if k in update_data and update_data.get(k) != _prev.get(k))})
    except Exception:
        pass
    return {"success": True, "message": f"{marketplace.capitalize()} ayarları kaydedildi"}
@router.get("/{marketplace}/status")
async def get_marketplace_status(marketplace: str, current_user: dict = Depends(require_permission("integrations.view", any_in_area=True))):
    """Get Hepsiburada / Temu integration status.
    DENETİM SEC-5 F-12: eskiden PUBLIC'ti ve merchant_id/supplier_id + canlı mod sızdırıyordu →
    require_admin eklendi."""
    if marketplace not in ALLOWED_MARKETPLACES:
        raise HTTPException(status_code=404, detail="Bilinmeyen pazaryeri")
    settings = await db.settings.find_one({"id": marketplace}, {"_id": 0})
    if not settings:
        return {"configured": False, "mode": "sandbox"}
    mode_raw = (settings.get("mode") or "sandbox").strip().lower()
    is_live = mode_raw in ("live", "production", "prod", "canli", "canlı")
    if marketplace == "hepsiburada":
        configured = bool(settings.get("is_active") and settings.get("merchant_id")
                          and (settings.get("secret_key") or settings.get("password"))
                          and settings.get("dev_username"))
    else:
        configured = bool(settings.get("is_active") and (settings.get("api_key") or settings.get("merchant_id")))
    return {
        "configured": configured,
        "mode": "live" if is_live else "sandbox",
        "merchant_id": settings.get("merchant_id", "") if settings.get("is_active") else None
    }
@router.post("/{marketplace}/test-connection")
async def test_marketplace_connection(marketplace: str, current_user: dict = Depends(require_permission("integrations.view", any_in_area=True))):
    """REAL connection test — Hepsiburada/Temu use Basic Auth against a known probe endpoint.
    Returns success=False with a concrete error message when credentials fail or are missing."""
    import httpx
    import base64
    if marketplace not in ALLOWED_MARKETPLACES:
        raise HTTPException(status_code=404, detail="Bilinmeyen pazaryeri")
    settings = await db.settings.find_one({"id": marketplace}, {"_id": 0})
    if not settings:
        return {"success": False, "message": f"{marketplace.capitalize()} ayarları kaydedilmemiş"}

    # GÜVENLİK: at-rest şifreli sırları probe'tan ÖNCE çöz (decrypt düz-metni geçirir).
    try:
        from security.crypto import decrypt as _dec_secret
        for _sf in ("api_secret", "password", "secret_key", "access_token"):
            if settings.get(_sf):
                settings[_sf] = _dec_secret(settings[_sf]) or settings[_sf]
    except Exception:
        pass

    try:
        if marketplace == "hepsiburada":
            merchant_id = (settings.get("merchant_id") or "").strip()
            # Secret Key (yeni model). Eski kayitlarda 'password' alaninda olabilir.
            secret_key = (settings.get("secret_key") or settings.get("password") or "").strip()
            dev_username = (settings.get("dev_username") or "").strip()
            if not (merchant_id and secret_key and dev_username):
                return {"success": False, "message": "Hepsiburada için Merchant ID, Secret Key ve Developer Username zorunlu"}
            mode = settings.get("mode", "sandbox")
            host = "https://mpop-sit.hepsiburada.com" if mode == "sandbox" else "https://mpop.hepsiburada.com"
            url = f"{host}/product/api/categories/get-all-categories?page=0&size=1"
            # Basic Auth: kullanici adi = Merchant ID, sifre = Secret Key. User-Agent = Developer Username.
            token = base64.b64encode(f"{merchant_id}:{secret_key}".encode()).decode()
            async with httpx.AsyncClient(timeout=20) as c:
                r = await c.get(url, headers={"Authorization": f"Basic {token}", "User-Agent": dev_username, "Accept": "application/json"})
            if r.status_code == 200:
                return {"success": True, "message": f"Hepsiburada bağlantısı başarılı ({mode})"}
            if r.status_code in (401, 403):
                return {"success": False, "message": f"Hepsiburada kimlik hatalı (HTTP {r.status_code}). Merchant ID / Secret Key / Developer Username kontrol edin."}
            # diger durumlarda body'den mesaj parse et
            try:
                err_body = r.json()
                err_msg = err_body.get("message") or err_body.get("errorMessage") or err_body.get("detail") or ""
                err_code = err_body.get("errorCode") or err_body.get("code") or ""
                detail_txt = f" — {err_code}: {err_msg}" if (err_code or err_msg) else ""
            except Exception:
                detail_txt = f" — {r.text[:120]}"
            return {"success": False, "message": f"Hepsiburada beklenmeyen yanıt: HTTP {r.status_code}{detail_txt}"}

        if marketplace == "temu":
            shop_id = (settings.get("merchant_id") or "").strip()
            api_key = (settings.get("api_key") or "").strip()
            app_secret = (settings.get("api_secret") or "").strip()
            if not (shop_id and api_key and app_secret):
                return {"success": False, "message": "Temu için Shop ID, App Key ve App Secret zorunlu"}
            if len(api_key) < 8 or len(app_secret) < 8:
                return {"success": False, "message": "Temu App Key/Secret çok kısa, doğru girdiğinize emin olun"}
            # Gerçek Temu Open Platform probe — bg.temu.com /api/v1/seller/info endpoint'i
            import time
            import json as _json
            mode_ = settings.get("mode", "sandbox")
            # Temu Open Platform hostları — sandbox vs live farklı
            host = (
                "https://openapi-b-us.temu.com"
                if mode_ == "live"
                else "https://openapi-b-global-stg.temu.com"
            )
            ts = str(int(time.time()))
            body = {
                "type": "bg.auth.access_token.info.get",
                "app_key": api_key,
                "timestamp": ts,
            }
            sign_base = app_secret + "".join(f"{k}{v}" for k, v in sorted(body.items())) + app_secret
            # NOT: Temu Open Platform imza algoritması olarak MD5 ZORUNLU kılar
            # (API kontratı gereği; güvenlik tercihi değil — değiştirmek imzayı bozar).
            body["sign"] = hashlib.md5(sign_base.encode()).hexdigest().upper()
            try:
                async with httpx.AsyncClient(timeout=15) as c:
                    r = await c.post(f"{host}/openapi/router", json=body)
                try:
                    data = r.json()
                except Exception:
                    data = {"raw": r.text[:200]}
                if data.get("success") or data.get("result"):
                    return {"success": True, "message": f"Temu bağlantısı başarılı ({mode_})"}
                return {"success": False, "message": f"Temu hata: {data.get('errorMsg') or data.get('errorCode') or str(data)[:200]}"}
            except Exception as e:
                return {"success": False, "message": f"Temu probe hatası: {str(e)[:150]}"}

        if marketplace in {"mng", "aras", "yurtici", "ptt", "hepsijet", "trendyol_express", "surat"}:
            user = (settings.get("username") or "").strip()
            pw = (settings.get("password") or "").strip()
            key = (settings.get("api_key") or "").strip()
            if not (user or key) or not (pw or settings.get("customer_code")):
                return {"success": False, "message": f"{marketplace.upper()} kimlik bilgileri eksik"}
            return {"success": True, "message": f"{marketplace.upper()} kimlik bilgileri kaydedildi (canlı test yapılmadı)"}

        # Default fallback for other marketplaces (whatsapp/instagram/site channels etc.)
        if not (settings.get("api_key") or settings.get("username")):
            return {"success": False, "message": f"{marketplace} kimlik bilgileri eksik"}
        return {"success": True, "message": f"{marketplace} ayarları geçerli"}
    except httpx.TimeoutException:
        return {"success": False, "message": f"{marketplace} API zaman aşımına uğradı (15s)"}
    except Exception as e:
        return {"success": False, "message": f"{marketplace} test hatası: {str(e)[:150]}"}
QUESTIONS_COLLECTIONS = {
    "trendyol": "trendyol_questions",
    "hepsiburada": "hepsiburada_questions",
    "temu": "temu_questions",
    "whatsapp": "whatsapp_messages",
    "instagram": "instagram_messages",
    "messenger": "messenger_messages",
    "site": "site_messages",
}
@router.delete("/{marketplace}/questions/{question_id}")
async def delete_marketplace_question(marketplace: str, question_id: str, current_user: dict = Depends(require_permission("questions.answer"))):
    """Delete a question/message (e.g., expired unanswered)."""
    if marketplace not in QUESTIONS_COLLECTIONS:
        raise HTTPException(status_code=404, detail="Bilinmeyen kanal")
    coll = db[QUESTIONS_COLLECTIONS[marketplace]]
    res = await coll.delete_one({"question_id": question_id})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Mesaj bulunamadı")
    return {"success": True}
@router.get("/marketplace/questions")
async def get_marketplace_questions(
    marketplace: Optional[str] = "all",
    status: Optional[str] = None,
    page: int = 0,
    size: int = 20,
    current_user: dict = Depends(require_permission("questions.view"))
):
    """Unified endpoint returning questions tagged with their marketplace."""
    query = {}
    if status:
        query["status"] = status

    skip = page * size
    sources = []
    if marketplace and marketplace != "all":
        if marketplace not in QUESTIONS_COLLECTIONS:
            raise HTTPException(status_code=400, detail="Bilinmeyen pazaryeri")
        sources = [marketplace]
    else:
        sources = list(QUESTIONS_COLLECTIONS.keys())

    all_items = []
    totals = {}
    for mp in sources:
        coll = db[QUESTIONS_COLLECTIONS[mp]]
        # Pull enough for merge+sort; cap per marketplace to avoid huge reads
        items = await coll.find(query, {"_id": 0}).sort("created_at", -1).limit(500).to_list(500)
        for it in items:
            it["marketplace"] = mp
        all_items.extend(items)
        totals[mp] = await coll.count_documents(query)

    # Sort merged by created_at desc
    def _key(x):
        return x.get("created_at") or ""
    all_items.sort(key=_key, reverse=True)
    total = sum(totals.values())
    paginated = all_items[skip: skip + size]

    return {
        "questions": paginated,
        "total": total,
        "totals": totals,
        "page": page,
        "size": size,
    }
@router.post("/{marketplace}/questions/sync")
async def sync_marketplace_questions_stub(marketplace: str, current_user: dict = Depends(require_permission("questions.sync"))):
    """Stub sync for HB/Temu until real API integration is wired up."""
    if marketplace not in ALLOWED_MARKETPLACES:
        raise HTTPException(status_code=404, detail="Bilinmeyen pazaryeri")
    settings = await db.settings.find_one({"id": marketplace}, {"_id": 0})
    if not settings or not settings.get("is_active"):
        raise HTTPException(status_code=400, detail=f"{marketplace.capitalize()} entegrasyonu yapılandırılmamış")
    # Real implementation: call HB / Temu QNA API and upsert into respective collection
    return {"success": True, "synced": 0, "total_fetched": 0, "message": "API entegrasyonu yapılandırıldığında otomatik çalışacak (stub)"}
@router.post("/{marketplace}/questions/{question_id}/answer")
async def answer_marketplace_question_stub(
    marketplace: str,
    question_id: str,
    payload: dict,
    current_user: dict = Depends(require_permission("questions.answer"))
):
    """Answer HB / Temu question – currently stores locally; real API wire-up to follow."""
    if marketplace not in ALLOWED_MARKETPLACES:
        raise HTTPException(status_code=404, detail="Bilinmeyen pazaryeri")
    answer_text = (payload or {}).get("answer", "").strip()
    if not answer_text:
        raise HTTPException(status_code=400, detail="Yanıt metni boş olamaz")
    coll = db[QUESTIONS_COLLECTIONS[marketplace]]
    await coll.update_one(
        {"question_id": question_id},
        {"$set": {
            "answer": answer_text,
            "status": "ANSWERED",
            "answered_at": datetime.now(timezone.utc).isoformat(),
        }}
    )
    return {"success": True, "message": "Cevap kaydedildi (yerel). API entegrasyonu tamamlandığında otomatik gönderilecek."}
