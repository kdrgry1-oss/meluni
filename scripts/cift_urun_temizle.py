"""cift_urun_temizle.py — Aynı tedarikçi anahtarından ÇİFT açılmış ürünleri temizler.

NEDEN: Elle tetiklenen yeni-ürün aktarımı sunucuda AYRI BİR SÜREÇ olarak koşar.
3 Aralık 2026'da elle tetiklenen tur (04:19–05:31) ile günlük 04:30 cron turu
üst üste bindi. APScheduler'ın `max_instances=1` freni yalnız kendi iş
havuzunu korur, ayrı bir süreci DURDURMAZ — iki tur aynı beslemeyi aynı anda
işleyip aynı `supplier_key` için iki ürün açtı. Sonuç: vitrinde çift kayıt ve
stok eşitlemesinin hangi kaydı güncelleyeceğinin belirsizleşmesi.

Kodlar (model_code / stock_code / barcode) `supplier_code_map` üzerinden
IDEMPOTENT üretilir, yani iki kopya AYNI kodları ve AYNI barkodları taşır.
Bu yüzden fazla kopyayı silmek kod/barkod yeniden numaralandırması
GEREKTİRMEZ ve `trendyol_push_state` barkod bazlı tutulduğu için yetim kayıt
bırakmaz.

HANGİ KOPYA KALIR (öncelik sırası):
  1. SİPARİŞ GÖRMÜŞ kopya — geçmiş sipariş detayı ürüne referans verir, asla
     silinmez. İki kopya da sipariş görmüşse GRUP ATLANIR (elle incelenmeli).
  2. Görselleri panelden değiştirilmiş kopya (`images_custom`) — kullanıcının
     emeği kaybolmasın.
  3. Daha ESKİ kopya (ilk açılan) — kategori sırası/bağlantılar ona göre
     oluşmuş olabilir.
  4. Eşitlikte: daha çok görseli, sonra daha çok varyantı olan.

Silme yöntemi sistemin kendi yoluyla AYNI: `db.products.delete_one({"id": ...})`
(import_products stok eşiğine düşen, hiç sipariş edilmemiş ürünü de böyle siler).

--uygula verilmedikçe HİÇBİR ŞEY SİLİNMEZ (yalnız rapor basar).

Kullanım (sunucuda):
    cd <DEPLOY_PATH>/current/backend
    <venv>/bin/python ../scripts/cift_urun_temizle.py            # rapor
    <venv>/bin/python ../scripts/cift_urun_temizle.py --uygula   # temizle
"""
import argparse
import asyncio
import os
import sys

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


def _stok(p) -> int:
    t = 0
    for v in (p.get("variants") or []):
        try:
            t += int(v.get("stock") or 0)
        except Exception:
            pass
    return t


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--uygula", action="store_true", help="Fazla kopyaları SİLER.")
    ap.add_argument("--ayrinti", type=int, default=15,
                    help="Kaç grubun ayrıntısı basılsın (0 = hiç).")
    args = ap.parse_args()

    print(f"# .env  : {_env_yukle()}")
    print(f"# kip   : {'UYGULA (siler)' if args.uygula else 'RAPOR (hiçbir şey silinmez)'}")
    print()

    from routes.deps import db  # noqa: E402

    toplam_urun = await db.products.count_documents({})
    print(f"  toplam ürün: {toplam_urun}")

    # ── Çift grupları topla ───────────────────────────────────────────────
    gruplar = []
    async for g in db.products.aggregate([
        {"$match": {"supplier_key": {"$nin": [None, ""]}}},
        {"$group": {"_id": "$supplier_key", "n": {"$sum": 1}}},
        {"$match": {"n": {"$gt": 1}}},
    ], allowDiskUse=True):
        gruplar.append((g["_id"], g["n"]))

    fazla = sum(n - 1 for _, n in gruplar)
    print(f"  çift/çoklu anahtar sayısı : {len(gruplar)}")
    print(f"  FAZLA kayıt (silinecek üst sınır): {fazla}")
    print()
    if not gruplar:
        print("Çift kayıt YOK — yapılacak bir şey yok.")
        return 0

    silinecek = []          # (key, keeper_id, [drop_id...])
    atlanan_siparis = []    # iki kopya da sipariş görmüş
    atlanan_hata = []

    for key, _n in gruplar:
        try:
            kopyalar = []
            async for p in db.products.find(
                    {"supplier_key": key},
                    {"_id": 0, "id": 1, "name": 1, "created_at": 1, "is_active": 1,
                     "images": 1, "images_custom": 1, "variants": 1}):
                pid = p.get("id")
                p["_siparis"] = bool(await db.orders.find_one(
                    {"items.product_id": pid}, {"_id": 1})) if pid else False
                p["_gorsel"] = len(p.get("images") or [])
                p["_varyant"] = len(p.get("variants") or [])
                kopyalar.append(p)
            if len(kopyalar) < 2:
                continue

            siparisli = [p for p in kopyalar if p["_siparis"]]
            if len(siparisli) > 1:
                atlanan_siparis.append((key, [p["id"] for p in siparisli]))
                continue
            if len(siparisli) == 1:
                tutulan = siparisli[0]
            else:
                # Öncelik: images_custom → en eski → çok görsel → çok varyant
                tutulan = sorted(
                    kopyalar,
                    key=lambda p: (0 if p.get("images_custom") else 1,
                                   str(p.get("created_at") or ""),
                                   -p["_gorsel"], -p["_varyant"]))[0]
            atilacak = [p for p in kopyalar
                        if p["id"] != tutulan["id"] and not p["_siparis"]]
            if atilacak:
                silinecek.append((key, tutulan, atilacak))
        except Exception as e:
            atlanan_hata.append((key, f"{type(e).__name__}: {e}"))

    print(f"  temizlenecek grup : {len(silinecek)}")
    print(f"  silinecek kayıt   : {sum(len(d) for _, _, d in silinecek)}")
    print(f"  ATLANAN (iki kopya da sipariş görmüş): {len(atlanan_siparis)}")
    print(f"  ATLANAN (okuma hatası)               : {len(atlanan_hata)}")
    print()

    if atlanan_siparis:
        print("  !! Elle incelenmeli — iki kopya da sipariş görmüş:")
        for key, ids in atlanan_siparis[:20]:
            print(f"    {key:<34} {', '.join(ids)}")
        print()
    if atlanan_hata:
        print("  !! Okuma hatası:")
        for key, msg in atlanan_hata[:10]:
            print(f"    {key:<34} {msg}")
        print()

    if args.ayrinti and silinecek:
        print(f"  İlk {min(args.ayrinti, len(silinecek))} grubun ayrıntısı "
              f"(K=kalır, S=silinir):")
        for key, tut, atil in silinecek[:args.ayrinti]:
            print(f"    {key}  —  {(tut.get('name') or '')[:44]}")
            for p, isaret in [(tut, "K")] + [(x, "S") for x in atil]:
                print(f"      {isaret}  {p['id']}  olusma={str(p.get('created_at'))[:19]}  "
                      f"aktif={bool(p.get('is_active'))}  gorsel={p['_gorsel']}  "
                      f"varyant={p['_varyant']}  stok={_stok(p)}  "
                      f"ozel_gorsel={bool(p.get('images_custom'))}  "
                      f"siparis={p['_siparis']}")
        print()

    if not args.uygula:
        print("RAPOR KİPİ — silmek için --uygula ver.")
        return 0

    sayi = hata = 0
    for key, _tut, atil in silinecek:
        for p in atil:
            try:
                r = await db.products.delete_one({"id": p["id"]})
                sayi += int(getattr(r, "deleted_count", 0) or 0)
            except Exception as e:
                hata += 1
                print(f"  SİLİNEMEDİ {p['id']} ({key}): {type(e).__name__}: {e}")
    print(f"  silindi : {sayi}")
    print(f"  hata    : {hata}")
    print()
    print(f"  toplam ürün (sonra): {await db.products.count_documents({})}")

    # Doğrulama: aynı sorguyu tekrar koş, kalan çift var mı?
    kalan = 0
    async for g in db.products.aggregate([
        {"$match": {"supplier_key": {"$nin": [None, ""]}}},
        {"$group": {"_id": "$supplier_key", "n": {"$sum": 1}}},
        {"$match": {"n": {"$gt": 1}}},
        {"$count": "k"},
    ], allowDiskUse=True):
        kalan = g.get("k", 0)
    print(f"  kalan çift anahtar : {kalan}"
          f"{'  (yalnız elle incelenecekler)' if kalan else '  — temiz'}")
    print()
    print("BİTTİ.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
