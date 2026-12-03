#!/usr/bin/env bash
# zamanlayici_teshis.sh — "Zamanlanmış işler neden koşmuyor?" (SALT OKUMA)
#
# NEDEN: server.py içinde start_scheduler() şöyle sarmalı:
#     try: start_scheduler()
#     except Exception as e: logger.warning(f"Scheduler start warning: {e}")
# Yani zamanlayıcı ayağa kalkmazsa uygulama normal açılır, panel çalışır,
# API 200 döner — ama TÜM zamanlanmış işler (sipariş çekme, stok senkronu,
# XML aktarımı, ödenmemiş sipariş süpürme, kargo takibi) sessizce ölür.
# Sebep yalnız servis log'unda tek bir warning satırı olarak görünür.
#
# Bu betik sunucuda hiçbir şey değiştirmez: servis durumu, scheduler log
# satırları, apscheduler kurulumu ve `import scheduler` denemesini basar.
# `import scheduler` iş BAŞLATMAZ (modülde _scheduler = None, start() yok).
#
# Kullanım: ssh sunucu "bash -s '<DEPLOY_PATH>'" < scripts/zamanlayici_teshis.sh
set -u

KOK="${1:-$HOME/apps/meluni}"
PY="${KOK}/shared/venv/bin/python"
SVC="${APP_SERVICE:-meluni}"

echo "### servis durumu (${SVC})"
systemctl is-active "$SVC" 2>&1 || true
systemctl show -p MainPID -p ActiveEnterTimestamp -p NRestarts "$SVC" 2>&1 | head -5 || true
echo

echo "### scheduler / hata log satırları (son 6 saat)"
{
  journalctl -u "$SVC" --since '-6h' --no-pager 2>/dev/null \
    || sudo -n journalctl -u "$SVC" --since '-6h' --no-pager 2>/dev/null \
    || echo '(journalctl okunamadı — yetki yok olabilir)'
} | grep -iE 'scheduler|apscheduler|traceback|error|exception' | tail -40 \
  || echo '(eşleşen satır yok)'
echo

# Cron İŞ ÇIKTILARI ayrı desen: "[cron] ..." satırları yukarıdaki desene
# takılmıyordu (içinde scheduler/error geçmiyor) → bir turun BAŞLAYIP
# bitmediğini göremiyorduk. Tedarikçi/pazaryeri turları burada görünür.
echo "### cron iş çıktıları (son 6 saat)"
{
  journalctl -u "$SVC" --since '-6h' --no-pager 2>/dev/null \
    || sudo -n journalctl -u "$SVC" --since '-6h' --no-pager 2>/dev/null \
    || echo '(journalctl okunamadı)'
} | grep -iE '\[cron\]|tedarik|supplier_xml|stok senkron|Executing job|Job ".*" executed|Running job|maximum number of running instances' \
  | tail -40 || echo '(eşleşen satır yok)'
echo

# HEDEFLİ ARAMA: yukarıdaki iki bölüm `tail` ile kesiliyor ve servisin AÇILIŞ
# satırları (iş kaydı, "scheduler started", "İŞ EKLENEMEDİ") kalabalığa kurban
# gidiyordu → "iş hiç kaydedilmemiş" gibi yanlış sonuca götürdü. Bu bölüm yalnız
# o satırları arar, böylece kesilme olmaz.
echo "### açılış / iş kaydı satırları (hedefli)"
{
  journalctl -u "$SVC" --since '-6h' --no-pager 2>/dev/null \
    || sudo -n journalctl -u "$SVC" --since '-6h' --no-pager 2>/dev/null \
    || echo '(journalctl okunamadı)'
} | grep -iE 'scheduler started|iş kayıtlı|is kayitli|İŞ EKLENEMEDİ|EKLENEMEDI|Scheduler BAŞLATILAMADI|Scheduler start warning|ÇALIŞMIYOR|supplier_xml_stock|supplier_xml_import|tedarik' \
  | tail -30 || echo '(eşleşen satır yok)'
echo

echo "### servis log kuyruğu (son 25 satır, ham)"
{
  journalctl -u "$SVC" --no-pager -n 25 2>/dev/null \
    || sudo -n journalctl -u "$SVC" --no-pager -n 25 2>/dev/null \
    || echo '(journalctl okunamadı)'
} | tail -25 || true
echo

echo "### apscheduler kurulu mu"
"$PY" -c 'import apscheduler; print("apscheduler", apscheduler.__version__)' 2>&1 | tail -5 || true
echo

echo "### import scheduler denemesi (iş BAŞLATMAZ)"
if [ -d "${KOK}/current/backend" ]; then
  cd "${KOK}/current/backend" || exit 0
  "$PY" - <<'PYKOD' 2>&1 | tail -30 || true
import traceback
try:
    import scheduler
    print("import scheduler OK — modul yuklenebiliyor")
    print("AsyncIOScheduler:", scheduler.AsyncIOScheduler)
    print("_scheduler (import aninda):", scheduler._scheduler)
except Exception:
    traceback.print_exc()
PYKOD
else
  echo "(${KOK}/current/backend yok)"
fi
echo

echo "### uygulama log dosyalari"
ls -la "${KOK}/shared/var/log" 2>/dev/null | head -10 || echo '(yok)'
