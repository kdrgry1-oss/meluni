/**
 * =============================================================================
 * MarketplaceHub.jsx — Çok Pazaryerli Yönetim Ekranı
 * =============================================================================
 *
 * AMAÇ:
 *   Ticimax Marketplace v2 panelindeki sol pazaryeri listesi + orta ayar
 *   alanının ayna versiyonu. Admin, desteklenen tüm pazaryerleri arasından
 *   birini seçer, o pazaryerinin:
 *     - API credentials (Supplier ID, Key/Secret, vs.)
 *     - Transfer kuralları (fiyat türü, komisyon, barkod ayarı, sipariş
 *       durum güncellensin mi, iade aktarımı, vb.)
 *     - Otomatik güncelleme periyotları
 *   bilgilerini tek bir ekranda yönetir.
 *
 * BAĞLANTILI BACKEND:
 *   GET  /api/marketplace-hub/marketplaces
 *   GET  /api/marketplace-hub/marketplaces/{key}/schema
 *   GET  /api/marketplace-hub/accounts/{key}
 *   POST /api/marketplace-hub/accounts/{key}
 *
 * NOT: Transfer rules'ın bir kısmı tüm pazaryerlerinde ortaktır; backend
 *      COMMON_TRANSFER_RULES tanımında yönetilir — yeni bir pazaryeri
 *      eklediğinde burada sıfır kod değişikliği olur.
 * =============================================================================
 */
import { useEffect, useMemo, useState } from "react";
import axios from "axios";
import { toast } from "sonner";
import { Link } from "react-router-dom";
import { Save, ExternalLink, Search, Power, Zap, Eye, EyeOff, Cable, SlidersHorizontal } from "lucide-react";
import StockPriceUpdatePanel from "../../components/admin/StockPriceUpdatePanel";

const API = `${process.env.REACT_APP_BACKEND_URL}/api`;

function FieldRenderer({ field, value, onChange }) {
  const [show, setShow] = useState(false);
  if (field.type === "switch") {
    return (
      <label className="flex items-center gap-2 cursor-pointer" data-testid={`mp-field-${field.key}`}>
        <input
          type="checkbox"
          checked={!!value}
          onChange={(e) => onChange(e.target.checked)}
          className="w-4 h-4 accent-stone-800"
        />
        <span className="text-sm text-gray-700">{field.label}</span>
        {field.help && <span className="text-[10px] text-gray-400">({field.help})</span>}
      </label>
    );
  }
  if (field.type === "select") {
    return (
      <div>
        <label className="block text-xs font-semibold text-gray-600 mb-1">
          {field.label} {field.required && <span className="text-[#B0413A]">*</span>}
        </label>
        <select
          value={value ?? field.default ?? ""}
          onChange={(e) => onChange(e.target.value)}
          className="w-full border border-gray-200 rounded-lg px-3 py-2 text-sm bg-white"
          data-testid={`mp-field-${field.key}`}
        >
          <option value="">Seçiniz...</option>
          {(field.options || []).map((o) => (
            <option key={o.value} value={o.value}>{o.label}</option>
          ))}
        </select>
      </div>
    );
  }
  const isPwd = field.type === "password";
  return (
    <div>
      <label className="block text-xs font-semibold text-gray-600 mb-1">
        {field.label} {field.required && <span className="text-[#B0413A]">*</span>}
      </label>
      <div className="relative">
        <input
          type={isPwd && !show ? "password" : field.type === "number" ? "number" : "text"}
          value={value ?? field.default ?? ""}
          onChange={(e) => onChange(field.type === "number" ? (e.target.value === "" ? "" : parseFloat(e.target.value)) : e.target.value)}
          placeholder={field.placeholder || ""}
          className="w-full border border-gray-200 rounded-lg px-3 py-2 text-sm bg-white pr-9"
          data-testid={`mp-field-${field.key}`}
        />
        {isPwd && (
          <button type="button" onClick={() => setShow((s) => !s)}
                  className="absolute right-2 top-1/2 -translate-y-1/2 text-gray-400 hover:text-gray-700" tabIndex={-1}>
            {show ? <EyeOff size={16} /> : <Eye size={16} />}
          </button>
        )}
      </div>
      {field.help && <p className="text-[11px] text-gray-400 mt-1">{field.help}</p>}
    </div>
  );
}

/** Kayıtlı ortam değerini açılır listedeki seçeneğe eşler.
 *  Sunucu tarafı "live/prod/production/canli" eş anlamlılarını kabul ediyor;
 *  eskiden yazılmış kayıtlarda "sandbox" da var. Eşleşmeyen değeri sessizce
 *  "Canlı" göstermek yanlış güven veriyordu. */
function tyModu(m) {
  const v = String(m ?? "prod").trim().toLowerCase();
  if (["prod", "live", "production", "canli", "canlı"].includes(v)) return "prod";
  if (["test", "sandbox", "stage", "staging"].includes(v)) return "test";
  return "?";
}

export default function MarketplaceHub() {
  const [marketplaces, setMarketplaces] = useState([]);
  const [active, setActive] = useState(null);
  const [schema, setSchema] = useState(null);
  const [account, setAccount] = useState(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [search, setSearch] = useState("");
  // Trendyol operatif ayarları (db.settings id=trendyol — push & scheduler BUNU okur)
  const [tyOp, setTyOp] = useState(null);
  const [tyOpSaving, setTyOpSaving] = useState(false);
  const [tyBusy, setTyBusy] = useState("");
  // Hepsiburada operatif (db.settings id=hepsiburada — status + client bunu okur)
  const [hbOp, setHbOp] = useState(null);
  const [hbOpSaving, setHbOpSaving] = useState(false);
  const [hbTesting, setHbTesting] = useState(false);
  const [n11Orders, setN11Orders] = useState([]);
  const [n11Selected, setN11Selected] = useState(new Set());
  const [n11Busy, setN11Busy] = useState("");
  const [n11Result, setN11Result] = useState(null);

  // İlk yükleme: pazaryeri listesi
  useEffect(() => {
    const token = localStorage.getItem("token");
    axios.get(`${API}/marketplace-hub/marketplaces`, { headers: { Authorization: `Bearer ${token}` } })
      .then((res) => {
        const list = res.data?.marketplaces || [];
        setMarketplaces(list);
        if (list.length > 0) setActive(list[0].key);
      })
      .catch(() => toast.error("Pazaryeri listesi alınamadı"))
      .finally(() => setLoading(false));
  }, []);

  // Pazaryeri değişince schema + account'u çek
  useEffect(() => {
    if (!active) return;
    const token = localStorage.getItem("token");
    const h = { headers: { Authorization: `Bearer ${token}` } };
    setAccount(null); setSchema(null);
    Promise.all([
      axios.get(`${API}/marketplace-hub/marketplaces/${active}/schema`, h),
      axios.get(`${API}/marketplace-hub/accounts/${active}`, h),
    ]).then(([sRes, aRes]) => {
      setSchema(sRes.data);
      setAccount(aRes.data);
    }).catch(() => toast.error("Ayarlar yüklenemedi"));
  }, [active]);

  // Trendyol seçiliyse operatif ayarları ayrı store'dan (db.settings) çek
  useEffect(() => {
    if (active !== "trendyol") { setTyOp(null); return; }
    const token = localStorage.getItem("token");
    axios.get(`${API}/integrations/trendyol/settings?t=${Date.now()}`,
      { headers: { Authorization: `Bearer ${token}` } })
      // MOD DEĞERİNİ YÜKLERKEN NORMALLE.
      // Kayıtta "sandbox"/"live" gibi değerler var; açılır listenin seçenekleri
      // "prod"/"test". Eşleşmeyen değer ekranda İLK seçenek ("Canlı") gibi
      // görünüyor ama durumda ham hâliyle duruyordu — Kaydet'e basınca aynı
      // ham değer geri yazılıyor, yani panel "Canlı" derken modu sandbox'ta
      // tutuyordu. Gösterilen ile kaydedilen artık aynı.
      .then((r) => setTyOp({ ...(r.data || {}), mode: tyModu(r.data?.mode) }))
      .catch(() => setTyOp({}));
  }, [active]);

  // Hepsiburada seçiliyse operatif ayarları db.settings'ten çek
  useEffect(() => {
    if (active !== "hepsiburada") { setHbOp(null); return; }
    const token = localStorage.getItem("token");
    axios.get(`${API}/integrations/hepsiburada/settings?t=${Date.now()}`,
      { headers: { Authorization: `Bearer ${token}` } })
      .then((r) => setHbOp(r.data || {}))
      .catch(() => setHbOp({}));
  }, [active]);

  const filtered = useMemo(() => {
    if (!search) return marketplaces;
    const s = search.toLocaleLowerCase("tr");
    return marketplaces.filter((m) => m.name.toLocaleLowerCase("tr").includes(s));
  }, [marketplaces, search]);

  const updateCred = (k, v) => setAccount((p) => ({ ...p, credentials: { ...(p?.credentials || {}), [k]: v } }));
  const updateRule = (k, v) => setAccount((p) => ({ ...p, transfer_rules: { ...(p?.transfer_rules || {}), [k]: v } }));
  const updateSync = (k, v) => setAccount((p) => ({ ...p, auto_sync: { ...(p?.auto_sync || {}), [k]: v } }));

  const save = async () => {
    if (!account) return;
    setSaving(true);
    try {
      const token = localStorage.getItem("token");
      const res = await axios.post(`${API}/marketplace-hub/accounts/${active}`, account,
        { headers: { Authorization: `Bearer ${token}` } });
      toast.success(res.data?.message || "Kaydedildi");
    } catch (err) {
      toast.error("Kayıt başarısız: " + (err.response?.data?.detail || err.message));
    } finally {
      setSaving(false);
    }
  };

  const loadN11Orders = async () => {
    setN11Busy("preview"); setN11Result(null);
    try {
      const token = localStorage.getItem("token");
      const r = await axios.get(`${API}/integrations/n11/orders/preview?page=0&size=100`,
        { headers: { Authorization: `Bearer ${token}` }, timeout: 60000 });
      setN11Orders(r.data?.orders || []);
      setN11Selected(new Set());
      toast.success(`${r.data?.count || 0} N11 paketi bulundu`);
    } catch (err) {
      toast.error("N11 siparişleri alınamadı: " + (err.response?.data?.detail || err.message));
    } finally { setN11Busy(""); }
  };

  const importN11Selected = async () => {
    const chosen = n11Orders.filter((o) => n11Selected.has(String(o.orderNumber || o.orderId || o.id || "")));
    if (!chosen.length) return;
    setN11Busy("import");
    try {
      const token = localStorage.getItem("token");
      const r = await axios.post(`${API}/integrations/n11/orders/import-selected`, { orders: chosen },
        { headers: { Authorization: `Bearer ${token}` }, timeout: 60000 });
      setN11Result(r.data);
      toast.success(`N11 aktarımı tamamlandı: ${r.data?.imported || 0} yeni, ${r.data?.updated || 0} güncellendi`);
      await loadN11Orders();
    } catch (err) {
      toast.error("N11 aktarımı başarısız: " + (err.response?.data?.detail || err.message));
    } finally { setN11Busy(""); }
  };

  // ----- Trendyol operatif: alan güncelle / kaydet / işlem tetikle -----
  const tyUpd = (k, v) => setTyOp((p) => ({ ...(p || {}), [k]: v }));

  const saveTyOp = async () => {
    setTyOpSaving(true);
    try {
      const token = localStorage.getItem("token");
      await axios.post(`${API}/integrations/trendyol/settings`, tyOp,
        { headers: { Authorization: `Bearer ${token}` } });
      toast.success("Trendyol ayarları kaydedildi (push & scheduler bunu kullanır)");
    } catch (err) {
      toast.error("Kayıt başarısız: " + (err.response?.data?.detail || err.message));
    } finally { setTyOpSaving(false); }
  };

  const runTyOp = async (label, url, busyKey) => {
    setTyBusy(busyKey);
    try {
      const token = localStorage.getItem("token");
      const r = await axios.post(`${API}${url}`, null,
        { headers: { Authorization: `Bearer ${token}` } });
      toast.success(r.data?.message || `${label} tamam`);
    } catch (err) {
      toast.error(`${label} hatası: ` + (err.response?.data?.detail || err.message));
    } finally { setTyBusy(""); }
  };

  // ----- Hepsiburada operatif: güncelle / kaydet / test -----
  const hbUpd = (k, v) => setHbOp((p) => ({ ...(p || {}), [k]: v }));

  const saveHbOp = async () => {
    setHbOpSaving(true);
    try {
      const token = localStorage.getItem("token");
      await axios.post(`${API}/integrations/hepsiburada/settings`, hbOp,
        { headers: { Authorization: `Bearer ${token}` } });
      toast.success("Hepsiburada ayarları kaydedildi");
    } catch (err) {
      toast.error("Kayıt başarısız: " + (err.response?.data?.detail || err.message));
    } finally { setHbOpSaving(false); }
  };

  const testHb = async () => {
    setHbTesting(true);
    try {
      const token = localStorage.getItem("token");
      const r = await axios.post(`${API}/integrations/hepsiburada/test-connection`, {},
        { headers: { Authorization: `Bearer ${token}` } });
      if (r.data?.success) toast.success(r.data?.message || "Bağlantı başarılı");
      else toast.error(r.data?.message || "Bağlantı başarısız");
    } catch (err) {
      toast.error("Test başarısız: " + (err.response?.data?.detail || err.message));
    } finally { setHbTesting(false); }
  };

  if (loading) return <div className="py-10 text-center text-sm text-gray-500">Yükleniyor…</div>;

  return (
    <div data-testid="marketplace-hub-page">
      {/* Başlık */}
      <div className="flex items-center justify-between mb-6">
        <div>
          <h1 className="text-2xl font-bold">Pazaryerleri Yönetimi</h1>
          <p className="text-sm text-gray-500 mt-1">
            Tüm e-ticaret pazaryerlerinin API bilgileri, aktarım kuralları ve otomatik senkron ayarları tek merkezden.
          </p>
        </div>
        <button
          onClick={save}
          disabled={saving || !account}
          className="flex items-center gap-1 bg-black text-white px-4 py-2 rounded-lg text-sm hover:bg-gray-800 disabled:opacity-50"
          data-testid="marketplace-save-btn"
        >
          <Save size={14} />
          {saving ? "Kaydediliyor..." : "Kaydet"}
        </button>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-12 gap-6">
        {/* SOL: PAZARYERİ LİSTESİ */}
        <div className="lg:col-span-3 bg-white border rounded-xl overflow-hidden">
          <div className="p-3 border-b bg-gray-50">
            <div className="relative">
              <Search size={14} className="absolute left-3 top-1/2 -translate-y-1/2 text-gray-400" />
              <input
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="Ara..."
                className="w-full border border-gray-200 rounded-lg pl-8 pr-3 py-1.5 text-sm outline-none"
                data-testid="marketplace-search-input"
              />
            </div>
          </div>
          <div className="max-h-[720px] overflow-y-auto">
            {filtered.map((m) => {
              const isActive = m.key === active;
              return (
                <button
                  key={m.key}
                  onClick={() => setActive(m.key)}
                  className={`w-full flex items-center gap-3 px-4 py-3 text-left border-b transition-colors ${
                    isActive ? "bg-stone-100 border-l-4 border-l-stone-900" : "hover:bg-stone-50"
                  }`}
                  data-testid={`marketplace-row-${m.key}`}
                >
                  <div
                    className="w-8 h-8 rounded-full flex items-center justify-center text-white text-[10px] font-black shrink-0"
                    style={{ backgroundColor: m.color || "#333" }}
                  >
                    {m.name.slice(0, 2).toUpperCase()}
                  </div>
                  <div className="flex-1 min-w-0">
                    <div className="font-semibold text-sm text-gray-900 truncate">{m.name}</div>
                    <div className="text-[11px] text-gray-500 truncate">{(m.features || []).length} özellik</div>
                  </div>
                </button>
              );
            })}
          </div>
        </div>

        {/* SAĞ: AKTIF PAZARYERİ AYARLARI */}
        <div className="lg:col-span-9">
          {!schema || !account ? (
            <div className="bg-white border rounded-xl p-10 text-center text-sm text-gray-400">
              Soldan bir pazaryeri seçin.
            </div>
          ) : (
            <>
              {/* Header kart */}
              <div className="bg-white border rounded-xl p-5 mb-4">
                <div className="flex items-start justify-between">
                  <div>
                    <div className="flex items-center gap-3">
                      <div
                        className="w-10 h-10 rounded-full flex items-center justify-center text-white text-xs font-black"
                        style={{ backgroundColor: schema.color || "#333" }}
                      >
                        {schema.name.slice(0, 2).toUpperCase()}
                      </div>
                      <div>
                        <h2 className="text-xl font-bold">{schema.name}</h2>
                        <p className="text-xs text-gray-500">{schema.description}</p>
                      </div>
                    </div>
                    <div className="flex flex-wrap gap-1 mt-3">
                      {(schema.features || []).map((f) => (
                        <span key={f} className="text-[10px] bg-gray-100 text-gray-700 px-2 py-0.5 rounded-full font-medium">
                          {f}
                        </span>
                      ))}
                    </div>
                  </div>
                  <div className="flex flex-col items-end gap-2">
                    {schema.website && (
                      <a href={schema.website} target="_blank" rel="noopener noreferrer"
                         className="text-xs text-gray-500 hover:text-black flex items-center gap-1">
                        {schema.website.replace(/^https?:\/\//, "").split("/")[0]} <ExternalLink size={12} />
                      </a>
                    )}
                    <label className="flex items-center gap-2 cursor-pointer" data-testid="mp-enabled-switch">
                      <input
                        type="checkbox"
                        checked={!!account.enabled}
                        onChange={(e) => setAccount((p) => ({ ...p, enabled: e.target.checked }))}
                        className="w-4 h-4 accent-green-600"
                      />
                      <span className={`text-sm font-semibold ${account.enabled ? "text-[#3F7A52]" : "text-gray-400"}`}>
                        <Power size={12} className="inline mr-1" />
                        {account.enabled ? "Aktif" : "Pasif"}
                      </span>
                    </label>
                  </div>
                </div>
                {/* Quick Links: Detaylı sayfalar */}
                <div className="mt-4 pt-4 border-t flex flex-wrap gap-2">
                  {!["trendyol", "hepsiburada"].includes(active) && (
                  <Link
                    to={active.startsWith("amazon") ? "/admin/amazon?tab=mapping" : "/admin/entegrasyonlar"}
                    data-testid="quick-link-integrations"
                    className="inline-flex items-center gap-1.5 text-xs bg-gray-100 hover:bg-gray-200 text-gray-800 px-3 py-1.5 rounded-lg font-medium"
                  >
                    <Cable size={13} /> Aktarım İşlemleri (Ürün Gönder / Sipariş Al)
                  </Link>
                  )}
                  <Link
                    to="/admin/urunler?aktar=barkod"
                    data-testid="quick-link-barcode-push"
                    className="inline-flex items-center gap-1.5 text-xs bg-gray-100 hover:bg-gray-200 text-gray-800 px-3 py-1.5 rounded-lg font-medium"
                  >
                    <Zap size={13} /> Barkod / Stok Kodu ile Aktar
                  </Link>
                  <Link
                    to="/admin/marka-eslestir"
                    data-testid="quick-link-brand-map"
                    className="inline-flex items-center gap-1.5 text-xs bg-gray-100 hover:bg-gray-200 text-gray-800 px-3 py-1.5 rounded-lg font-medium"
                  >
                    <SlidersHorizontal size={13} /> Marka Eşleştirme
                  </Link>
                  <Link
                    to={active.startsWith("amazon") ? "/admin/amazon?tab=mapping" : "/admin/kategori-eslestir"}
                    data-testid="quick-link-category-map"
                    className="inline-flex items-center gap-1.5 text-xs bg-gray-100 hover:bg-gray-200 text-gray-800 px-3 py-1.5 rounded-lg font-medium"
                  >
                    <SlidersHorizontal size={13} /> Kategori Eşleştirme
                  </Link>
                  <Link
                    to={`/admin/entegrasyon-loglari?marketplace=${active}`}
                    data-testid="quick-link-logs"
                    className="inline-flex items-center gap-1.5 text-xs bg-gray-100 hover:bg-gray-200 text-gray-800 px-3 py-1.5 rounded-lg font-medium"
                  >
                    <ExternalLink size={13} /> Bu Pazaryerinin Logları
                  </Link>
                </div>
              </div>

              {active === "n11" && (
                <div className="bg-white border rounded-xl p-5 mb-4">
                  <div className="flex items-center justify-between gap-3">
                    <div>
                      <h3 className="text-sm font-black text-gray-900">N11 Sipariş Aktarımı</h3>
                      <p className="text-xs text-gray-500 mt-1">Siparişleri önce önizle; yalnızca seçtiklerin Meluni siparişlerine eklenir.</p>
                    </div>
                    <div className="flex gap-2">
                      <button onClick={loadN11Orders} disabled={!!n11Busy || !account?.enabled}
                        className="border rounded-lg px-3 py-2 text-xs font-semibold disabled:opacity-50"
                        data-testid="n11-orders-preview">
                        {n11Busy === "preview" ? "Yükleniyor..." : "N11 Siparişlerini Getir"}
                      </button>
                      <button onClick={importN11Selected} disabled={!!n11Busy || n11Selected.size === 0}
                        className="bg-stone-900 text-white rounded-lg px-3 py-2 text-xs font-semibold disabled:opacity-50"
                        data-testid="n11-orders-import">
                        {n11Busy === "import" ? "Aktarılıyor..." : `Seçilileri Aktar (${n11Selected.size})`}
                      </button>
                    </div>
                  </div>
                  {!account?.enabled && <p className="text-xs text-amber-700 mt-3">Önce N11 hesabını etkinleştirip kaydet.</p>}
                  {n11Result && <p className="text-xs mt-3">Son aktarım: {n11Result.imported || 0} yeni, {n11Result.updated || 0} güncellendi, {(n11Result.errors || []).length} hata.</p>}
                  {n11Orders.length > 0 && (
                    <div className="mt-4 max-h-80 overflow-auto border rounded-lg divide-y">
                      <div className="flex items-center justify-between px-3 py-2 bg-gray-50 text-xs">
                        <span>{n11Orders.length} paket listelendi</span>
                        <button className="underline" onClick={() => setN11Selected(n11Selected.size === n11Orders.length ? new Set() : new Set(n11Orders.map(o => String(o.orderNumber || o.orderId || o.id || ""))))}>
                          {n11Selected.size === n11Orders.length ? "Seçimi kaldır" : "Tümünü seç"}
                        </button>
                      </div>
                      {n11Orders.map((o, i) => {
                        const id = String(o.orderNumber || o.orderId || o.id || "");
                        const lines = o.lines || o.orderItems || o.items || [];
                        const title = lines.map(x => x.productName || x.title || x.productTitle || "Ürün").slice(0, 2).join(", ");
                        const amount = o.totalPrice ?? o.totalAmount ?? o.grossAmount ?? "";
                        return <label key={id || i} className="flex items-start gap-3 px-3 py-2 text-xs hover:bg-gray-50">
                          <input type="checkbox" checked={n11Selected.has(id)} onChange={(e) => setN11Selected(prev => {
                            const next = new Set(prev); e.target.checked ? next.add(id) : next.delete(id); return next;
                          })} />
                          <span className="font-mono">{id || "Numarasız"}</span>
                          <span className="flex-1 truncate">{title}</span>
                          <span>{amount !== "" ? `₺${amount}` : ""}</span>
                          <span className="text-gray-500">{o.status || o.shipmentPackageStatus || ""}</span>
                        </label>;
                      })}
                    </div>
                  )}
                </div>
              )}

              {/* STOK / FİYAT GÜNCELLE — hub içinde doğrudan (Faz T2: barkod/stok kodu ile hedefli) */}
              <StockPriceUpdatePanel
                marketplace={active}
                auth={{ headers: { Authorization: `Bearer ${localStorage.getItem("token")}` } }}
              />

              {/* ===== TRENDYOL OPERATİF AYARLAR (db.settings — push & scheduler bunu okur) ===== */}
              {active === "trendyol" && (
                <div className="bg-white border rounded-xl p-5 mb-4">
                  <div className="flex items-center justify-between mb-1">
                    <h3 className="text-sm font-black text-gray-900 uppercase tracking-wider">
                      Trendyol API & Varsayılanları
                    </h3>
                    <button
                      onClick={saveTyOp}
                      disabled={tyOpSaving || !tyOp}
                      className="flex items-center gap-1 bg-stone-900 text-white px-3 py-1.5 rounded-lg text-xs hover:bg-stone-800 disabled:opacity-50"
                      data-testid="ty-op-save"
                    >
                      <Save size={13} /> {tyOpSaving ? "Kaydediliyor..." : "Kaydet"}
                    </button>
                  </div>
                  <p className="text-[11px] text-stone-500 mb-4">
                    Ürün gönderimi ve otomatik senkron <strong>bu</strong> bilgileri kullanır. (Operatif kaynak)
                  </p>
                  {!tyOp ? (
                    <div className="text-sm text-gray-400 py-4">Yükleniyor…</div>
                  ) : (
                    <>
                      <div className="grid md:grid-cols-2 gap-4">
                        <div>
                          <label className="block text-xs font-semibold text-gray-600 mb-1">
                            Tedarikçi No (Supplier ID) <span className="text-[#B0413A]">*</span>
                          </label>
                          <input value={tyOp.supplier_id ?? ""} onChange={(e) => tyUpd("supplier_id", e.target.value)}
                                 placeholder="157840"
                                 className="w-full border border-gray-200 rounded-lg px-3 py-2 text-sm" data-testid="ty-op-supplier" />
                        </div>
                        <div>
                          <label className="block text-xs font-semibold text-gray-600 mb-1">Ortam</label>
                          {/* KAYITLI DEĞERİ DOĞRU GÖSTER.
                              Listede yalnız "prod" ve "test" vardı; kayıtlı değer
                              "sandbox" olduğunda hiçbiriyle eşleşmiyor ve tarayıcı
                              İLK seçeneği ("Canlı") gösteriyordu. Ekran Canlı derken
                              istekler TEST ağ geçidine gidiyordu — teşhisi saatlerce
                              yanlış yere çektirdi. Eş anlamlılar eşleniyor, tanınmayan
                              değer olduğu gibi gösteriliyor. */}
                          <select value={tyModu(tyOp.mode)} onChange={(e) => tyUpd("mode", e.target.value)}
                                  className="w-full border border-gray-200 rounded-lg px-3 py-2 text-sm bg-white" data-testid="ty-op-mode">
                            <option value="prod">Canlı</option>
                            <option value="test">Test</option>
                            {tyModu(tyOp.mode) === "?" && (
                              <option value="?">bilinmeyen: {String(tyOp.mode)}</option>
                            )}
                          </select>
                          {/* ENTEGRASYON AKTİF — bu kutu HİÇ YOKTU. Form durumu
                              is_active'i taşımadığı için her kaydetmede sunucuya
                              false gidiyor, entegrasyon sessizce kapanıyordu:
                              ürün gönderimi 400 ("yapılandırılmamış") dönüyor,
                              kategori özellikleri canlı çekilemiyor, kayıt bile
                              düşmüyordu. Karttaki "Aktif" rozeti anahtarların
                              doluluğuna bakıyor, bu bayrağa değil. */}
                          <label className="flex items-center gap-2 mt-3 cursor-pointer">
                            <input type="checkbox" checked={!!tyOp.is_active}
                                   onChange={(e) => tyUpd("is_active", e.target.checked)}
                                   data-testid="ty-op-active" />
                            <span className={`text-sm font-semibold ${tyOp.is_active ? "text-[#3F7A52]" : "text-gray-400"}`}>
                              Entegrasyon Aktif
                            </span>
                          </label>
                          {!tyOp.is_active && (
                            <p className="text-[11px] text-[#B0413A] mt-1">
                              Kapalıyken ürün gönderimi ve kategori özelliklerinin
                              canlı çekilmesi çalışmaz.
                            </p>
                          )}
                          {tyModu(tyOp.mode) === "test" && (
                            <p className="text-[11px] text-amber-700 mt-1">
                              İstekler Trendyol <b>test</b> ağ geçidine gider. Canlı
                              mağaza anahtarıyla çalışıyorsanız "Canlı" seçin.
                            </p>
                          )}
                        </div>
                        <div>
                          <label className="block text-xs font-semibold text-gray-600 mb-1">
                            API Key <span className="text-[#B0413A]">*</span>
                          </label>
                          <input value={tyOp.api_key ?? ""} onChange={(e) => tyUpd("api_key", e.target.value)}
                                 className="w-full border border-gray-200 rounded-lg px-3 py-2 text-sm" data-testid="ty-op-key" />
                        </div>
                        <div>
                          <label className="block text-xs font-semibold text-gray-600 mb-1">
                            API Secret <span className="text-[#B0413A]">*</span>
                          </label>
                          <input type="password" value={tyOp.api_secret ?? ""} onChange={(e) => tyUpd("api_secret", e.target.value)}
                                 className="w-full border border-gray-200 rounded-lg px-3 py-2 text-sm" data-testid="ty-op-secret" />
                        </div>
                      </div>
                      <div className="mt-4 pt-4 border-t">
                        <p className="text-xs font-semibold text-stone-600 mb-3">Gönderim Varsayılanları</p>
                        <div className="grid md:grid-cols-3 gap-4">
                          <div>
                            <label className="block text-xs font-semibold text-gray-600 mb-1">Varsayılan Marka ID</label>
                            <input value={tyOp.default_brand_id ?? ""} onChange={(e) => tyUpd("default_brand_id", e.target.value)}
                                   className="w-full border border-gray-200 rounded-lg px-3 py-2 text-sm" />
                          </div>
                          <div>
                            <label className="block text-xs font-semibold text-gray-600 mb-1">Varsayılan Kargo Firma ID</label>
                            <input value={tyOp.default_cargo_company_id ?? ""} onChange={(e) => tyUpd("default_cargo_company_id", e.target.value)}
                                   className="w-full border border-gray-200 rounded-lg px-3 py-2 text-sm" />
                          </div>
                          <div>
                            <label className="block text-xs font-semibold text-gray-600 mb-1">Varsayılan KDV (%)</label>
                            <input type="number" value={tyOp.default_vat_rate ?? ""}
                                   onChange={(e) => tyUpd("default_vat_rate", e.target.value === "" ? "" : parseFloat(e.target.value))}
                                   className="w-full border border-gray-200 rounded-lg px-3 py-2 text-sm" />
                          </div>
                        </div>
                      </div>
                    </>
                  )}
                </div>
              )}

              {/* ===== TRENDYOL İŞLEMLERİ ===== */}
              {active === "trendyol" && (
                <div className="bg-white border rounded-xl p-5 mb-4">
                  <h3 className="text-sm font-black text-gray-900 uppercase tracking-wider mb-1">İşlemler</h3>
                  <p className="text-[11px] text-stone-500 mb-4">Manuel tetikleme. (Fiyat/stok için üstteki panel)</p>
                  <div className="flex flex-wrap gap-2">
                    {[
                      { label: "Ürün Gönder", url: "/integrations/trendyol/products/sync", key: "push" },
                      { label: "Sipariş Al", url: "/integrations/trendyol/orders/import", key: "orders" },
                      { label: "Kategori İndir", url: "/integrations/trendyol/categories/sync", key: "cats" },
                      { label: "Marka İndir", url: "/integrations/trendyol/brands/sync", key: "brands" },
                    ].map((op) => (
                      <button
                        key={op.key}
                        onClick={() => runTyOp(op.label, op.url, op.key)}
                        disabled={!!tyBusy}
                        className="inline-flex items-center gap-1.5 text-xs border border-stone-300 hover:bg-stone-100 text-stone-800 px-3 py-2 rounded-lg font-medium disabled:opacity-50"
                        data-testid={`ty-op-${op.key}`}
                      >
                        <Cable size={13} /> {tyBusy === op.key ? "Çalışıyor..." : op.label}
                      </button>
                    ))}
                  </div>
                </div>
              )}

              {/* ===== HEPSİBURADA OPERATİF AYARLAR (db.settings — status & client bunu okur) ===== */}
              {active === "hepsiburada" && (
                <div className="bg-white border rounded-xl p-5 mb-4">
                  <div className="flex items-center justify-between mb-1">
                    <h3 className="text-sm font-black text-gray-900 uppercase tracking-wider">
                      Hepsiburada API Ayarları
                    </h3>
                    <div className="flex gap-2">
                      <button onClick={testHb} disabled={hbTesting || !hbOp}
                        className="flex items-center gap-1 border border-stone-300 hover:bg-stone-100 text-stone-800 px-3 py-1.5 rounded-lg text-xs disabled:opacity-50"
                        data-testid="hb-op-test">
                        <Cable size={13} /> {hbTesting ? "Test ediliyor..." : "Bağlantı Test Et"}
                      </button>
                      <button onClick={saveHbOp} disabled={hbOpSaving || !hbOp}
                        className="flex items-center gap-1 bg-stone-900 text-white px-3 py-1.5 rounded-lg text-xs hover:bg-stone-800 disabled:opacity-50"
                        data-testid="hb-op-save">
                        <Save size={13} /> {hbOpSaving ? "Kaydediliyor..." : "Kaydet"}
                      </button>
                    </div>
                  </div>
                  <p className="text-[11px] text-stone-500 mb-4">
                    Sipariş/ürün işlemleri ve durum rozeti <strong>bu</strong> bilgileri kullanır. (Operatif kaynak)
                  </p>
                  {!hbOp ? (
                    <div className="text-sm text-gray-400 py-4">Yükleniyor…</div>
                  ) : (
                    <>
                      <div className="grid md:grid-cols-2 gap-4">
                        <div>
                          <label className="block text-xs font-semibold text-gray-600 mb-1">
                            Merchant ID <span className="text-[#B0413A]">*</span>
                          </label>
                          <input value={hbOp.merchant_id ?? ""} onChange={(e) => hbUpd("merchant_id", e.target.value)}
                                 placeholder="e88383f6-478d-..."
                                 className="w-full border border-gray-200 rounded-lg px-3 py-2 text-sm" data-testid="hb-op-merchant" />
                        </div>
                        <div>
                          <label className="block text-xs font-semibold text-gray-600 mb-1">Ortam</label>
                          <select value={hbOp.mode ?? "production"} onChange={(e) => hbUpd("mode", e.target.value)}
                                  className="w-full border border-gray-200 rounded-lg px-3 py-2 text-sm bg-white" data-testid="hb-op-mode">
                            <option value="production">Production (Canlı)</option>
                            <option value="sandbox">Sandbox (SIT Test)</option>
                          </select>
                          {(hbOp.mode ?? "production") === "sandbox" && (
                            <p className="mt-1 text-[11px] text-red-600 font-semibold">
                              ⚠️ Sandbox seçili — ürün/stok/fiyat gönderimleri TEST ortamına gider, gerçek mağazada görünmez.
                            </p>
                          )}
                        </div>
                        <div>
                          <label className="block text-xs font-semibold text-gray-600 mb-1">
                            Secret Key <span className="text-[#B0413A]">*</span>
                          </label>
                          <input type="password" value={hbOp.secret_key ?? ""} onChange={(e) => hbUpd("secret_key", e.target.value)}
                                 placeholder={hbOp.secret_key === "********" ? "********" : "Hepsiburada API parolası"}
                                 className="w-full border border-gray-200 rounded-lg px-3 py-2 text-sm" data-testid="hb-op-secret" />
                        </div>
                        <div>
                          <label className="block text-xs font-semibold text-gray-600 mb-1">
                            Developer Username <span className="text-[#B0413A]">*</span>
                          </label>
                          <input value={hbOp.dev_username ?? ""} onChange={(e) => hbUpd("dev_username", e.target.value)}
                                 placeholder="ceyjewelry_dev"
                                 className="w-full border border-gray-200 rounded-lg px-3 py-2 text-sm" data-testid="hb-op-dev" />
                        </div>
                      </div>
                      <div className="mt-4 pt-4 border-t flex items-center gap-6">
                        <label className="flex items-center gap-2 cursor-pointer" data-testid="hb-op-active">
                          <input type="checkbox" checked={!!hbOp.is_active}
                                 onChange={(e) => hbUpd("is_active", e.target.checked)}
                                 className="w-4 h-4 accent-green-600" />
                          <span className={`text-sm font-semibold ${hbOp.is_active ? "text-[#3F7A52]" : "text-gray-400"}`}>
                            Entegrasyon Aktif
                          </span>
                        </label>
                      </div>
                    </>
                  )}
                </div>
              )}

              {/* API CREDENTIALS — operatif store'lu pazaryerlerinde gizli (operatif ayarlar yukarıda) */}
              {!["trendyol", "hepsiburada"].includes(active) && (
              <div className="bg-white border rounded-xl p-5 mb-4">
                <h3 className="text-sm font-black text-gray-900 uppercase tracking-wider mb-4">
                  {schema.name} API Bilgileriniz
                </h3>
                <div className="grid md:grid-cols-2 gap-4">
                  {(schema.credential_fields || []).map((f) => (
                    <FieldRenderer
                      key={f.key}
                      field={f}
                      value={account.credentials?.[f.key]}
                      onChange={(v) => updateCred(f.key, v)}
                    />
                  ))}
                </div>
              </div>
              )}

              {/* TRANSFER RULES — yalnız tanımlı alan varsa */}
              {(schema.transfer_rule_fields || []).length > 0 && (
              <div className="bg-white border rounded-xl p-5 mb-4">
                <h3 className="text-sm font-black text-gray-900 uppercase tracking-wider mb-4">
                  Aktarım Kuralları
                </h3>
                <div className="grid md:grid-cols-2 gap-4">
                  {(schema.transfer_rule_fields || []).map((f) => (
                    <FieldRenderer
                      key={f.key}
                      field={f}
                      value={account.transfer_rules?.[f.key]}
                      onChange={(v) => updateRule(f.key, v)}
                    />
                  ))}
                </div>
              </div>
              )}

              {/* AUTO-SYNC */}
              <div className="bg-white border rounded-xl p-5">
                <h3 className="text-sm font-black text-gray-900 uppercase tracking-wider mb-4 flex items-center gap-2">
                  <Zap size={14} /> Otomatik Güncelleme
                </h3>
                <div className="grid md:grid-cols-2 gap-6">
                  <div className="border rounded-lg p-4">
                    <label className="flex items-center gap-2 cursor-pointer mb-3" data-testid="auto-products-switch">
                      <input
                        type="checkbox"
                        checked={!!account.auto_sync?.products_enabled}
                        onChange={(e) => updateSync("products_enabled", e.target.checked)}
                        className="w-4 h-4 accent-stone-800"
                      />
                      <span className="font-semibold text-sm">Ürünler Otomatik Güncellensin</span>
                    </label>
                    <label className="block text-xs text-gray-600 mb-1">Periyot (dakika)</label>
                    <input
                      type="number"
                      value={account.auto_sync?.products_interval_min ?? 3}
                      onChange={(e) => updateSync("products_interval_min", parseInt(e.target.value) || 3)}
                      className="w-full border border-gray-200 rounded-lg px-3 py-2 text-sm"
                      data-testid="auto-products-interval"
                    />
                    <p className="text-[11px] text-gray-400 mt-2">
                      Pazaryerine fiyat/stok güncellemesi bu sıklıkla gönderilir.
                    </p>
                  </div>
                  <div className="border rounded-lg p-4">
                    <label className="flex items-center gap-2 cursor-pointer mb-3" data-testid="auto-orders-switch">
                      <input
                        type="checkbox"
                        checked={!!account.auto_sync?.orders_enabled}
                        onChange={(e) => updateSync("orders_enabled", e.target.checked)}
                        className="w-4 h-4 accent-stone-800"
                      />
                      <span className="font-semibold text-sm">Siparişler Otomatik Çekilsin</span>
                    </label>
                    <div className="grid grid-cols-2 gap-2">
                      <div>
                        <label className="block text-xs text-gray-600 mb-1">Periyot (dk)</label>
                        <input
                          type="number"
                          value={account.auto_sync?.orders_interval_min ?? 5}
                          onChange={(e) => updateSync("orders_interval_min", parseInt(e.target.value) || 5)}
                          className="w-full border border-gray-200 rounded-lg px-3 py-2 text-sm"
                          data-testid="auto-orders-interval"
                        />
                      </div>
                      <div>
                        <label className="block text-xs text-gray-600 mb-1">Geriye Dönük (saat)</label>
                        <input
                          type="number"
                          value={account.auto_sync?.orders_lookback_hours ?? 100}
                          onChange={(e) => updateSync("orders_lookback_hours", parseInt(e.target.value) || 100)}
                          className="w-full border border-gray-200 rounded-lg px-3 py-2 text-sm"
                        />
                      </div>
                    </div>
                    <p className="text-[11px] text-gray-400 mt-2">
                      Pazaryerinden siparişler bu sıklıkla alınır, son N saatlik.
                    </p>
                  </div>
                </div>
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
