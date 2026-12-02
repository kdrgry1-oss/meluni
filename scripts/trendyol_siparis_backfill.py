"""trendyol_siparis_backfill.py — Otomatik çekmeyi AÇ + geçmiş siparişleri içeri al.

NEDEN: `marketplace_accounts → trendyol` üzerinde `auto_sync.orders_enabled`
hiç açılmamıştı (`_last_orders_sync = (hiç)`), bu yüzden scheduler sipariş
çekmeyi bir kez bile tetiklemedi ve Trendyol siparişleri panele düşmedi.

Scheduler'ın kendi çekimi yalnız SON 14 GÜNE bakar; daha eski siparişler
otomatik açılsa bile asla gelmez. Mevcut `_reconcile_trendyol_terminal`
geçmişi tarar ama YALNIZ iptal/iade siparişleri ekler — teslim edilmiş /
kargodaki normal siparişleri atlar. Bu yüzden geçmiş için ayrı bir çekim
gerekiyor: burada cron'un insert mantığının aynısı, tarih dilimlerine
bölünmüş hâlde uygulanır (Trendyol sipariş ucu tek istekte ~14 günden uzun
aralık kabul etmiyor).

İDEMPOTENT: aynı order_number+platform ikinci kez EKLENMEZ; mevcutsa
scheduler'ın `_update_existing_trendyol_order` fonksiyonuyla güncellenir
(iptal/iade yansıması, stok iadesi dahil). Betiği tekrar çalıştırmak
sipariş çoğaltmaz.

STOK: yeni eklenen ve iptal/iade OLMAYAN her sipariş için stok düşülür —
cron'un davranışının aynısı (`_decrement_stock_for_imported_order`).
İptal/iade gelen siparişte stok DÜŞÜLMEZ (hiç rezerve edilmemişti).

Önce daima bir PLAN (dry-run) basar: kaç sipariş eklenecek, kaçı
güncellenecek, kaç tanesi için stok düşecek. `--uygula` verilmedikçe
hiçbir şey yazılmaz.

Kullanım (sunucuda):
    cd <DEPLOY_PATH>/current/backend
    <venv>/bin/python ../scripts/trendyol_siparis_backfill.py              # yalnız plan
    <venv>/bin/python ../scripts/trendyol_siparis_backfill.py --uygula     # uygula
    ... --gun 92 --ac-siparis --ac-urun                                    # açma + 3 ay
"""
import argparse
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


async def _ayarlari_uygula(db, args) -> None:
    """marketplace_accounts → trendyol otomatik senkron bayrak/sıklık güncellemesi."""
    yaz = {}
    if args.ac_siparis:
        yaz["auto_sync.orders_enabled"] = True
    if args.ac_urun:
        yaz["auto_sync.products_enabled"] = True
    if args.siparis_dk > 0:
        yaz["auto_sync.orders_interval_min"] = int(args.siparis_dk)
    if args.urun_dk > 0:
        yaz["auto_sync.products_interval_min"] = int(args.urun_dk)
    if not yaz:
        return
    print("=" * 72)
    print("Otomatik senkron ayarları")
    print("=" * 72)
    r = await db.marketplace_accounts.update_one({"key": "trendyol"}, {"$set": yaz})
    print(f"  yazılan alanlar  : {', '.join(sorted(yaz))}")
    print(f"  güncellenen kayıt: {r.modified_count} (eşleşen: {r.matched_count})")
    acc = await db.marketplace_accounts.find_one({"key": "trendyol"}, {"_id": 0}) or {}
    s = acc.get("auto_sync") or {}
    print(f"  enabled          = {bool(acc.get('enabled'))}")
    print(f"  orders_enabled   = {bool(s.get('orders_enabled'))}  "
          f"(aralık {s.get('orders_interval_min') or '-'} dk)")
    print(f"  products_enabled = {bool(s.get('products_enabled'))}  "
          f"(aralık {s.get('products_interval_min') or '-'} dk)")
    print()


async def _siparisleri_getir(istemci, bas_ms, bit_ms, log=print):
    """Bir tarih diliminin TÜM sayfalarını toplar."""
    hepsi = []
    sayfa = 0
    while sayfa < 50:
        try:
            r = await istemci.get_orders(start_date_ms=bas_ms, end_date_ms=bit_ms,
                                         size=200, page=sayfa)
        except Exception as e:
            log(f"      !! sorgu hatası (sayfa {sayfa}): {type(e).__name__}: {str(e)[:120]}")
            break
        parca = r.get("content") or []
        hepsi.extend(parca)
        sayfa += 1
        if not parca or sayfa >= (r.get("totalPages") or 0):
            break
    return hepsi


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--gun", type=int, default=92,
                    help="Kaç günlük geçmiş çekilecek (varsayılan 92 ≈ 3 ay).")
    ap.add_argument("--dilim", type=int, default=14,
                    help="Tarih dilimi (gün). Trendyol ~14 günden uzun aralık kabul etmez.")
    ap.add_argument("--uygula", action="store_true",
                    help="YAZAR: siparişleri ekler/güncceller, stok düşer.")
    ap.add_argument("--ac-siparis", action="store_true",
                    help="auto_sync.orders_enabled = True yapar.")
    ap.add_argument("--ac-urun", action="store_true",
                    help="auto_sync.products_enabled = True yapar.")
    ap.add_argument("--siparis-dk", type=int, default=0,
                    help="auto_sync.orders_interval_min (0 = dokunma).")
    ap.add_argument("--urun-dk", type=int, default=0,
                    help="auto_sync.products_interval_min (0 = dokunma).")
    args = ap.parse_args()

    print(f"# .env      : {_env_yukle()}")
    print(f"# MONGO_URL : {'TANIMLI' if os.environ.get('MONGO_URL') else 'YOK'}")
    print(f"# kip       : {'UYGULA (yazar)' if args.uygula else 'PLAN (hiçbir şey yazılmaz)'}")
    print(f"# geçmiş    : {args.gun} gün, {args.dilim} günlük dilimler")
    print()

    from routes.deps import db, generate_id                      # noqa: E402
    from routes.integrations import (get_trendyol_config,        # noqa: E402
                                     map_trendyol_order, _ms_to_iso)
    from trendyol_client import TrendyolClient                   # noqa: E402
    # scheduler modülü import'ta iş BAŞLATMAZ (_scheduler = None, start() yok).
    from scheduler import _update_existing_trendyol_order        # noqa: E402

    cfg = await get_trendyol_config()
    if not cfg.get("is_active"):
        print("HATA: Trendyol entegrasyonu kapalı (is_active=False). Durduruldu.")
        return 2
    istemci = TrendyolClient(supplier_id=cfg["supplier_id"], api_key=cfg["api_key"],
                             api_secret=cfg["api_secret"], mode=cfg["mode"])

    # ── 1. Geçmişi dilim dilim tara ───────────────────────────────────────
    # --gun 0 → geçmiş taraması YOK; betik yalnız ayar değiştirmek için çalışır
    # (sıklık/bayrak güncellemesi). Beslemeyi boşuna indirmez.
    if args.gun <= 0:
        print("(--gun 0 → geçmiş taraması atlandı; yalnız ayarlar uygulanacak)")
        print()
        tum_siparisler = {}
        yeni, mevcut = [], []
        if not args.uygula:
            print("PLAN KİPİ — hiçbir şey yazılmadı. Uygulamak için --uygula ver.")
            return 0
        await _ayarlari_uygula(db, args)
        return 0

    print("=" * 72)
    print("1) Trendyol geçmişi taranıyor")
    print("=" * 72)
    simdi = datetime.now()
    gecen = 0
    dilim_sonu = simdi
    tum_siparisler = {}          # orderNumber → ham sipariş (tekilleştirir)
    while gecen < args.gun:
        bu = min(args.dilim, args.gun - gecen)
        dilim_basi = dilim_sonu - timedelta(days=bu)
        parca = await _siparisleri_getir(
            istemci, int(dilim_basi.timestamp() * 1000), int(dilim_sonu.timestamp() * 1000))
        for p in parca:
            no = str(p.get("orderNumber"))
            if no and no != "None":
                tum_siparisler[no] = p
        print(f"  {dilim_basi:%Y-%m-%d} → {dilim_sonu:%Y-%m-%d} : {len(parca)} paket")
        dilim_sonu = dilim_basi
        gecen += bu
        await asyncio.sleep(0.3)         # Trendyol rate limit
    print(f"  TOPLAM tekil sipariş: {len(tum_siparisler)}")
    print()

    # ── 2. Plan: ne eklenecek, ne güncellenecek, stok nereye düşecek ──────
    print("=" * 72)
    print("2) Plan")
    print("=" * 72)
    yeni, mevcut, stok_dusecek = [], [], 0
    for no, ham in tum_siparisler.items():
        var = await db.orders.find_one({"order_number": no, "platform": "trendyol"},
                                       {"_id": 0, "id": 1, "status": 1})
        if var:
            mevcut.append((no, ham))
        else:
            yeni.append((no, ham))
            if (map_trendyol_order(ham) or {}).get("status") not in ("cancelled", "returned"):
                stok_dusecek += 1
    print(f"  eklenecek YENİ sipariş      : {len(yeni)}")
    print(f"  zaten var (güncellenecek)   : {len(mevcut)}")
    print(f"  stok DÜŞÜLECEK sipariş      : {stok_dusecek}  (iptal/iade olanlarda düşmez)")
    if yeni:
        print("  eklenecek ilk 15 (no / tarih / durum):")
        for no, ham in yeni[:15]:
            _t = _ms_to_iso(ham.get("orderDate")) or ""
            print(f"    {no:<18} {_kisa(_t):<20} {ham.get('status')}")
    print()

    if not args.uygula:
        print("PLAN KİPİ — hiçbir şey yazılmadı. Uygulamak için --uygula ver.")
        return 0

    # ── 3. Uygula ─────────────────────────────────────────────────────────
    print("=" * 72)
    print("3) Uygulanıyor")
    print("=" * 72)
    eklendi = guncellendi = hata = 0
    from routes.integrations import _decrement_stock_for_imported_order
    for no, ham in yeni:
        try:
            data = map_trendyol_order(ham)
            data["id"] = generate_id()
            # created_at = GERÇEK sipariş tarihi (orderDate) — cron ile tutarlı;
            # 'now' yazmak geçmiş siparişleri bugüne taşıyıp raporları bozar.
            data["created_at"] = (_ms_to_iso(ham.get("orderDate"))
                                  or datetime.now(timezone.utc).isoformat())
            await db.orders.insert_one(data)
            eklendi += 1
            if data.get("status") not in ("cancelled", "returned"):
                await _decrement_stock_for_imported_order(data, "trendyol")
        except Exception as e:
            hata += 1
            print(f"  !! {no}: {type(e).__name__}: {str(e)[:120]}")
    for no, ham in mevcut:
        try:
            var = await db.orders.find_one({"order_number": no, "platform": "trendyol"})
            if var and await _update_existing_trendyol_order(
                    db, var, map_trendyol_order(ham), no, "trendyol_manuel_backfill",
                    t_order=ham):
                guncellendi += 1
        except Exception as e:
            hata += 1
            print(f"  !! {no} (güncelleme): {type(e).__name__}: {str(e)[:120]}")
    print(f"  eklendi      : {eklendi}")
    print(f"  güncellendi  : {guncellendi}")
    print(f"  hata         : {hata}")
    print()

    # ── 4. Otomatik senkron ayarları ──────────────────────────────────────
    await _ayarlari_uygula(db, args)

    # ── 5. Sonuç ──────────────────────────────────────────────────────────
    print("=" * 72)
    print("5) Panelde son durum")
    print("=" * 72)
    print(f"  orders koleksiyonu: {await db.orders.count_documents({})} kayıt")
    cur = db.orders.find({"platform": "trendyol"},
                         {"_id": 0, "order_number": 1, "created_at": 1, "status": 1}) \
                   .sort("created_at", -1).limit(10)
    async for o in cur:
        print(f"    {str(o.get('order_number')):<18} {_kisa(o.get('created_at')):<20} "
              f"{o.get('status')}")
    print()
    print("BİTTİ.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
