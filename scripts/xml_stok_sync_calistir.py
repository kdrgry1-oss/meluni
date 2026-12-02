"""xml_stok_sync_calistir.py — Tedarikçi XML stok/fiyat eşitlemesini ELLE bir kez çalıştırır.

NEDEN: cron turu 11 Ekim'den beri koşmadı (zamanlayıcı ölüydü). Zamanlayıcı
onarıldıktan sonra turun kendi kendine fırlamasını beklemek yerine bir kez
elle çalıştırıp (a) eşitlemenin gerçekten çalıştığını kanıtlamak, (b) 52
günlük stok/fiyat gecikmesini hemen kapatmak için.

Aynı tur beslemede artık bulunmayan ürünlerin stoğunu 0'a çeker
(absent_products_zeroed). Emniyet freni: besleme önceki anahtarların %90'ını
içermiyorsa ya da herhangi bir ürün hata verirse sıfırlama YAPILMAZ.

--uygula verilmedikçe HİÇBİR ŞEY yapılmaz (yalnız mevcut durumu basar).
Betik idempotenttir: tekrar çalıştırmak stoğu beslemedeki değere eşitler.

Kullanım (sunucuda):
    cd <DEPLOY_PATH>/current/backend
    <venv>/bin/python ../scripts/xml_stok_sync_calistir.py            # durum
    <venv>/bin/python ../scripts/xml_stok_sync_calistir.py --uygula   # eşitle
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
    ap.add_argument("--uygula", action="store_true", help="Eşitlemeyi ÇALIŞTIRIR (yazar).")
    args = ap.parse_args()

    print(f"# .env  : {_env_yukle()}")
    print(f"# kip   : {'UYGULA (yazar)' if args.uygula else 'DURUM (hiçbir şey yazılmaz)'}")
    print()

    from routes.deps import db                    # noqa: E402
    from routes import supplier_xml as sx         # noqa: E402

    ham = await db.settings.find_one({"id": "supplier_xml"},
                                     {"_id": 0, "enabled": 1, "url_enc": 1,
                                      "last_stock_sync": 1}) or {}
    print(f"  enabled        : {bool(ham.get('enabled'))}")
    print(f"  url_enc        : {'TANIMLI' if ham.get('url_enc') else 'YOK'}")
    print(f"  last_stock_sync: {((ham.get('last_stock_sync') or {}) or {}).get('at') or '(hiç)'}")
    print()
    if not (ham.get("enabled") and ham.get("url_enc")):
        print("BESLEME KAPALI — cron da bu yüzden atlıyor. Panelden açılmalı.")
        return 2
    if not args.uygula:
        print("DURUM KİPİ — eşitlemek için --uygula ver.")
        return 0

    t0 = datetime.now(timezone.utc)
    print("Eşitleme başlıyor (besleme indirilecek, birkaç dakika sürebilir)...")
    try:
        res = await sx.sync_stock()
    except Exception as e:
        import traceback
        print(f"HATA: {type(e).__name__}: {str(e)[:300]}")
        traceback.print_exc()
        return 1
    _sn = (datetime.now(timezone.utc) - t0).total_seconds()
    print(f"Bitti — {_sn:.0f} saniye")
    print()
    for k in ("updated", "not_in_catalog", "failed", "total",
              "absent_products_zeroed", "absent_alias_skipped",
              "retired_single_size", "match_failed_products", "at", "warning"):
        if k in res:
            print(f"  {k:<24}: {res[k]}")
    print()
    print("BİTTİ.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
