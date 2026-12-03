"""xml_urun_aktar.py — Beslemedeki YENİ ürünleri sisteme açar (elle tetikleme).

NEDEN: Günlük yeni-ürün aktarımı 04:30 UTC'de koşuyor ama zamanlayıcı
11 Eki – 2 Ara arası ölü olduğu için 52 gün hiç çalışmadı. Teşhis
(scripts/xml_akis_teshis.py) beslemede 997 gerçekten yeni ve açılabilir
ürün olduğunu gösterdi; bu betik sabahı beklemeden onları açar.

only_new=True: MEVCUT ürünlere DOKUNMAZ (bilgi/fiyat/görsel tazelemesi
yapmaz), yalnız katalogda olmayanları açar. Kara listedeki anahtarlar ve
tüm bedenleri `min_stock` altındaki ürünler iş kuralı gereği atlanır.

Yeni ürün ilk kez açılırken görselleri beslemeden gelir — bu kasıtlı.
Mevcut ürünün görsellerine besleme artık dokunmuyor (İşletme Kuralları →
supplier.feed_overwrite_images, varsayılan KAPALI).

--uygula verilmedikçe HİÇBİR ŞEY yazılmaz.

Kullanım (sunucuda):
    cd <DEPLOY_PATH>/current/backend
    <venv>/bin/python ../scripts/xml_urun_aktar.py             # durum
    <venv>/bin/python ../scripts/xml_urun_aktar.py --uygula    # aktar
    ... --uygula --limit 50                                    # ilk 50 kayıt
"""
import argparse
import asyncio
import os
import sys
from datetime import datetime, timezone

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


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--uygula", action="store_true", help="Aktarımı YAPAR (yazar).")
    ap.add_argument("--limit", type=int, default=0, help="En fazla N besleme kaydı işle.")
    ap.add_argument("--tazele", action="store_true",
                    help="only_new=False: MEVCUT ürünlerin bilgilerini de tazeler. "
                         "Varsayılan KAPALI — mevcutlara dokunulmaz.")
    args = ap.parse_args()

    print(f"# .env   : {_env_yukle()}")
    print(f"# kip    : {'UYGULA (yazar)' if args.uygula else 'DURUM (hiçbir şey yazılmaz)'}")
    print(f"# kapsam : {'mevcutlar da tazelenecek' if args.tazele else 'YALNIZ yeni ürünler'}")
    if args.limit:
        print(f"# limit  : {args.limit} kayıt")
    print()

    from routes.deps import db                    # noqa: E402
    from routes import supplier_xml as sx         # noqa: E402

    ham = await db.settings.find_one({"id": "supplier_xml"},
                                     {"_id": 0, "enabled": 1, "url_enc": 1,
                                      "last_import": 1}) or {}
    print(f"  enabled     : {bool(ham.get('enabled'))}")
    print(f"  url_enc     : {'TANIMLI' if ham.get('url_enc') else 'YOK'}")
    print(f"  last_import : {((ham.get('last_import') or {}) or {}).get('at') or '(hiç)'}")
    print(f"  ürün sayısı : {await db.products.count_documents({})}")
    print()
    if not (ham.get("enabled") and ham.get("url_enc")):
        print("BESLEME KAPALI — aktarım yapılamaz. Panelden açılmalı.")
        return 2
    if not args.uygula:
        print("DURUM KİPİ — aktarmak için --uygula ver.")
        return 0

    t0 = datetime.now(timezone.utc)
    print("Aktarım başlıyor (besleme indirilecek; 997 yeni ürün için ~45 dk sürebilir)...")
    try:
        res = await sx.import_products(only_new=not args.tazele, limit=args.limit)
    except Exception as e:
        import traceback
        print(f"HATA: {type(e).__name__}: {str(e)[:300]}")
        traceback.print_exc()
        return 1
    _dk = (datetime.now(timezone.utc) - t0).total_seconds() / 60.0
    print(f"Bitti — {_dk:.1f} dakika")
    print()
    if res.get("skipped_locked"):
        # Süreçler-arası kilit: başka bir aktarım (cron ya da panel) sürüyor.
        # Hata değil — iki tur üst üste binip aynı ürünü iki kez açmasın diye.
        print("ATLANDI: başka bir aktarım sürüyor — kilit sahibi: "
              f"{res.get('lock_owner')}")
        print("Beklemek yerine o tur bitince tekrar tetikleyin.")
        return 0
    for k in ("created", "updated", "skipped", "failed", "blocked",
              "low_stock_skipped", "retired_single_size", "deactivated",
              "deleted", "total", "price_markup", "min_stock", "at"):
        if k in res:
            print(f"  {k:<22}: {res[k]}")
    print()
    print(f"  ürün sayısı (sonra)   : {await db.products.count_documents({})}")
    print()
    print("En yeni 10 ürün:")
    async for p in db.products.find({}, {"_id": 0, "name": 1, "created_at": 1}) \
                              .sort("created_at", -1).limit(10):
        print(f"    {str(p.get('created_at'))[:19]:<20} {(p.get('name') or '')[:46]}")
    print()
    print("BİTTİ.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
