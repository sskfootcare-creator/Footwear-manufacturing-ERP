import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { http } from "../lib/api";
import {
  PageHeader,
  Card,
  BtnPrimary,
  BtnSecondary,
  Input,
  Badge,
} from "../components/ui-kit";
import {
  Upload,
  FileSpreadsheet,
  Sparkles,
  Download,
  Settings,
  Trash2,
  CheckCircle2,
  AlertTriangle,
  Search,
  RefreshCw,
  X,
  Lock,
  Layers,
} from "lucide-react";

const COMMON_COLORS = ["Black", "Beige", "White", "Brown", "Tan", "Gold", "Maroon", "Pink", "Blue", "Grey"];
const STANDARD_UK_SIZES = ["3", "4", "5", "6", "7", "8", "9", "10"];

const PORTAL_COLORS = {
  nykaa: "bg-pink-100 text-pink-800 border-pink-200",
  myntra: "bg-orange-100 text-orange-800 border-orange-200",
  flipkart: "bg-blue-100 text-blue-800 border-blue-200",
  ajio: "bg-slate-200 text-slate-800 border-slate-300",
  other: "bg-emerald-100 text-emerald-800 border-emerald-200",
};

function DefaultsDrawer({ open, onClose, defaults, onSave }) {
  const [form, setForm] = useState(defaults || {});
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setForm(defaults || {});
  }, [defaults, open]);

  if (!open) return null;

  const setField = (k, v) => setForm((prev) => ({ ...prev, [k]: v }));

  async function handleSave() {
    setSaving(true);
    try {
      await onSave(form);
      onClose();
    } finally {
      setSaving(false);
    }
  }

  const fields = [
    ["brand_name", "Brand Name"],
    ["gender", "Default Gender (Women/Men/Unisex)"],
    ["age_group", "Age Group"],
    ["country_of_origin", "Country of Origin"],
    ["manufacturer_name", "Manufacturer Name"],
    ["manufacturer_address", "Manufacturer Address"],
    ["hsn_code", "HSN Code"],
    ["ships_in_days", "Ships In Days"],
    ["multipack_set", "Multipack Set"],
    ["net_qty", "Net Qty"],
    ["pack_contains", "Pack Contains"],
    ["occasion", "Occasion"],
    ["season", "Season"],
    ["closure", "Default Closure"],
    ["toe_shape", "Default Toe Shape"],
    ["bis_status", "BIS Status"],
    ["bis_certificate_no", "BIS Certificate No"],
    ["warranty", "Warranty"],
    ["responsibility_criteria", "Responsibility Criteria"],
    ["default_mrp", "Fallback MRP (if style has no costing)"],
    ["mrp_markup_pct", "MRP Markup % over Cost"],
    ["care_instruction", "Care Instruction"],
    ["disclaimer", "Disclaimer"],
  ];

  return (
    <div className="fixed inset-0 z-50 bg-slate-900/40 flex justify-end">
      <div className="w-full max-w-xl bg-white h-full shadow-2xl flex flex-col">
        <div className="px-5 py-4 border-b border-slate-200 flex items-center justify-between">
          <div>
            <h2 className="text-base font-bold text-slate-900">Company Catalogue Defaults</h2>
            <p className="text-xs text-slate-500">
              Saved defaults auto-populate brand, manufacturer, tax, compliance, and policy columns across every portal.
            </p>
          </div>
          <button onClick={onClose} className="p-1.5 rounded hover:bg-slate-100 text-slate-500">
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="flex-1 overflow-y-auto p-5 grid grid-cols-1 sm:grid-cols-2 gap-3.5">
          {fields.map(([key, label]) => (
            <div key={key} className={key === "manufacturer_address" || key === "care_instruction" || key === "disclaimer" ? "sm:col-span-2" : ""}>
              <label className="block text-[11px] font-semibold uppercase tracking-wide text-slate-600 mb-1">
                {label}
              </label>
              <Input
                value={form[key] ?? ""}
                onChange={(e) => setField(key, e.target.value)}
                placeholder={label}
              />
            </div>
          ))}
        </div>

        <div className="px-5 py-3 border-t border-slate-200 flex items-center justify-end gap-2 bg-slate-50">
          <BtnSecondary onClick={onClose}>Cancel</BtnSecondary>
          <BtnPrimary onClick={handleSave} disabled={saving}>
            {saving ? "Saving..." : "Save Defaults"}
          </BtnPrimary>
        </div>
      </div>
    </div>
  );
}

export default function CatalogueGenerator() {
  const fileInputRef = useRef(null);

  const [templates, setTemplates] = useState([]);
  const [selectedTemplateId, setSelectedTemplateId] = useState("");
  const [uploading, setUploading] = useState(false);

  const [styles, setStyles] = useState([]);
  const [styleSearch, setStyleSearch] = useState("");
  // Map of styleId -> { selected: bool, colors: string[], customColor: "", sizes: string[], mrpOverride: "" }
  const [styleConfigs, setStyleConfigs] = useState({});

  const [defaults, setDefaults] = useState({});
  const [defaultsOpen, setDefaultsOpen] = useState(false);
  const [useAi, setUseAi] = useState(false);

  const [generating, setGenerating] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [preview, setPreview] = useState(null); // { columns, rows, cell_sources, mandatory_columns, missing_mandatory_cells, ... }
  const [colFilter, setColFilter] = useState("all"); // "all" | "mandatory" | "missing"

  const [banner, setBanner] = useState(null); // { type: "ok" | "err", text: string }

  const showMsg = (type, text) => setBanner({ type, text });

  const loadInitial = useCallback(async () => {
    try {
      const [tplRes, styRes, defRes] = await Promise.all([
        http.get("/catalogue/templates"),
        http.get("/styles"),
        http.get("/catalogue/defaults"),
      ]);
      const tplList = tplRes.data?.templates || [];
      setTemplates(tplList);
      if (tplList.length && !selectedTemplateId) {
        setSelectedTemplateId(tplList[0].id);
      }
      const styList = Array.isArray(styRes.data) ? styRes.data : styRes.data?.styles || [];
      setStyles(styList);
      setDefaults(defRes.data?.defaults || {});
    } catch (err) {
      showMsg("err", err?.response?.data?.detail || "Failed loading templates or styles.");
    }
  }, [selectedTemplateId]);

  useEffect(() => {
    loadInitial();
  }, [loadInitial]);

  const selectedTemplate = useMemo(
    () => templates.find((t) => t.id === selectedTemplateId) || null,
    [templates, selectedTemplateId]
  );

  const selectedStylesList = useMemo(
    () => styles.filter((s) => styleConfigs[s.id || s._id]?.selected),
    [styles, styleConfigs]
  );

  const filteredStyles = useMemo(() => {
    const q = styleSearch.trim().toLowerCase();
    if (!q) return styles;
    return styles.filter((s) =>
      `${s.code || ""} ${s.name || ""} ${s.category || ""}`.toLowerCase().includes(q)
    );
  }, [styles, styleSearch]);

  async function handleFileUpload(e) {
    const file = e.target.files?.[0];
    if (!file) return;
    setUploading(true);
    setBanner(null);
    try {
      const fd = new FormData();
      fd.append("file", file);
      const res = await http.post("/catalogue/inspect", fd, {
        headers: { "Content-Type": "multipart/form-data" },
      });
      const tpl = res.data;
      setTemplates((prev) => [tpl, ...prev.filter((p) => p.id !== tpl.id)]);
      setSelectedTemplateId(tpl.id);
      setPreview(null);
      showMsg(
        "ok",
        `Uploaded "${tpl.filename}" — detected ${tpl.portal.toUpperCase()} template (${tpl.columns?.length || 0} columns, ${tpl.mandatory_count || 0} mandatory, ${tpl.dropdown_count || 0} Excel dropdown lists). Original structure preserved.`
      );
    } catch (err) {
      showMsg("err", err?.response?.data?.detail || "Failed to inspect uploaded catalogue file.");
    } finally {
      setUploading(false);
      if (fileInputRef.current) fileInputRef.current.value = "";
    }
  }

  async function handleDeleteTemplate(id, evt) {
    evt.stopPropagation();
    try {
      await http.delete(`/catalogue/templates/${id}`);
      setTemplates((prev) => prev.filter((t) => t.id !== id));
      if (selectedTemplateId === id) {
        setSelectedTemplateId("");
        setPreview(null);
      }
      showMsg("ok", "Removed template.");
    } catch (err) {
      showMsg("err", err?.response?.data?.detail || "Could not remove template.");
    }
  }

  function toggleStyle(style) {
    const sid = style.id || style._id;
    setStyleConfigs((prev) => {
      const existing = prev[sid];
      if (existing) {
        return { ...prev, [sid]: { ...existing, selected: !existing.selected } };
      }
      const overrideColors = (style.color_material_overrides || [])
        .map((c) => c?.color)
        .filter(Boolean);
      return {
        ...prev,
        [sid]: {
          selected: true,
          colors: overrideColors.length ? Array.from(new Set(overrideColors)) : ["Black"],
          customColor: "",
          sizes: ["3", "4", "5", "6", "7", "8"],
          mrpOverride: "",
        },
      };
    });
  }

  function toggleStyleColor(sid, color) {
    setStyleConfigs((prev) => {
      const cur = prev[sid];
      if (!cur) return prev;
      const exists = cur.colors.includes(color);
      const next = exists ? cur.colors.filter((c) => c !== color) : [...cur.colors, color];
      return { ...prev, [sid]: { ...cur, colors: next } };
    });
  }

  function addCustomColor(sid) {
    setStyleConfigs((prev) => {
      const cur = prev[sid];
      if (!cur) return prev;
      const c = (cur.customColor || "").trim();
      if (!c) return prev;
      const next = cur.colors.includes(c) ? cur.colors : [...cur.colors, c];
      return { ...prev, [sid]: { ...cur, colors: next, customColor: "" } };
    });
  }

  function toggleStyleSize(sid, sz) {
    setStyleConfigs((prev) => {
      const cur = prev[sid];
      if (!cur) return prev;
      const exists = cur.sizes.includes(sz);
      const next = exists ? cur.sizes.filter((s) => s !== sz) : [...cur.sizes, sz];
      next.sort((a, b) => Number(a) - Number(b));
      return { ...prev, [sid]: { ...cur, sizes: next } };
    });
  }

  async function handleSaveDefaults(newDefaults) {
    const res = await http.put("/catalogue/defaults", newDefaults);
    setDefaults(res.data?.defaults || newDefaults);
    showMsg("ok", "Company catalogue defaults saved.");
  }

  async function handleGeneratePreview() {
    if (!selectedTemplateId) {
      showMsg("err", "Please upload or select a portal catalogue template first.");
      return;
    }
    if (!selectedStylesList.length) {
      showMsg("err", "Select at least one style from Style Master.");
      return;
    }

    setGenerating(true);
    setBanner(null);
    try {
      const payload = {
        template_id: selectedTemplateId,
        use_ai: useAi,
        styles: selectedStylesList.map((s) => {
          const sid = s.id || s._id;
          const cfg = styleConfigs[sid] || {};
          return {
            style_id: sid,
            colors: cfg.colors?.length ? cfg.colors : ["Black"],
            sizes: cfg.sizes?.length
              ? [...cfg.sizes].sort((a, b) => Number(a) - Number(b))
              : ["3", "4", "5", "6", "7", "8"],
            mrp_override: cfg.mrpOverride?.trim() || null,
          };
        }),
      };
      const res = await http.post("/catalogue/generate-preview", payload);
      setPreview(res.data);
      const aiNote = res.data?.ai_status?.applied
        ? ` (${res.data.ai_status.cells_filled} extra cells enriched by Gemini AI)`
        : "";
      showMsg(
        "ok",
        `Generated ${res.data.total_rows} catalogue SKU rows across ${res.data.columns?.length || 0} template columns${aiNote}.`
      );
    } catch (err) {
      showMsg("err", err?.response?.data?.detail || "Failed generating catalogue matrix.");
    } finally {
      setGenerating(false);
    }
  }

  function updateCell(rowIdx, header, val) {
    setPreview((prev) => {
      if (!prev) return prev;
      const nextRows = prev.rows.map((r, i) => (i === rowIdx ? { ...r, [header]: val } : r));
      let missing = 0;
      for (const r of nextRows) {
        for (const mh of prev.mandatory_columns || []) {
          if (!String(r[mh] ?? "").trim()) missing += 1;
        }
      }
      return { ...prev, rows: nextRows, missing_mandatory_cells: missing };
    });
  }

  function fillDownColumn(header, val) {
    setPreview((prev) => {
      if (!prev) return prev;
      const nextRows = prev.rows.map((r) => ({ ...r, [header]: val }));
      let missing = 0;
      for (const r of nextRows) {
        for (const mh of prev.mandatory_columns || []) {
          if (!String(r[mh] ?? "").trim()) missing += 1;
        }
      }
      return { ...prev, rows: nextRows, missing_mandatory_cells: missing };
    });
  }

  function removePreviewRow(rowIdx) {
    setPreview((prev) => {
      if (!prev) return prev;
      const nextRows = prev.rows.filter((_, i) => i !== rowIdx);
      let missing = 0;
      for (const r of nextRows) {
        for (const mh of prev.mandatory_columns || []) {
          if (!String(r[mh] ?? "").trim()) missing += 1;
        }
      }
      return { ...prev, rows: nextRows, total_rows: nextRows.length, missing_mandatory_cells: missing };
    });
  }

  async function handleExport() {
    if (!preview || !preview.rows?.length) return;
    setExporting(true);
    setBanner(null);
    try {
      const res = await http.post(
        "/catalogue/export",
        {
          template_id: preview.template_id,
          rows: preview.rows,
        },
        { responseType: "blob" }
      );
      const disp = res.headers?.["content-disposition"] || "";
      const match = disp.match(/filename="?([^"]+)"?/i);
      const ext = preview.file_ext || "xlsx";
      const outName = match?.[1] || `${(preview.filename || "catalogue").replace(/\.[^.]+$/, "")}_filled.${ext}`;

      const url = window.URL.createObjectURL(new Blob([res.data]));
      const link = document.createElement("a");
      link.href = url;
      link.setAttribute("download", outName);
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.URL.revokeObjectURL(url);
      showMsg("ok", `Downloaded "${outName}" with original encoding, macros, styles & dropdowns preserved 100%.`);
    } catch (err) {
      showMsg("err", err?.response?.data?.detail || "Export failed.");
    } finally {
      setExporting(false);
    }
  }

  const visibleColumns = useMemo(() => {
    if (!preview?.columns) return [];
    if (colFilter === "mandatory") {
      return preview.columns.filter((c) => c.is_mandatory);
    }
    if (colFilter === "missing") {
      return preview.columns.filter(
        (c) =>
          c.is_mandatory &&
          (preview.rows || []).some((r) => !String(r[c.header] ?? "").trim())
      );
    }
    return preview.columns;
  }, [preview, colFilter]);

  return (
    <div className="min-h-full">
      <input
        ref={fileInputRef}
        id="catalogue-template-upload"
        type="file"
        accept=".xlsm,.xlsx,.csv"
        className="hidden"
        onChange={handleFileUpload}
      />

      <PageHeader
        title="Portal Catalogue Auto-Filler"
        subtitle="Upload Myntra, Nykaa, Flipkart or Ajio templates and auto-fill SKU matrices from Style Master without altering encoding or file structure."
        action={
          <BtnSecondary onClick={() => setDefaultsOpen(true)} className="inline-flex items-center whitespace-nowrap">
            <Settings className="w-4 h-4 mr-1.5" />
            Company Defaults
          </BtnSecondary>
        }
      />

      <div className="px-4 sm:px-8 py-5 space-y-5">
      {banner && (
        <div
          className={`px-4 py-3 rounded-lg border text-sm flex items-center justify-between ${
            banner.type === "err"
              ? "bg-red-50 border-red-200 text-red-800"
              : "bg-emerald-50 border-emerald-200 text-emerald-800"
          }`}
        >
          <div className="flex items-center gap-2">
            {banner.type === "err" ? (
              <AlertTriangle className="w-4 h-4 shrink-0" />
            ) : (
              <CheckCircle2 className="w-4 h-4 shrink-0" />
            )}
            <span>{banner.text}</span>
          </div>
          <button onClick={() => setBanner(null)} className="p-1 opacity-70 hover:opacity-100">
            <X className="w-4 h-4" />
          </button>
        </div>
      )}

      {/* Step 1: Template & Styles */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-5">
        {/* Left: Portal Templates */}
        <Card className="lg:col-span-5 p-4 space-y-3">
          <div className="flex items-center justify-between">
            <div>
              <h3 className="text-sm font-bold text-slate-900">1. Portal Catalogue Template</h3>
              <p className="text-xs text-slate-500">Original XML, macros, encoding & hidden mastersheet stay untouched.</p>
            </div>
            <div className="flex items-center gap-2">
              <Badge className="inline-flex items-center bg-slate-100 text-slate-700 border border-slate-200">
                <Lock className="w-3 h-3 mr-1" /> Structure-Safe
              </Badge>
            </div>
          </div>

          {templates.length === 0 ? (
            <label
              htmlFor="catalogue-template-upload"
              onDragOver={(e) => e.preventDefault()}
              onDrop={(e) => {
                e.preventDefault();
                const file = e.dataTransfer?.files?.[0];
                if (file) handleFileUpload({ target: { files: [file] } });
              }}
              className="block border-2 border-dashed border-slate-300 rounded-lg p-8 text-center cursor-pointer hover:border-amber-500 hover:bg-amber-50/30 transition"
            >
              <FileSpreadsheet className="w-8 h-8 text-slate-400 mx-auto mb-2" />
              <p className="text-sm font-medium text-slate-700">
                {uploading ? "Inspecting template..." : "Click or drop Nykaa / Myntra / Flipkart template"}
              </p>
              <p className="text-xs text-slate-500 mt-1">Supports .xlsm, .xlsx, .csv</p>
            </label>
          ) : (
            <div className="space-y-2 max-h-96 overflow-y-auto pr-1">
              <label
                htmlFor="catalogue-template-upload"
                onDragOver={(e) => e.preventDefault()}
                onDrop={(e) => {
                  e.preventDefault();
                  const file = e.dataTransfer?.files?.[0];
                  if (file) handleFileUpload({ target: { files: [file] } });
                }}
                className="flex items-center justify-center gap-2 border border-dashed border-slate-300 rounded-lg py-2 px-3 text-xs font-medium text-slate-600 cursor-pointer hover:border-amber-500 hover:bg-amber-50/30 transition"
              >
                <Upload className="w-3.5 h-3.5" />
                {uploading ? "Inspecting template..." : "Upload / add another template (.xlsm, .xlsx, .csv)"}
              </label>
              {templates.map((tpl) => {
                const active = tpl.id === selectedTemplateId;
                const portalStyle = PORTAL_COLORS[tpl.portal] || PORTAL_COLORS.other;
                return (
                  <div
                    key={tpl.id}
                    onClick={() => {
                      setSelectedTemplateId(tpl.id);
                      setPreview(null);
                    }}
                    className={`p-3 rounded-lg border cursor-pointer transition flex items-start justify-between gap-2 ${
                      active
                        ? "border-amber-500 bg-amber-50/40 ring-1 ring-amber-400"
                        : "border-slate-200 hover:border-slate-300 bg-white"
                    }`}
                  >
                    <div className="min-w-0">
                      <div className="flex items-center gap-2 flex-wrap">
                        <span className={`px-2 py-0.5 text-[10px] font-bold uppercase rounded border ${portalStyle}`}>
                          {tpl.portal}
                        </span>
                        <span className="text-[11px] font-mono text-slate-500 uppercase">.{tpl.file_ext}</span>
                        <span className="text-xs font-semibold text-slate-900 truncate">{tpl.filename}</span>
                      </div>
                      <div className="text-[11px] text-slate-600 mt-1 flex items-center gap-3 flex-wrap">
                        <span>Sheet: <strong>{tpl.sheet_name}</strong></span>
                        <span>Cols: <strong>{tpl.columns?.length || 0}</strong></span>
                        <span>Mandatory: <strong>{tpl.mandatory_count || 0}</strong></span>
                        <span>Dropdowns: <strong>{tpl.dropdown_count || 0}</strong></span>
                      </div>
                    </div>
                    <button
                      onClick={(e) => handleDeleteTemplate(tpl.id, e)}
                      className="p-1.5 text-slate-400 hover:text-red-600 rounded hover:bg-red-50"
                      title="Delete template"
                    >
                      <Trash2 className="w-3.5 h-3.5" />
                    </button>
                  </div>
                );
              })}
            </div>
          )}

          {selectedTemplate && (
            <div className="pt-2 border-t border-slate-100 text-xs text-slate-600 flex flex-wrap gap-x-4 gap-y-1">
              <span>Header Row: <strong>{selectedTemplate.header_row}</strong></span>
              <span>Data Starts: <strong>Row {selectedTemplate.data_start_row}</strong></span>
              {selectedTemplate.csv_meta?.encoding && (
                <span>Encoding: <strong>{selectedTemplate.csv_meta.encoding}</strong></span>
              )}
            </div>
          )}
        </Card>

        {/* Right: Style Selection & Variant Matrix */}
        <Card className="lg:col-span-7 p-4 space-y-3">
          <div className="flex items-center justify-between gap-2 flex-wrap">
            <div>
              <h3 className="text-sm font-bold text-slate-900">2. Select Styles, Colors & UK Sizes</h3>
              <p className="text-xs text-slate-500">
                Pulls BOM materials, heel/flat type, images, costing MRP, and linked SKU/EAN mappings.
              </p>
            </div>
            <div className="relative w-56">
              <Search className="w-3.5 h-3.5 text-slate-400 absolute left-2.5 top-2.5" />
              <Input
                value={styleSearch}
                onChange={(e) => setStyleSearch(e.target.value)}
                placeholder="Search style code or name..."
                className="pl-8 h-8 text-xs"
              />
            </div>
          </div>

          <div className="max-h-80 overflow-y-auto space-y-2 pr-1">
            {filteredStyles.map((style) => {
              const sid = style.id || style._id;
              const cfg = styleConfigs[sid];
              const isSelected = Boolean(cfg?.selected);
              const imgUrl = style.image_thumbnail_url || style.image_display_url || style.image_url;

              return (
                <div
                  key={sid}
                  className={`rounded-lg border transition ${
                    isSelected ? "border-amber-500 bg-amber-50/20" : "border-slate-200 bg-white"
                  }`}
                >
                  <div
                    onClick={() => toggleStyle(style)}
                    className="p-2.5 flex items-center justify-between gap-3 cursor-pointer"
                  >
                    <div className="flex items-center gap-3 min-w-0">
                      <input
                        type="checkbox"
                        checked={isSelected}
                        onChange={() => {}}
                        className="h-4 w-4 accent-amber-600 rounded shrink-0"
                      />
                      {imgUrl ? (
                        <img
                          src={imgUrl}
                          alt={style.code}
                          className="w-10 h-10 object-cover rounded border border-slate-200 shrink-0"
                        />
                      ) : (
                        <div className="w-10 h-10 rounded bg-slate-100 border border-slate-200 flex items-center justify-center text-slate-400 shrink-0">
                          <Layers className="w-4 h-4" />
                        </div>
                      )}
                      <div className="min-w-0">
                        <div className="flex items-center gap-2">
                          <span className="font-mono text-xs font-bold text-slate-900">{style.code}</span>
                          <span className="text-xs font-medium text-slate-700 truncate">{style.name}</span>
                        </div>
                        <div className="text-[11px] text-slate-500 flex items-center gap-2">
                          <span>{style.category || "Footwear"}</span>
                          <span>•</span>
                          <span className="capitalize">{style.footwear_type || "flat"}</span>
                          {style.mrp && <span>• ₹{style.mrp}</span>}
                        </div>
                      </div>
                    </div>
                    {isSelected && (
                      <span className="text-[11px] font-semibold text-amber-700 shrink-0">
                        {(cfg.colors?.length || 0) * (cfg.sizes?.length || 0)} SKUs
                      </span>
                    )}
                  </div>

                  {isSelected && (
                    <div className="px-3 pb-3 pt-2 border-t border-slate-100 space-y-2.5 bg-white/70">
                      {/* Colors */}
                      <div>
                        <div className="text-[11px] font-semibold text-slate-600 mb-1">Colors</div>
                        <div className="flex flex-wrap gap-1.5 items-center">
                          {Array.from(new Set([...COMMON_COLORS, ...(cfg.colors || [])])).map((c) => {
                            const active = cfg.colors.includes(c);
                            return (
                              <button
                                key={c}
                                type="button"
                                onClick={() => toggleStyleColor(sid, c)}
                                className={`px-2 py-0.5 text-[11px] rounded border transition ${
                                  active
                                    ? "bg-slate-900 text-white border-slate-900"
                                    : "bg-white text-slate-600 border-slate-200 hover:border-slate-400"
                                }`}
                              >
                                {c}
                              </button>
                            );
                          })}
                          <div className="flex items-center gap-1 ml-1">
                            <input
                              type="text"
                              value={cfg.customColor || ""}
                              onChange={(e) =>
                                setStyleConfigs((prev) => ({
                                  ...prev,
                                  [sid]: { ...prev[sid], customColor: e.target.value },
                                }))
                              }
                              onKeyDown={(e) => {
                                if (e.key === "Enter") {
                                  e.preventDefault();
                                  addCustomColor(sid);
                                }
                              }}
                              placeholder="+ Color"
                              className="w-20 px-1.5 py-0.5 text-[11px] border border-slate-300 rounded"
                            />
                            <button
                              type="button"
                              onClick={() => addCustomColor(sid)}
                              className="px-1.5 py-0.5 text-[11px] bg-slate-100 border border-slate-300 rounded hover:bg-slate-200"
                            >
                              Add
                            </button>
                          </div>
                        </div>
                      </div>

                      {/* Sizes + MRP Override */}
                      <div className="flex flex-wrap items-center justify-between gap-3">
                        <div>
                          <div className="text-[11px] font-semibold text-slate-600 mb-1">Sizes (EU in SKU / UK)</div>
                          <div className="flex flex-wrap gap-1">
                            {STANDARD_UK_SIZES.map((sz) => {
                              const active = cfg.sizes.includes(sz);
                              const euNum = Number(sz) + 33;
                              return (
                                <button
                                  key={sz}
                                  type="button"
                                  onClick={() => toggleStyleSize(sid, sz)}
                                  className={`px-1.5 h-6 text-[11px] font-semibold rounded border ${
                                    active
                                      ? "bg-amber-600 text-white border-amber-600"
                                      : "bg-white text-slate-600 border-slate-200"
                                  }`}
                                >
                                  {euNum} (UK{sz})
                                </button>
                              );
                            })}
                          </div>
                        </div>
                        <div className="w-32">
                          <div className="text-[11px] font-semibold text-slate-600 mb-1">MRP Override (₹)</div>
                          <input
                            type="text"
                            value={cfg.mrpOverride || ""}
                            onChange={(e) =>
                              setStyleConfigs((prev) => ({
                                ...prev,
                                [sid]: { ...prev[sid], mrpOverride: e.target.value },
                              }))
                            }
                            placeholder="Auto from BOM"
                            className="w-full px-2 py-1 text-xs border border-slate-300 rounded"
                          />
                        </div>
                      </div>
                    </div>
                  )}
                </div>
              );
            })}
          </div>

          <div className="pt-2 border-t border-slate-100 flex items-center justify-between flex-wrap gap-3">
            <label className="flex items-center gap-2 text-xs text-slate-700 cursor-pointer">
              <input
                type="checkbox"
                checked={useAi}
                onChange={(e) => setUseAi(e.target.checked)}
                className="h-4 w-4 accent-amber-600 rounded"
              />
              <Sparkles className="w-3.5 h-3.5 text-amber-600" />
              Use Gemini AI fallback for unmapped custom attributes
            </label>
            <BtnPrimary
              onClick={handleGeneratePreview}
              disabled={generating || !selectedTemplateId || !selectedStylesList.length}
              className="inline-flex items-center"
            >
              <RefreshCw className={`w-4 h-4 mr-1.5 ${generating ? "animate-spin" : ""}`} />
              {generating ? "Mapping ERP Data..." : "Generate Catalogue Matrix"}
            </BtnPrimary>
          </div>
        </Card>
      </div>

      {/* Step 2 & 3: Interactive Grid + Export */}
      {preview && (
        <Card className="p-4 space-y-3">
          <div className="flex items-center justify-between flex-wrap gap-3">
            <div className="flex items-center gap-2.5 flex-wrap">
              <h3 className="text-sm font-bold text-slate-900">
                3. Review & Edit Catalogue Grid ({preview.total_rows} SKUs)
              </h3>
              {preview.missing_mandatory_cells > 0 ? (
                <Badge className="bg-amber-100 text-amber-900 border border-amber-300">
                  <AlertTriangle className="w-3 h-3 mr-1" />
                  {preview.missing_mandatory_cells} mandatory cells blank
                </Badge>
              ) : (
                <Badge className="bg-emerald-100 text-emerald-800 border border-emerald-200">
                  <CheckCircle2 className="w-3 h-3 mr-1" />
                  All mandatory fields filled
                </Badge>
              )}
              <div className="flex items-center rounded-md border border-slate-200 overflow-hidden text-xs">
                {[
                  ["all", `All Columns (${preview.columns?.length || 0})`],
                  ["mandatory", `Mandatory (${preview.mandatory_columns?.length || 0})`],
                  ["missing", "Missing Mandatory"],
                ].map(([k, lbl]) => (
                  <button
                    key={k}
                    onClick={() => setColFilter(k)}
                    className={`px-2.5 py-1 font-medium ${
                      colFilter === k ? "bg-slate-900 text-white" : "bg-white text-slate-600 hover:bg-slate-50"
                    }`}
                  >
                    {lbl}
                  </button>
                ))}
              </div>
            </div>

            <BtnPrimary onClick={handleExport} disabled={exporting || !preview.rows?.length} className="inline-flex items-center">
              <Download className="w-4 h-4 mr-1.5" />
              {exporting ? "Building File..." : `Download Filled .${preview.file_ext || "xlsx"}`}
            </BtnPrimary>
          </div>

          <div className="overflow-x-auto border border-slate-200 rounded-lg max-h-[540px]">
            <table className="min-w-full text-xs border-collapse">
              <thead className="bg-slate-100 sticky top-0 z-10 border-b border-slate-300">
                <tr>
                  <th className="px-2 py-2 text-left text-[11px] font-bold text-slate-600 border-r border-slate-200 w-14">
                    #
                  </th>
                  {visibleColumns.map((col) => (
                    <th
                      key={col.col_idx}
                      className={`px-2.5 py-2 text-left text-[11px] font-bold border-r border-slate-200 min-w-[165px] ${
                        col.is_mandatory ? "bg-amber-50 text-amber-950" : "text-slate-700"
                      }`}
                    >
                      <div className="flex items-center justify-between gap-1">
                        <span>
                          {col.header}
                          {col.is_mandatory && <span className="text-red-600 ml-0.5">*</span>}
                        </span>
                        <span className="text-[10px] font-mono text-slate-400">{col.col_letter}</span>
                      </div>
                      {col.section_group && (
                        <div className="text-[9px] font-normal text-slate-500 truncate">{col.section_group}</div>
                      )}
                      {preview.rows.length > 1 && (
                        <button
                          type="button"
                          onClick={() => fillDownColumn(col.header, preview.rows[0]?.[col.header] ?? "")}
                          className="mt-1 text-[10px] font-normal text-amber-700 hover:underline"
                          title="Copy Row 1 value to all rows in this column"
                        >
                          Fill down Row 1
                        </button>
                      )}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200 bg-white">
                {preview.rows.map((row, rIdx) => (
                  <tr key={rIdx} className="hover:bg-slate-50/70">
                    <td className="px-2 py-1.5 border-r border-slate-200 text-slate-500 font-mono flex items-center justify-between gap-1">
                      <span>{rIdx + 1}</span>
                      <button
                        onClick={() => removePreviewRow(rIdx)}
                        className="text-slate-400 hover:text-red-600"
                        title="Remove row"
                      >
                        <X className="w-3 h-3" />
                      </button>
                    </td>
                    {visibleColumns.map((col) => {
                      const val = row[col.header] ?? "";
                      const isMissingMandatory = col.is_mandatory && !String(val).trim();
                      const allowed = col.allowed_values || [];

                      return (
                        <td
                          key={col.col_idx}
                          className={`p-1 border-r border-slate-200 ${
                            isMissingMandatory ? "bg-red-50/70" : ""
                          }`}
                        >
                          {allowed.length > 0 ? (
                            <select
                              value={val}
                              onChange={(e) => updateCell(rIdx, col.header, e.target.value)}
                              className={`w-full px-1.5 py-1 text-xs rounded border bg-white ${
                                isMissingMandatory ? "border-red-300" : "border-slate-200"
                              }`}
                            >
                              <option value="">— Select —</option>
                              {val && !allowed.includes(val) && (
                                <option value={val}>{val} (custom)</option>
                              )}
                              {allowed.map((opt) => (
                                <option key={opt} value={opt}>
                                  {opt}
                                </option>
                              ))}
                            </select>
                          ) : (
                            <input
                              type="text"
                              value={val}
                              onChange={(e) => updateCell(rIdx, col.header, e.target.value)}
                              className={`w-full px-1.5 py-1 text-xs rounded border ${
                                isMissingMandatory
                                  ? "border-red-300 bg-white"
                                  : "border-transparent hover:border-slate-200 focus:border-amber-400"
                              }`}
                            />
                          )}
                        </td>
                      );
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Card>
      )}

      <DefaultsDrawer
        open={defaultsOpen}
        onClose={() => setDefaultsOpen(false)}
        defaults={defaults}
        onSave={handleSaveDefaults}
      />
      </div>
    </div>
  );
}
