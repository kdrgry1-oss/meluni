"""xml_akis_teshis.py — "XML'den yeni ürünler neden akmıyor?" (SALT OKUMA).

Yeni ürün aktarımının takılabileceği YERLER (hepsi sessiz):
  1. Zamanlayıcı ölü  → günlük 04:30 UTC aktarım hiç koşmaz.
  2. Besleme kapalı   → `supplier_xml.enabled` / `url_enc` yoksa cron baştan döner
     (_supplier_xml_enabled()).
  3. Kara liste       → panelden silinen/sistem tarafından kapatılan anahtarlar bir
     daha ASLA aktarılmaz (supplier_blocklist).
  4. Stok eşiği       → tüm bedenleri `min_stock` altındaki ürün hiç açılmaz
     (_SkipProduct), tek bedene düşüp eşiğin altındaysa kalıcı kapatılır.
  5. Zaten var        → only_new=True turunda mevcut ürün atlanır (normal).

Bu betik beşini ayırt eder: beslemeyi indirir, anahtarları bizdekilerle ve kara
listeyle karşılaştırır, GERÇEKTEN yeni olanları sayar ve stok eşiğine göre
kaçının açılacağını/atlanacağını tahmin eder. HİÇBİR ŞEY YAZMAZ — kategori de
oluşturmaz (bu yüzden _build_product_doc çağrılmaz, eşik kuralı burada
yeniden hesaplanır).

Kullanım (sunucuda):
    cd <DEPLOY_PATH>/current/backend
    <venv>/bin/python ../scripts/xml_akis_teshis.py
"""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

try:
    _HERE = os.path.dirname(os.path.abspath(__file__))
except NameError:
    _HERE = os.getcwd()
for _yol in (os.path.join(_HERE, "..", "backend"), os.getcwd()):
    if os.path.isdir(_yol):
        sys.path.insert(0, _yol)


def _env_yukle() -> str:
    try:
        from dotenv import load_dotenv
    except Exception:
        return "(python-dotenv yok)"
    for a in (os.path.join(os.getcwd(), ".env"),
              os.path.join(os.getcwd(), "..", ".env"),
              os.path.join(os.getcwd(), "..", "..", "shared", ".env")):
        if os.path.isfile(a):
            load_dotenv(a)
            return os.path.abspath(a)
    return "(bulunamadı)"


def _kisa(v, n=19):
    return ("" if v is None else str(v))[:n]


async def main() -> int:
    print(f"# .env      : {_env_yukle()}")
    print(f"# MONGO_URL : {'TANIMLI' if os.environ.get('MONGO_URL') else 'YOK'}")
    print()

    from routes.deps import db                                   # noqa: E402
    from routes import supplier_xml as sx                        # noqa: E402
    import supplier_codes                                        # noqa: E402

    simdi = datetime.now(timezone.utc)

    # ── 1. Besleme açık mı? ───────────────────────────────────────────────
    print("=" * 72)
    print("1) Besleme ayarı (kapalıysa cron baştan döner)")
    print("=" * 72)
    ham = await db.settings.find_one({"id": "supplier_xml"}, {"_id": 0}) or {}
    print(f"  enabled                : {bool(ham.get('enabled'))}"
          f"{'   <<< KAPALI → yeni ürün AKMAZ' if not ham.get('enabled') else ''}")
    print(f"  url_enc                : {'TANIMLI' if ham.get('url_enc') else 'YOK'}"
          f"{'   <<< YOK → yeni ürün AKMAZ' if not ham.get('url_enc') else ''}")
    try:
        cfg = await sx.get_config()
        print(f"  supplier_name          : {cfg.get('supplier_name')}")
        print(f"  price_markup           : {cfg.get('price_markup')}")
        print(f"  min_stock              : {cfg.get('min_stock')}   "
              f"(tüm bedenleri bunun ALTINDA olan ürün HİÇ açılmaz)")
        print(f"  single_size_max_stock  : {cfg.get('single_size_max_stock')}")
        print(f"  supplier_vat_included  : {cfg.get('supplier_vat_included')}")
    except Exception as e:
        print(f"  config okunamadı: {e}")
    print()

    # ── 2. Son aktarım / son stok senkronu ────────────────────────────────
    print("=" * 72)
    print("2) Son aktarım ve son stok senkronu")
    print("=" * 72)
    # HANGİ ALAN NEYİ GÖSTERİR — karıştırmak yanlış teşhise yol açıyor:
    #   last_import / last_stock_sync : cron VE betik turları buraya yazar →
    #       işin gerçekten koşup koşmadığının ÖLÇÜTÜ bunlar.
    #   import_status / stock_status  : YALNIZ panelden (HTTP ucundan)
    #       başlatılan iş buraya yazar. Panelden hiç başlatılmadıysa aylarca
    #       eski kalır ve bu bir ARIZA DEĞİLDİR. "İş koşmuyor" uyarısı bu iki
    #       alan için basılmaz.
    _CRON_ALANLARI = ("last_import", "last_stock_sync")
    for alan in _CRON_ALANLARI + ("import_status", "stock_status"):
        v = ham.get(alan)
        if not v:
            print(f"  {alan:<16}: (kayıt yok)")
            continue
        if isinstance(v, dict):
            _at = v.get("at") or v.get("finished_at") or v.get("started_at")
            _ozet = {k: v[k] for k in ("created", "updated", "skipped", "failed",
                                       "blocked", "low_stock_skipped", "deleted",
                                       "deactivated", "total", "phase", "running",
                                       "absent_products_zeroed", "not_in_catalog")
                     if k in v}
            _etiket = "" if alan in _CRON_ALANLARI else "  (yalnız panelden başlatılan iş)"
            print(f"  {alan:<16}: {_kisa(_at)}  {_ozet}{_etiket}")
            if _at and alan in _CRON_ALANLARI:
                try:
                    _d = datetime.fromisoformat(str(_at))
                    if _d.tzinfo is None:
                        _d = _d.replace(tzinfo=timezone.utc)
                    _gun = (simdi - _d).total_seconds() / 86400.0
                    if _gun > 1.5:
                        print(f"  {'':<16}  ^^^ {_gun:.1f} GÜN önce — iş koşmuyor")
                except Exception:
                    pass
        else:
            print(f"  {alan:<16}: {_kisa(v, 60)}")
    print()

    # ── 3. Kara liste ─────────────────────────────────────────────────────
    print("=" * 72)
    print("3) Kara liste (bu anahtarlar bir daha ASLA aktarılmaz)")
    print("=" * 72)
    kara = set()
    sebepler = {}
    async for b in db.supplier_blocklist.find({}, {"_id": 0, "supplier_key": 1,
                                                   "reason": 1, "blocked_by": 1}):
        if b.get("supplier_key"):
            kara.add(b["supplier_key"])
        _s = str(b.get("reason") or b.get("blocked_by") or "?")
        sebepler[_s] = sebepler.get(_s, 0) + 1
    print(f"  kara listede: {len(kara)} anahtar")
    for s, n in sorted(sebepler.items(), key=lambda x: -x[1])[:10]:
        print(f"    {n:>6}  {s[:60]}")
    print()

    # ── 4. Beslemeyi indir, bizdekiyle karşılaştır ────────────────────────
    print("=" * 72)
    print("4) Besleme ↔ katalog karşılaştırması")
    print("=" * 72)
    try:
        kayitlar, _ = await sx.load_items()
    except Exception as e:
        print(f"  BESLEME İNDİRİLEMEDİ: {type(e).__name__}: {str(e)[:200]}")
        print("  (yeni ürün akmamasının sebebi bu olabilir)")
        return 1
    tedarikci = (await sx.get_config()).get("supplier_name") or "modayakamoz"
    print(f"  beslemedeki ürün kaydı : {len(kayitlar)}")

    bizdeki = set()
    async for p in db.products.find({"supplier_key": {"$exists": True, "$ne": ""}},
                                    {"_id": 0, "supplier_key": 1}):
        if p.get("supplier_key"):
            bizdeki.add(p["supplier_key"])
    print(f"  katalogdaki besleme ürünü: {len(bizdeki)}")

    try:
        min_stock = int((await sx.get_config()).get("min_stock", sx.MIN_STOCK_DEFAULT))
    except Exception:
        min_stock = 1

    var = engelli = yeni_acilir = yeni_stok_yetersiz = anahtarsiz = 0
    ornek_acilir, ornek_yetersiz = [], []
    for rec in kayitlar:
        if not rec.get("name"):
            anahtarsiz += 1
            continue
        try:
            key = supplier_codes.supplier_key(tedarikci, rec["model_ref"])
        except Exception:
            anahtarsiz += 1
            continue
        if key in kara:
            engelli += 1
            continue
        if key in bizdeki:
            var += 1
            continue
        # GERÇEKTEN YENİ → stok eşiğini geçecek mi?
        stoklu = [v for v in (rec.get("variants") or [])
                  if int(v.get("stock") or 0) >= min_stock]
        if stoklu:
            yeni_acilir += 1
            if len(ornek_acilir) < 10:
                ornek_acilir.append((rec.get("name") or "")[:46])
        else:
            yeni_stok_yetersiz += 1
            if len(ornek_yetersiz) < 5:
                _en = max([int(v.get("stock") or 0) for v in (rec.get("variants") or [])] or [0])
                ornek_yetersiz.append(f"{(rec.get('name') or '')[:38]} (en yüksek stok {_en})")

    print()
    print(f"  zaten katalogda          : {var}")
    print(f"  kara listede (atlanır)   : {engelli}")
    print(f"  adı/kodu yok (atlanır)   : {anahtarsiz}")
    print(f"  YENİ ve açılabilir       : {yeni_acilir}   <<< aktarım koşarsa açılacak")
    print(f"  YENİ ama stok < {min_stock}        : {yeni_stok_yetersiz}   (iş kuralı gereği açılmaz)")
    if ornek_acilir:
        print("  açılacak ilk örnekler:")
        for n in ornek_acilir:
            print(f"    {n}")
    if ornek_yetersiz:
        print("  stok eşiğine takılan örnekler:")
        for n in ornek_yetersiz:
            print(f"    {n}")
    print()

    # ── 5. Katalog hareketi: son ne zaman ürün açıldı? ────────────────────
    print("=" * 72)
    print("5) Katalog hareketi (en son ne zaman yeni ürün açıldı?)")
    print("=" * 72)
    print(f"  toplam ürün: {await db.products.count_documents({})}")
    for gun in (1, 7, 30, 60, 90):
        esik = (simdi - timedelta(days=gun)).isoformat()
        try:
            n = await db.products.count_documents({"created_at": {"$gte": esik}})
            print(f"  son {gun:>2} günde açılan: {n}")
        except Exception as e:
            print(f"  son {gun} gün: okunamadı ({e})")
    try:
        async for p in db.products.find({}, {"_id": 0, "name": 1, "created_at": 1}) \
                                  .sort("created_at", -1).limit(5):
            print(f"    {_kisa(p.get('created_at')):<20} {(p.get('name') or '')[:46]}")
    except Exception as e:
        print(f"    okunamadı: {e}")
    print()

    # ── 6. ÇİFT KAYIT denetimi ────────────────────────────────────────────
    # NEDEN: elle tetiklenen aktarım ayrı bir SÜREÇ olarak koşuyor; cron turu
    # (04:30 UTC) aynı anda fırlarsa APScheduler'ın max_instances=1 freni bunu
    # DURDURMAZ — iki süreç aynı beslemeyi aynı anda açabilir. Aynı
    # supplier_key'den iki ürün oluştuysa vitrinde çift görünür ve stok
    # eşitlemesi hangisini güncelleyeceğini bilemez. Bu bölüm onu yakalar.
    print("=" * 72)
    print("6) Çift kayıt denetimi (aynı supplier_key'den birden fazla ürün)")
    print("=" * 72)
    try:
        cift = []
        async for g in db.products.aggregate([
            {"$match": {"supplier_key": {"$nin": [None, ""]}}},
            {"$group": {"_id": "$supplier_key", "n": {"$sum": 1},
                        "adlar": {"$push": "$name"}}},
            {"$match": {"n": {"$gt": 1}}},
            {"$sort": {"n": -1}},
            {"$limit": 25},
        ]):
            cift.append(g)
        if not cift:
            print("  çift kayıt YOK — her supplier_key tek ürüne bağlı.")
        else:
            print(f"  ÇİFT KAYIT VAR — {len(cift)} anahtar (ilk 25 gösteriliyor):")
            for g in cift:
                print(f"    x{g['n']}  {str(g['_id'])[:40]:<40} "
                      f"{(g.get('adlar') or [''])[0][:40]}")
    except Exception as e:
        print(f"  okunamadı: {type(e).__name__}: {e}")
    print()

    # Son 12 saatte saat saat kaç ürün açıldı — iki aktarımın üst üste binip
    # binmediğini gösterir (tek tur tek blok hâlinde görünür).
    print("  son 12 saatte saat başına açılan ürün:")
    try:
        bas = (simdi - timedelta(hours=12)).isoformat()
        sayac = {}
        async for p in db.products.find({"created_at": {"$gte": bas}},
                                        {"_id": 0, "created_at": 1}):
            sayac[_kisa(p.get("created_at"), 13)] = \
                sayac.get(_kisa(p.get("created_at"), 13), 0) + 1
        if not sayac:
            print("    (son 12 saatte ürün açılmadı)")
        for saat in sorted(sayac):
            print(f"    {saat}  {sayac[saat]:>5}")
    except Exception as e:
        print(f"    okunamadı: {type(e).__name__}: {e}")
    print()
    print("TEŞHİS BİTTİ (hiçbir şey yazılmadı).")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
