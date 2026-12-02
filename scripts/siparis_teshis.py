"""siparis_teshis.py — "Güncel siparişler neden gelmiyor?" teşhisi (SALT OKUMA).

NEDEN: Otomatik Trendyol sipariş çekme üç ayrı veritabanı değerine bağlı ve
üçü de panelden sessizce kapanabiliyor:

  1. marketplace_accounts → trendyol: `enabled` + `auto_sync.orders_enabled`
     (kapalıysa scheduler sipariş çekmeyi hiç tetiklemez)
  2. Acil durum anahtarı `pause_marketplace_sync` / `restore_mode`
     (açıksa TÜM pazaryeri işleri atlanır — log'a yalnız uyarı düşer)
  3. Trendyol entegrasyonu `is_active` (kapalıysa çekme fonksiyonu baştan döner)

Bu betik üçünü + son sipariş akışını + son `order_pull` kayıtlarını basar.
HİÇBİR ŞEY YAZMAZ ve sır (MONGO_URL, API anahtarı, müşteri bilgisi) BASMAZ.

Kullanım (sunucuda):
    cd <DEPLOY_PATH>/current/backend
    <DEPLOY_PATH>/shared/venv/bin/python ../scripts/siparis_teshis.py

Workflow üzerinden stdin ile de çalışır:
    ssh sunucu "cd .../backend && .../python -" < scripts/siparis_teshis.py
"""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

try:                                    # stdin'den çalıştırılınca __file__ yoktur
    _HERE = os.path.dirname(os.path.abspath(__file__))
except NameError:
    _HERE = os.getcwd()
for _yol in (os.path.join(_HERE, "..", "backend"), os.getcwd()):
    if os.path.isdir(_yol):
        sys.path.insert(0, _yol)


def _env_yukle() -> str:
    """.env'i olası konumlardan yükler. Dosya YOLUNU döndürür (içeriğini ASLA basmaz)."""
    try:
        from dotenv import load_dotenv
    except Exception:
        return "(python-dotenv yok)"
    adaylar = [
        os.path.join(os.getcwd(), ".env"),
        os.path.join(os.getcwd(), "..", ".env"),
        os.path.join(os.getcwd(), "..", "..", "shared", ".env"),
    ]
    for a in adaylar:
        if os.path.isfile(a):
            load_dotenv(a)
            return os.path.abspath(a)
    return "(bulunamadı)"


def _kisa(v, n=19):
    s = "" if v is None else str(v)
    return s[:n]


async def main() -> int:
    env_yolu = _env_yukle()
    print(f"# .env           : {env_yolu}")
    print(f"# MONGO_URL      : {'TANIMLI' if os.environ.get('MONGO_URL') else 'YOK'}")
    print(f"# DB_NAME        : {'TANIMLI' if os.environ.get('DB_NAME') else 'YOK'}")
    print(f"# RESTORE_MODE   : {os.environ.get('RESTORE_MODE') or '(kapalı)'}")
    print()

    from routes.deps import db  # noqa: E402

    simdi = datetime.now(timezone.utc)

    # ── 1. Pazaryeri hesabı: otomatik sipariş çekme açık mı? ──────────────
    print("=" * 72)
    print("1) marketplace_accounts — otomatik senkron ayarları")
    print("=" * 72)
    bulundu = False
    async for acc in db.marketplace_accounts.find({}, {"_id": 0}):
        bulundu = True
        k = acc.get("key")
        s = acc.get("auto_sync") or {}
        print(f"  {k:<14} enabled={bool(acc.get('enabled'))}")
        print(f"                 orders_enabled   = {bool(s.get('orders_enabled'))}  "
              f"(aralık {s.get('orders_interval_min') or '-'} dk)")
        print(f"                 products_enabled = {bool(s.get('products_enabled'))}  "
              f"(aralık {s.get('products_interval_min') or '-'} dk)")
        print(f"                 _last_orders_sync   = {_kisa(acc.get('_last_orders_sync')) or '(hiç)'}")
        print(f"                 _last_products_sync = {_kisa(acc.get('_last_products_sync')) or '(hiç)'}")
        # Damga ne kadar eski?
        try:
            _lo = acc.get("_last_orders_sync")
            if _lo:
                _d = datetime.fromisoformat(_lo)
                if _d.tzinfo is None:
                    _d = _d.replace(tzinfo=timezone.utc)
                _dk = (simdi - _d).total_seconds() / 60.0
                _bayrak = "  <<< ESKİ! sipariş çekme DURMUŞ" if _dk > 15 else ""
                print(f"                 son çekmeden beri   = {_dk:.0f} dk{_bayrak}")
        except Exception:
            pass
        print()
    if not bulundu:
        print("  !!! marketplace_accounts KOLEKSİYONU BOŞ — scheduler hiçbir")
        print("      pazaryeri için sipariş çekmeyi tetiklemez (tick döngüsü boş döner).")
        print()

    # ── 2. Acil durum anahtarları ─────────────────────────────────────────
    print("=" * 72)
    print("2) Acil durum anahtarları (açıksa pazaryeri işleri SESSİZCE atlanır)")
    print("=" * 72)
    try:
        import security_switches as _ss
        doc = await db.settings.find_one({"id": _ss._DOC_ID}, {"_id": 0}) or {}
        sw = doc.get("switches") if isinstance(doc.get("switches"), dict) else {}
        if not sw:
            print("  (hiç anahtar kaydı yok → hepsi KAPALI, sorun burada değil)")
        for ad in ("pause_marketplace_sync", "restore_mode", "freeze_refunds"):
            e = sw.get(ad) if isinstance(sw.get(ad), dict) else {}
            acik = bool(e.get("on"))
            isaret = "  <<< BU SORUNU AÇIKLAR" if (acik and ad != "freeze_refunds") else ""
            print(f"  {ad:<26} {'AÇIK' if acik else 'kapalı'}"
                  f"{('  (' + str(e.get('by') or '?') + ' / ' + _kisa(e.get('at')) + ')') if acik else ''}"
                  f"{isaret}")
    except Exception as e:
        print(f"  anahtarlar okunamadı: {e}")
    print()

    # ── 3. Trendyol entegrasyonu aktif mi? ────────────────────────────────
    print("=" * 72)
    print("3) Trendyol entegrasyon ayarı (is_active)")
    print("=" * 72)
    try:
        from routes.integrations import get_trendyol_config
        cfg = await get_trendyol_config()
        # SIR BASMA: yalnız var/yok ve mod.
        print(f"  is_active   = {bool(cfg.get('is_active'))}"
              f"{'   <<< KAPALI → cron baştan döner' if not cfg.get('is_active') else ''}")
        print(f"  mode        = {cfg.get('mode')}")
        print(f"  supplier_id = {'TANIMLI' if cfg.get('supplier_id') else 'YOK'}")
        print(f"  api_key     = {'TANIMLI' if cfg.get('api_key') else 'YOK'}")
        print(f"  api_secret  = {'TANIMLI' if cfg.get('api_secret') else 'YOK'}")
    except Exception as e:
        print(f"  config okunamadı: {e}")
    print()

    # ── 4. Sipariş akışı: son 14 gün ──────────────────────────────────────
    print("=" * 72)
    print("4) Sipariş akışı — son 14 gün (platforma göre)")
    print("=" * 72)
    esik = (simdi - timedelta(days=14)).isoformat()
    try:
        boru = [
            {"$match": {"created_at": {"$gte": esik}}},
            {"$group": {"_id": "$platform", "adet": {"$sum": 1},
                        "en_yeni": {"$max": "$created_at"}}},
            {"$sort": {"adet": -1}},
        ]
        satir = 0
        async for g in db.orders.aggregate(boru):
            satir += 1
            print(f"  {str(g.get('_id') or 'web'):<14} {g.get('adet'):>5} sipariş   "
                  f"en yeni: {_kisa(g.get('en_yeni'))}")
        if not satir:
            print("  son 14 günde HİÇ sipariş yok.")
    except Exception as e:
        print(f"  toplanamadı: {e}")
    print()

    print("  --- son 10 Trendyol siparişi (no / tarih / durum) ---")
    try:
        cur = db.orders.find({"platform": "trendyol"},
                             {"_id": 0, "order_number": 1, "created_at": 1, "status": 1}) \
                       .sort("created_at", -1).limit(10)
        bos = True
        async for o in cur:
            bos = False
            print(f"    {str(o.get('order_number')):<18} {_kisa(o.get('created_at')):<20} "
                  f"{o.get('status')}")
        if bos:
            print("    (hiç Trendyol siparişi yok)")
    except Exception as e:
        print(f"    okunamadı: {e}")
    print()

    print("  --- son 5 site siparişi (no / tarih / durum / ödeme) ---")
    try:
        cur = db.orders.find({"platform": {"$in": [None, "web", "site"]}},
                             {"_id": 0, "order_number": 1, "created_at": 1,
                              "status": 1, "payment_status": 1}) \
                       .sort("created_at", -1).limit(5)
        bos = True
        async for o in cur:
            bos = False
            print(f"    {str(o.get('order_number')):<18} {_kisa(o.get('created_at')):<20} "
                  f"{str(o.get('status')):<18} {o.get('payment_status')}")
        if bos:
            print("    (hiç site siparişi yok)")
    except Exception as e:
        print(f"    okunamadı: {e}")
    print()

    # ── 5. Entegrasyon kayıtları: cron gerçekten koşuyor mu? ──────────────
    print("=" * 72)
    print("5) integration_logs — son 'order_pull' kayıtları (cron koşuyor mu?)")
    print("=" * 72)
    for koleksiyon in ("integration_logs", "integration_events"):
        try:
            cur = db[koleksiyon].find({"action": "order_pull"},
                                      {"_id": 0, "marketplace": 1, "status": 1,
                                       "message": 1, "created_at": 1, "at": 1}) \
                                .sort([("created_at", -1), ("at", -1)]).limit(12)
            satir = 0
            async for ev in cur:
                satir += 1
                if satir == 1:
                    print(f"  [{koleksiyon}]")
                _t = _kisa(ev.get("created_at") or ev.get("at"))
                print(f"    {_t:<20} {str(ev.get('marketplace')):<12} "
                      f"{str(ev.get('status')):<9} {str(ev.get('message'))[:90]}")
            if satir:
                break
        except Exception:
            continue
    else:
        print("  order_pull kaydı bulunamadı.")
    # ── 6. DOĞRU VERİTABANI MI? Katalogla çapraz kontrol ──────────────────
    # Sipariş tablosu beklenmedik şekilde boşsa ilk şüphe "yanlış/boş veritabanı"
    # olur. Ürün sayısı canlıdaki kataloğu (~4.2 bin) tutuyorsa veritabanı
    # DOĞRUDUR ve sipariş geçmişi gerçekten ince demektir.
    print("=" * 72)
    print("6) Veritabanı çapraz kontrolü (doğru DB'ye mi bakıyoruz?)")
    print("=" * 72)
    try:
        print(f"  veritabanı adı   : {db.name}")
    except Exception:
        pass
    for ad in ("products", "orders", "users", "categories", "integration_logs"):
        try:
            print(f"  {ad:<17}: {await db[ad].count_documents({})} kayıt")
        except Exception as e:
            print(f"  {ad:<17}: okunamadı ({e})")
    print()
    print("  --- tüm zamanlar: platforma göre sipariş ---")
    try:
        satir = 0
        async for g in db.orders.aggregate([
                {"$group": {"_id": "$platform", "adet": {"$sum": 1},
                            "en_eski": {"$min": "$created_at"},
                            "en_yeni": {"$max": "$created_at"}}},
                {"$sort": {"adet": -1}}]):
            satir += 1
            print(f"    {str(g.get('_id') or '(yok/web)'):<14} {g.get('adet'):>6} "
                  f"| {_kisa(g.get('en_eski'))} → {_kisa(g.get('en_yeni'))}")
        if not satir:
            print("    orders KOLEKSİYONU TAMAMEN BOŞ.")
    except Exception as e:
        print(f"    okunamadı: {e}")
    print()
    print("  --- en yeni 5 sipariş (platform ne olursa olsun) ---")
    try:
        cur = db.orders.find({}, {"_id": 0, "order_number": 1, "created_at": 1,
                                  "status": 1, "platform": 1}) \
                       .sort("created_at", -1).limit(5)
        bos = True
        async for o in cur:
            bos = False
            print(f"    {str(o.get('order_number')):<18} {_kisa(o.get('created_at')):<20} "
                  f"{str(o.get('platform') or '(yok)'):<12} {o.get('status')}")
        if bos:
            print("    (yok)")
    except Exception as e:
        print(f"    okunamadı: {e}")
    print()

    # ── 7. Trendyol'da BEKLEYEN sipariş var mı? (canlı GET, salt okuma) ───
    # Otomatik çekmeyi açmanın etkisini ÖNCEDEN ölçmek için: içeri gelecek
    # sipariş sayısı = açılışta stok düşülecek sipariş sayısı.
    print("=" * 72)
    print("7) Trendyol'da bekleyen sipariş (canlı sorgu — SALT OKUMA)")
    print("=" * 72)
    try:
        from routes.integrations import get_trendyol_config
        from trendyol_client import TrendyolClient
        cfg = await get_trendyol_config()
        istemci = TrendyolClient(
            supplier_id=cfg["supplier_id"], api_key=cfg["api_key"],
            api_secret=cfg["api_secret"], mode=cfg["mode"])
        bitis = int(simdi.timestamp() * 1000)
        baslangic = int((simdi - timedelta(days=14)).timestamp() * 1000)
        toplam = None
        ilkler = []
        durumlar = {}
        sayfa = 0
        while sayfa < 50:
            r = await istemci.get_orders(start_date_ms=baslangic, end_date_ms=bitis,
                                         size=200, page=sayfa)
            parca = r.get("content") or []
            if toplam is None:
                toplam = r.get("totalElements")
            for p in parca:
                durumlar[str(p.get("status"))] = durumlar.get(str(p.get("status")), 0) + 1
                if len(ilkler) < 8:
                    _t = p.get("orderDate")
                    try:
                        _t = datetime.fromtimestamp(int(_t) / 1000, timezone.utc).isoformat()
                    except Exception:
                        pass
                    ilkler.append((p.get("orderNumber"), _kisa(_t), p.get("status")))
            sayfa += 1
            if not parca or sayfa >= (r.get("totalPages") or 0):
                break
        print(f"  son 14 günde Trendyol'daki sipariş (totalElements): {toplam}")
        print(f"  okunan paket: {sum(durumlar.values())}  |  sayfa: {sayfa}")
        if durumlar:
            print("  durum dağılımı:")
            for d, n in sorted(durumlar.items(), key=lambda x: -x[1]):
                print(f"    {d:<22} {n}")
            print("  ilk örnekler (no / tarih / durum):")
            for no, t, d in ilkler:
                print(f"    {str(no):<18} {t:<20} {d}")
            print()
            print(f"  >>> Otomatik çekme AÇILIRSA bu {sum(durumlar.values())} sipariş")
            print("      içeri gelir; iptal/iade DIŞINDAKİLER için STOK DÜŞÜLÜR.")
        else:
            print("  son 14 günde Trendyol'da sipariş YOK — açmanın stok etkisi olmaz.")
    except Exception as e:
        print(f"  Trendyol sorgusu başarısız: {type(e).__name__}: {str(e)[:200]}")
    print()

    # ── 8. Zamanlayıcı canlı mı? (lider lease + son cron aktivitesi) ──────
    # Bayraklar AÇIK olmasına rağmen _last_orders_sync boş kalıyorsa tick hiç
    # koşmuyor demektir. İki şüpheli: (a) scheduler hiç başlamamış, (b) lider
    # lease'i ölü bir instance tutuyor → _lead sarmalı her turu atlıyor.
    print("=" * 72)
    print("8) Zamanlayıcı canlı mı?")
    print("=" * 72)
    try:
        ld = await db.scheduler_leader.find_one({"_id": "scheduler_leader"}) or {}
        if not ld:
            print("  scheduler_leader kaydı YOK → zamanlayıcı hiç çalışmamış olabilir.")
        else:
            print(f"  lider etiketi : {ld.get('holder_label') or (str(ld.get('holder'))[:8])}")
            print(f"  renewed_at    : {_kisa(ld.get('renewed_at'))}")
            print(f"  expires_at    : {_kisa(ld.get('expires_at'))}")
            try:
                _r = datetime.fromisoformat(str(ld.get("renewed_at")))
                if _r.tzinfo is None:
                    _r = _r.replace(tzinfo=timezone.utc)
                _sn = (simdi - _r).total_seconds()
                print(f"  son yenileme  : {_sn:.0f} sn önce"
                      f"{'   <<< BAYAT: zamanlayıcı KOŞMUYOR' if _sn > 120 else '   (canlı)'}")
            except Exception:
                pass
            try:
                _e = datetime.fromisoformat(str(ld.get("expires_at")))
                if _e.tzinfo is None:
                    _e = _e.replace(tzinfo=timezone.utc)
                if _e > simdi + timedelta(minutes=10):
                    print(f"  !!! expires_at {(_e - simdi).total_seconds()/60:.0f} dk SONRASINDA —")
                    print("      ölü bir instance lease'i tutuyor, tüm lider işleri atlanıyor.")
            except Exception:
                pass
    except Exception as e:
        print(f"  okunamadı: {e}")
    print()
    print("  --- liderlik el değiştirme kaydı (son 5) ---")
    try:
        bos = True
        async for r in db.scheduler_leader_log.find({}, {"_id": 0}).sort("at", -1).limit(5):
            bos = False
            print(f"    {_kisa(r.get('at')):<20} {r.get('from')} → {r.get('to')}")
        if bos:
            print("    (kayıt yok)")
    except Exception as e:
        print(f"    okunamadı: {e}")
    print()
    print("  --- integration_logs: EN YENİ 10 kayıt (her türlü iş) ---")
    try:
        bos = True
        async for r in db.integration_logs.find(
                {}, {"_id": 0, "marketplace": 1, "action": 1, "status": 1,
                     "created_at": 1, "message": 1}).sort("created_at", -1).limit(10):
            bos = False
            print(f"    {_kisa(r.get('created_at')):<20} {str(r.get('marketplace')):<12} "
                  f"{str(r.get('action')):<14} {str(r.get('status')):<8} "
                  f"{str(r.get('message'))[:60]}")
        if bos:
            print("    (kayıt yok)")
    except Exception as e:
        print(f"    okunamadı: {e}")
    print()

    print("TEŞHİS BİTTİ (hiçbir şey yazılmadı).")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
