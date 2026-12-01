import { useEffect, useState, useMemo } from "react";
import { http } from "../lib/api";
import { PageHeader, StatTile, Card, BtnSecondary } from "../components/ui-kit";
import { Link } from "react-router-dom";
import { useAuth } from "../lib/auth";
import {
  AlertTriangle, Clock, ArrowRight, Wrench,
  Factory, ShoppingBag, BarChart3, Calendar,
  ClipboardList, Warehouse, HardHat, IndianRupee,
  Truck, FileText, Landmark, Settings as SettingsIcon, CheckCircle2,
} from "lucide-react";

const MODULE_CARDS = [
  { module: "daily_tasks", title: "Daily Tasks & Shopping Lists", desc: "View assigned tasks, approvals, messages, and shopping lists", to: "/daily-tasks", icon: ClipboardList, color: "text-[#C27842] bg-[#C27842]/10" },
  { module: "production", title: "Production Board", desc: "Track cutting, stitching, lasting, finishing & job cards", to: "/production", icon: Factory, color: "text-blue-600 bg-blue-50" },
  { module: "inventory", title: "Raw Material & Components", desc: "Check stock levels, receipts, issues & component inventory", to: "/inventory", icon: Warehouse, color: "text-emerald-600 bg-emerald-50" },
  { module: "workers", title: "Workers & Payroll", desc: "Manage karigars, attendance, piece-rates & weekly payroll", to: "/workers", icon: HardHat, color: "text-amber-600 bg-amber-50" },
  { module: "orders_sales", title: "B2B Orders & Invoices", desc: "Manage Purchase Orders, clients, costing & sales invoices", to: "/pos", icon: FileText, color: "text-indigo-600 bg-indigo-50" },
  { module: "procurement", title: "Vendors & Procurement", desc: "Vendor directory, Vendor POs & material receiving", to: "/vendors", icon: Truck, color: "text-teal-600 bg-teal-50" },
  { module: "online", title: "Online Orders & Warehouse", desc: "Marketplace orders, SKU mapping, picklists & warehouse", to: "/online-orders", icon: ShoppingBag, color: "text-purple-600 bg-purple-50" },
  { module: "reports", title: "Expenses, Banking & Reports", desc: "Expenses & P&L, Bank Reconciliation & business reports", to: "/expenses", icon: Landmark, color: "text-rose-600 bg-rose-50" },
  { module: "settings_admin", title: "Settings & Administration", desc: "Configure ERP settings and system preferences", to: "/settings", icon: SettingsIcon, color: "text-slate-700 bg-slate-100" },
];

const STAGE_COLORS = {
  procurement: "#64748B", cutting: "#2563EB", folding: "#0284C7",
  attachment: "#7C3AED", stitching: "#C27842", lasting: "#A65D24",
  sole_pasting: "#F59E0B", finishing: "#16A34A", qc_pack: "#0D9488", dispatched: "#F97316",
};

const STAGE_LABEL = {
  procurement: "Procurement", cutting: "Cutting", folding: "Folding",
  attachment: "Attachment", stitching: "Stitching", lasting: "Lasting",
  sole_pasting: "Sole Pasting", finishing: "Finishing", qc_pack: "QC & Pack", dispatched: "Dispatched",
};

export default function Dashboard() {
  const [stats, setStats] = useState(null);
  const [statsLoading, setStatsLoading] = useState(true);
  const [statsError, setStatsError] = useState(null);
  const [overdue, setOverdue] = useState([]);
  const [overdueInvoices, setOverdueInvoices] = useState([]);
  const [unmatchedStyles, setUnmatchedStyles] = useState([]);
  const [poDeadlineAlerts, setPoDeadlineAlerts] = useState([]);
  const [poAlertCounts, setPoAlertCounts] = useState(null);
  const { user } = useAuth();
  const isAdmin = user?.role === "admin";
  const userModules = useMemo(() => (Array.isArray(user?.modules) ? user.modules : []), [user]);
  const hasMod = (m) => isAdmin || userModules.includes(m);
  const canAccessFinance =
    isAdmin ||
    ["ca", "accountant"].includes((user?.role || "").toLowerCase()) ||
    userModules.includes("reports") ||
    userModules.includes("settings_admin");
  const [taskSummary, setTaskSummary] = useState(null);

  const workspace = localStorage.getItem("workspace") || "management";
  const [dashTab, setDashTab] = useState(workspace === "management" ? "consolidated" : workspace);

  // Sync tab if workspace changes
  useEffect(() => {
    setDashTab(workspace === "management" ? "consolidated" : workspace);
  }, [workspace]);

  const loadStats = () => {
    if (!isAdmin && !userModules.includes("settings_admin")) {
      setStatsLoading(false);
      return;
    }
    setStatsLoading(true);
    setStatsError(null);
    http.get("/dashboard/stats")
      .then((r) => { setStats(r.data); setStatsLoading(false); })
      .catch((err) => {
        const status = err?.response?.status;
        if (status === 401) {
          setStatsError("Session expired. Please refresh the page or sign in again.");
        } else {
          setStatsError("Could not load dashboard data. Check that the backend server is running.");
        }
        setStatsLoading(false);
      });
  };

  useEffect(() => {
    if (!user) return;
    if (isAdmin || userModules.includes("settings_admin")) {
      loadStats();
      http.get("/dashboard/overdue").then((r) => setOverdue(r.data || [])).catch(() => {});
    } else {
      setStatsLoading(false);
    }
    if (isAdmin || userModules.includes("orders_sales")) {
      http.get("/invoices/overdue").then((r) => setOverdueInvoices(r.data || [])).catch(() => {});
    }
    if (isAdmin || userModules.includes("production")) {
      http.get("/production/unmatched-styles").then((r) => setUnmatchedStyles(r.data || [])).catch(() => {});
    }
    if (isAdmin || userModules.includes("orders_sales") || userModules.includes("production")) {
      http.get("/pos/deadline-alerts")
        .then((r) => {
          setPoDeadlineAlerts(r.data?.alerts || []);
          setPoAlertCounts(r.data?.counts || null);
        })
        .catch(() => {});
    }
    if (isAdmin || userModules.includes("daily_tasks")) {
      http.get("/daily-tasks", { params: { view: "today" } })
        .then((r) => setTaskSummary(r.data?.summary || null))
        .catch(() => {});
    }
  }, [user, isAdmin, userModules]);

  const seedDemo = async () => {
    try { await http.post("/seed/demo"); window.location.reload(); } catch {}
  };

  const currentStageCounts = useMemo(() => {
    if (!stats) return {};
    if (dashTab === "consolidated") return stats.stage_counts;
    if (dashTab === "b2b") return stats.b2b.stage_counts;
    return stats.online.stage_counts;
  }, [stats, dashTab]);

  if (statsLoading) return (
    <div className="flex flex-col items-center justify-center py-24 gap-3">
      <div className="w-8 h-8 border-4 border-[#C27842] border-t-transparent rounded-full animate-spin" />
      <span className="text-sm text-slate-500 font-medium">Loading factory data...</span>
    </div>
  );

  if (statsError) return (
    <div className="flex flex-col items-center justify-center py-24 gap-4">
      <AlertTriangle className="w-10 h-10 text-amber-500" />
      <div className="text-center">
        <p className="text-sm font-semibold text-slate-700">{statsError}</p>
        <p className="text-xs text-slate-400 mt-1">The dashboard will load once the connection is restored.</p>
      </div>
      <button
        onClick={loadStats}
        className="px-5 py-2 bg-[#C27842] text-white text-sm font-bold rounded hover:bg-[#A65D24] transition-colors"
      >
        Retry
      </button>
    </div>
  );

  if (!isAdmin && !userModules.includes("settings_admin")) {
    const allowedCards = MODULE_CARDS.filter((c) => userModules.includes(c.module));
    return (
      <div className="space-y-6">
        <PageHeader
          title={`Welcome, ${user?.name || user?.email || "Team Member"}`}
          subtitle={`Role: ${(user?.role || "staff").replace(/_/g, " ").toUpperCase()} — Active Modules`}
          testId="dashboard-header"
        />

        {/* Module-Scoped Live KPIs */}
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
          {hasMod("daily_tasks") && taskSummary && (
            <Link to="/daily-tasks" className="bg-white border border-slate-200 rounded-xl p-4 hover:border-[#C27842] transition block">
              <div className="text-xs text-slate-500 font-medium">Today&apos;s Tasks</div>
              <div className="text-2xl font-black text-[#0F172A] mt-1">{taskSummary.completion_pct || 0}%</div>
              <div className="text-[11px] text-slate-500 mt-1">
                {taskSummary.done_today || 0}/{taskSummary.total_today || 0} done • {taskSummary.pending_approval_count || 0} pending approval
              </div>
            </Link>
          )}
          {canAccessFinance && hasMod("orders_sales") && (
            <Link to="/invoices" className="bg-white border border-slate-200 rounded-xl p-4 hover:border-[#C27842] transition block">
              <div className="text-xs text-slate-500 font-medium">Overdue Invoices</div>
              <div className="text-2xl font-black text-rose-600 mt-1">{overdueInvoices.length}</div>
              <div className="text-[11px] text-slate-500 mt-1">B2B Sales &amp; Receivables</div>
            </Link>
          )}
          {hasMod("production") && (
            <Link to="/production" className="bg-white border border-slate-200 rounded-xl p-4 hover:border-[#C27842] transition block">
              <div className="text-xs text-slate-500 font-medium">Unmatched Styles</div>
              <div className="text-2xl font-black text-amber-600 mt-1">{unmatchedStyles.length}</div>
              <div className="text-[11px] text-slate-500 mt-1">Production &amp; Style Master</div>
            </Link>
          )}
          <div className="bg-white border border-slate-200 rounded-xl p-4">
            <div className="text-xs text-slate-500 font-medium">Granted Modules</div>
            <div className="text-2xl font-black text-emerald-600 mt-1">{userModules.length}</div>
            <div className="text-[11px] text-slate-500 mt-1">Scoped by Modular Permissions Matrix</div>
          </div>
        </div>

        {/* Permitted Module Quick-Launch Grid */}
        {allowedCards.length === 0 ? (
          <Card className="p-8 text-center">
            <CheckCircle2 className="w-8 h-8 text-slate-300 mx-auto mb-2" />
            <div className="text-sm font-bold text-slate-800">No Modules Assigned</div>
            <p className="text-xs text-slate-500 mt-1">
              Ask your Administrator to grant modules to your account in the Users Modular Permissions Matrix.
            </p>
          </Card>
        ) : (
          <div>
            <h2 className="text-xs font-bold uppercase tracking-wider text-slate-500 mb-3">
              Your Authorized Modules
            </h2>
            <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
              {allowedCards.map((c) => {
                const Icon = c.icon;
                return (
                  <Link
                    key={c.module}
                    to={c.to}
                    className="bg-white border border-slate-200 rounded-xl p-4 hover:border-[#C27842] hover:shadow-sm transition flex items-start gap-3.5"
                  >
                    <div className={`w-10 h-10 rounded-xl flex items-center justify-center shrink-0 ${c.color}`}>
                      <Icon className="w-5 h-5" />
                    </div>
                    <div className="min-w-0 flex-1">
                      <div className="text-sm font-bold text-[#0F172A] flex items-center justify-between">
                        <span>{c.title}</span>
                        <ArrowRight className="w-4 h-4 text-slate-400" />
                      </div>
                      <p className="text-xs text-slate-500 mt-1">{c.desc}</p>
                    </div>
                  </Link>
                );
              })}
            </div>
          </div>
        )}
      </div>
    );
  }

  const maxStage = Math.max(...Object.values(currentStageCounts), 1);

  return (
    <div>
      <PageHeader
        title={workspace === "management" ? "Management Control Room" : `${workspace === "b2b" ? "B2B Manufacturing" : "Online Commerce"} Console`}
        subtitle="Dashboard"
        testId="dashboard-header"
        action={
          user?.role === "admin" && stats.materials_count === 0 ? (
            <BtnSecondary onClick={seedDemo} data-testid="seed-demo-btn">Seed demo materials</BtnSecondary>
          ) : (
            <div className="flex items-center gap-2 text-xs text-slate-500 uppercase tracking-wider font-bold">
              <Calendar className="w-3.5 h-3.5 text-slate-400" />
              <span>{new Date().toLocaleDateString("en-IN", { weekday: "long", day: "numeric", month: "short", year: "numeric" })}</span>
            </div>
          )
        }
      />

      {/* Management Selector Tabs */}
      {workspace === "management" && (
        <div className="mx-4 sm:mx-8 mt-4 bg-white border-b-2 border-slate-200 flex px-4">
          {[
            { id: "consolidated", label: "Consolidated Overview", icon: BarChart3 },
            { id: "b2b", label: "B2B Manufacturing", icon: Factory },
            { id: "online", label: "Online Commerce", icon: ShoppingBag }
          ].map((t) => {
            const Icon = t.icon;
            const active = dashTab === t.id;
            return (
              <button
                key={t.id}
                onClick={() => setDashTab(t.id)}
                className={`flex items-center gap-2 px-5 py-3.5 text-xs uppercase tracking-wider font-bold border-b-4 -mb-[2px] transition-colors ${
                  active
                    ? "border-[#C27842] text-slate-900 font-extrabold"
                    : "border-transparent text-slate-400 hover:text-slate-600"
                }`}
                data-testid={`dash-tab-${t.id}`}
              >
                <Icon className="w-3.5 h-3.5" />
                {t.label}
              </button>
            );
          })}
        </div>
      )}

      <div className="p-4 sm:p-8 space-y-6">
        
        {/* ── PRIORITY 1: URGENT OPERATIONAL ALERTS ──────────────────── */}
        {dashTab !== "b2b" && unmatchedStyles.length > 0 && (
          <Card className="bg-amber-50 border-2 border-amber-400 overflow-hidden" data-testid="unmatched-styles-banner">
            <div className="bg-amber-500 text-white px-5 py-2 flex items-baseline justify-between">
              <div className="flex items-center gap-2 font-bold uppercase tracking-wider text-xs">
                <Wrench className="w-4 h-4" />
                {unmatchedStyles.reduce((s, g) => s + g.job_count, 0)} job{unmatchedStyles.reduce((s, g) => s + g.job_count, 0) !== 1 ? "s" : ""} with unresolved style code{unmatchedStyles.length !== 1 ? "s" : ""} — inventory will NOT be deducted
              </div>
              <Link to="/sku-map" className="text-[10px] uppercase tracking-wider font-bold hover:underline flex items-center gap-1">
                Open SKU Mapping <ArrowRight className="w-3 h-3" />
              </Link>
            </div>
            <div className="px-5 py-3 space-y-2" data-testid="unmatched-styles-list">
              <p className="text-xs text-amber-800 font-medium mb-2">
                The following style codes don't match any entry in the Style Master. Fix them in
                {" "}<Link to="/sku-map" className="underline font-bold">SKU Mapping</Link> to resolve jobs automatically.
              </p>
              {unmatchedStyles.slice(0, 3).map((g) => (
                <div key={g.style_code} className="flex items-start gap-3 border border-amber-200 bg-white px-3 py-2">
                  <AlertTriangle className="w-3.5 h-3.5 text-amber-600 mt-0.5 flex-shrink-0" />
                  <div className="flex-1 min-w-0">
                    <div className="flex items-baseline gap-2">
                      <span className="font-mono font-bold text-sm text-amber-900">{g.style_code}</span>
                      <span className="text-[10px] uppercase tracking-wider text-amber-700 font-bold">{g.job_count} job{g.job_count !== 1 ? "s" : ""}</span>
                    </div>
                  </div>
                </div>
              ))}
            </div>
          </Card>
        )}

        {dashTab !== "online" && overdue.length > 0 && (
          <Card className="bg-red-50 border-2 border-red-300 overflow-hidden" data-testid="overdue-alert-banner">
            <div className="bg-red-600 text-white px-5 py-2 flex items-baseline justify-between">
              <div className="flex items-center gap-2 font-bold uppercase tracking-wider text-xs">
                <AlertTriangle className="w-4 h-4" /> {overdue.length} Overdue Production Task{overdue.length > 1 ? "s" : ""}
              </div>
              <Link to="/production" className="text-[10px] uppercase tracking-wider font-bold hover:underline flex items-center gap-1">
                Open production floor <ArrowRight className="w-3 h-3" />
              </Link>
            </div>
            <div className="max-h-52 overflow-auto">
              <table className="w-full text-xs">
                <tbody>
                  {overdue.slice(0, 5).map((j) => (
                    <tr key={j.id} className="border-b border-red-100 hover:bg-red-100/60">
                      <td className="px-4 py-2 font-mono font-bold">{j.po_number}</td>
                      <td className="px-4 py-2 font-mono">{j.style_code}</td>
                      <td className="px-4 py-2 text-right font-mono">{j.quantity} pairs</td>
                      <td className="px-4 py-2 text-right font-mono font-bold text-red-700">
                        {j.overdue_hours >= 10 ? `${(j.overdue_hours / 10).toFixed(1)} d` : `${j.overdue_hours.toFixed(1)} h`}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </Card>
        )}

        {/* ── PRIORITY 2: ORDER BOOK & PRODUCTION FLOOR ──────────────── */}
        <div className="space-y-4">
          <div className="flex items-center justify-between">
            <h2 className="text-xs font-black uppercase tracking-[0.18em] text-slate-500 flex items-center gap-2">
              <Factory className="w-4 h-4 text-blue-600" /> 1. Order Book &amp; Production Floor
            </h2>
            <Link to="/production" className="text-[11px] font-bold uppercase text-blue-700 hover:underline">
              Open Production Board →
            </Link>
          </div>
          {dashTab === "consolidated" && (
            <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-5 gap-4">
              <StatTile label="Total WIP Pairs" value={stats.pairs_in_wip} sub="across both branches" accent="#C27842" />
              <StatTile label="Dispatched Pairs" value={stats.dispatched} sub="B2B + Online fulfilled" accent="#16A34A" />
              <StatTile label="Ready FG Stock" value={`${stats.ledger_invariants?.physical_fg_stock ?? 0} prs`} sub={`Reserved: ${stats.ledger_invariants?.reserved_fg_stock ?? 0} prs`} accent="#2563EB" />
              <StatTile label="Active Purchase Orders" value={stats.total_pos} sub={`${stats.pending_pos} pending`} accent="#0F172A" />
              <StatTile label="Active Workforce" value={(stats.owner_metrics?.active_workers || 0) + (stats.owner_metrics?.active_salaried_staff || 0)} sub={`${stats.owner_metrics?.active_workers || 0} karigars · ${stats.owner_metrics?.active_salaried_staff || 0} staff`} accent="#7C3AED" />
            </div>
          )}
          {dashTab === "b2b" && (
            <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
              <StatTile label="B2B WIP Pairs" value={stats.b2b.wip} sub="active on production floor" accent="#C27842" />
              <StatTile label="Dispatched Pairs" value={stats.b2b.dispatched} sub="lifetime B2B delivery" accent="#16A34A" />
              <StatTile label="Active Purchase Orders" value={stats.b2b.total_pos} sub={`${stats.b2b.pending_pos} pending`} accent="#2563EB" />
              <StatTile label="Active Styles" value={stats.styles_count} sub={`${stats.materials_count} materials`} accent="#7C3AED" />
            </div>
          )}
          {dashTab === "online" && (
            <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
              <StatTile label="Online WIP Pairs" value={stats.online.wip} sub="active online orders" accent="#C27842" />
              <StatTile label="Dispatched Pairs" value={stats.online.dispatched} sub="fulfilled marketplace shipments" accent="#16A34A" />
              <StatTile label="Total Import Rows" value={stats.online.total_qty} sub={`${stats.online.total_orders} imported orders`} accent="#2563EB" />
              <StatTile label="Returns Logged" value={stats.ledger_invariants?.total_returns_units || 0} sub="online returns records" accent="#E11D48" />
            </div>
          )}
        </div>

        {/* ── PRIORITY 3: BRANCH OPERATIONAL BREAKDOWN ───────────────── */}
        {dashTab === "consolidated" && (
          <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
            <Card className="p-5 border-l-4 border-blue-500">
              <h3 className="text-sm font-bold uppercase tracking-wider text-slate-500 mb-4 flex items-center gap-1.5">
                <Factory className="w-4 h-4 text-blue-500" /> B2B Manufacturing Branch
              </h3>
              <div className="space-y-2.5">
                <Row label="WIP Pairs" value={`${stats.b2b.wip} pairs`} />
                <Row label="Dispatched Pairs" value={`${stats.b2b.dispatched} pairs`} />
                <Row label="Active Purchase Orders" value={`${stats.b2b.total_pos} POs (${stats.b2b.pending_pos} pending)`} />
                <Row label="Overdue Production Tasks" value={overdue.length} highlight={overdue.length > 0} />
              </div>
            </Card>

            <Card className="p-5 border-l-4 border-pink-500">
              <h3 className="text-sm font-bold uppercase tracking-wider text-slate-500 mb-4 flex items-center gap-1.5">
                <ShoppingBag className="w-4 h-4 text-pink-500" /> Online Commerce Branch
              </h3>
              <div className="space-y-2.5">
                <Row label="WIP Pairs" value={`${stats.online.wip} pairs`} />
                <Row label="Fulfilled Pairs" value={`${stats.online.dispatched} pairs`} />
                <Row label="Total Ingested Orders" value={`${stats.online.total_orders} orders`} />
                <Row label="Unmatched Style Codes" value={unmatchedStyles.length} highlight={unmatchedStyles.length > 0} />
              </div>
            </Card>
          </div>
        )}

        {/* ── PO EXPIRY & DELIVERY WATCHLIST ───────────────────────────── */}
        {poDeadlineAlerts.length > 0 && (
          <Card className="p-4 sm:p-5 border-l-4 border-rose-500" data-testid="dashboard-po-watchlist">
            <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
              <div className="flex items-center gap-2">
                <AlertTriangle className="w-4 h-4 text-rose-600" />
                <h2 className="text-sm sm:text-base font-bold text-slate-900">
                  PO Delivery &amp; Expiry Watchlist ({poDeadlineAlerts.length})
                </h2>
                {poAlertCounts?.extension_action_required > 0 && (
                  <span className="px-2 py-0.5 rounded bg-rose-600 text-white text-[10px] font-extrabold uppercase animate-pulse">
                    {poAlertCounts.extension_action_required} Need Client Extension
                  </span>
                )}
              </div>
              <Link
                to="/pos?filter=alerts"
                className="text-xs font-bold text-[#C27842] hover:underline"
              >
                Manage All in POs →
              </Link>
            </div>
            <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3">
              {poDeadlineAlerts.slice(0, 6).map((a) => (
                <div
                  key={a.po_id}
                  className={`p-3 rounded-lg border text-xs space-y-1.5 ${
                    a.tier === "expired" || a.extension_action_required
                      ? "bg-rose-50/70 border-rose-300"
                      : a.tier === "critical_today"
                      ? "bg-red-50 border-red-300"
                      : "bg-amber-50/70 border-amber-300"
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-mono font-bold text-slate-900">{a.po_number}</span>
                    <span
                      className={`px-1.5 py-0.5 rounded text-[10px] font-bold uppercase ${
                        a.days_left < 0
                          ? "bg-rose-600 text-white"
                          : a.days_left === 0
                          ? "bg-red-600 text-white animate-pulse"
                          : a.days_left <= 3
                          ? "bg-orange-600 text-white"
                          : "bg-amber-200 text-amber-900"
                      }`}
                    >
                      {a.days_left < 0
                        ? `Expired ${Math.abs(a.days_left)}d`
                        : a.days_left === 0
                        ? "Due TODAY"
                        : `${a.days_left}d left`}
                    </span>
                  </div>
                  <div className="text-slate-600 truncate">{a.client_name} · Due {a.effective_due_date}</div>
                  {a.risk_reason && (
                    <div className="text-[10px] font-semibold text-rose-700">⚠ {a.risk_reason}</div>
                  )}
                  {a.extension_action_required && (
                    <div className="text-[10px] font-extrabold text-rose-700 uppercase">
                      🔔 Action: Contact client to get PO extended
                    </div>
                  )}
                  {a.needs_extension_prompt && (
                    <div className="flex items-center gap-1.5 pt-1">
                      <span className="text-[10px] font-bold text-slate-700">Needs extension?</span>
                      <button
                        type="button"
                        onClick={async () => {
                          await http.post(`/pos/${a.po_id}/extension-response`, { needs_extension: true });
                          const r = await http.get("/pos/deadline-alerts");
                          setPoDeadlineAlerts(r.data?.alerts || []);
                          setPoAlertCounts(r.data?.counts || null);
                        }}
                        className="px-1.5 py-0.5 text-[10px] font-bold bg-rose-600 text-white rounded hover:bg-rose-700"
                      >
                        Yes
                      </button>
                      <button
                        type="button"
                        onClick={async () => {
                          await http.post(`/pos/${a.po_id}/extension-response`, { needs_extension: false, snooze_days: 7 });
                          const r = await http.get("/pos/deadline-alerts");
                          setPoDeadlineAlerts(r.data?.alerts || []);
                          setPoAlertCounts(r.data?.counts || null);
                        }}
                        className="px-1.5 py-0.5 text-[10px] font-bold bg-slate-200 text-slate-800 rounded hover:bg-slate-300"
                      >
                        No
                      </button>
                    </div>
                  )}
                </div>
              ))}
            </div>
          </Card>
        )}

        {/* ── PRIORITY 5: STAGE FUNNEL & INVENTORY / WORKFORCE HEALTH ───── */}
        <div className="grid lg:grid-cols-3 gap-6">
          <Card className="lg:col-span-2 p-4 sm:p-6">
            <div className="flex items-baseline justify-between mb-5">
              <h2 className="text-lg sm:text-xl font-bold">Production Funnel</h2>
              <span className="text-[10px] uppercase tracking-wider text-slate-500 font-bold">Pairs by stage</span>
            </div>
            <div className="space-y-3" data-testid="production-funnel">
              {Object.entries(currentStageCounts).map(([stage, count]) => (
                <div key={stage}>
                  <div className="flex items-baseline justify-between mb-1">
                    <span className="text-xs uppercase tracking-wider font-bold">{STAGE_LABEL[stage] || stage}</span>
                    <span className="font-mono text-sm font-bold">{count}</span>
                  </div>
                  <div className="h-6 bg-slate-100 relative overflow-hidden">
                    <div className="h-full transition-all"
                      style={{ width: `${(count / maxStage) * 100}%`, background: STAGE_COLORS[stage] || "#94A3B8" }} />
                  </div>
                </div>
              ))}
            </div>
          </Card>

          <Card className="p-4 sm:p-6">
            <h2 className="text-lg sm:text-xl font-bold mb-4 flex items-center gap-2"><Clock className="w-4 h-4 text-[#C27842]" /> Factory &amp; Inventory Health</h2>
            <div className="space-y-3 text-sm">
              <Row label="Active Karigars" value={stats.owner_metrics?.active_workers ?? 0} />
              <Row label="Salaried Staff" value={stats.owner_metrics?.active_salaried_staff ?? 0} />
              <Row label="Materials Count" value={stats.materials_count} />
              <Row label="Low Stock Alerts" value={stats.owner_metrics?.low_stock_materials ?? 0} highlight={(stats.owner_metrics?.low_stock_materials ?? 0) > 0} />
              <Row label="Styles Registered" value={stats.styles_count} />
              {dashTab !== "online" && (
                <>
                  <Row label="Total B2B POs" value={stats.total_pos} />
                  <Row label="Overdue B2B Tasks" value={overdue.length} highlight={overdue.length > 0} />
                </>
              )}
              {dashTab !== "b2b" && (
                <>
                  <Row label="Online Orders Count" value={stats.online.total_orders} />
                  <Row label="Online Ingested Pairs" value={stats.online.total_qty} />
                </>
              )}
            </div>
            <div className="mt-6 pt-4 border-t border-slate-200 space-y-2">
              <Link to="/pos" className="block text-xs uppercase tracking-wider font-bold text-[#2563EB] hover:underline">→ Manage Purchase Orders</Link>
              <Link to="/production" className="block text-xs uppercase tracking-wider font-bold text-[#C27842] hover:underline">→ View Production Board</Link>
              <Link to="/payroll" className="block text-xs uppercase tracking-wider font-bold text-purple-700 hover:underline">→ Karigar &amp; Staff Payroll</Link>
              <Link to="/reports" className="block text-xs uppercase tracking-wider font-bold text-[#16A34A] hover:underline">→ View Visual Reports</Link>
            </div>
          </Card>
        </div>

        {/* ── Recent Tables Split ────────────────────────────────── */}
        <div className="grid grid-cols-1 gap-6">
          {/* Recent POs - Show on consolidated / b2b */}
          {dashTab !== "online" && (
            <Card className="overflow-hidden">
              <div className="px-4 sm:px-6 py-4 border-b-2 border-slate-200 flex items-baseline justify-between bg-slate-50">
                <h2 className="text-lg sm:text-xl font-bold text-slate-800">Recent Purchase Orders (B2B)</h2>
                <Link to="/pos" className="text-xs uppercase tracking-wider font-bold text-slate-600 hover:text-[#C27842]">View all →</Link>
              </div>
              <div className="overflow-x-auto">
                <table className="w-full text-sm" data-testid="recent-pos-table">
                  <thead className="bg-slate-100 border-b border-slate-200">
                    <tr className="text-left text-[10px] uppercase tracking-wider text-slate-600">
                      <th className="px-6 py-3 font-bold">PO #</th>
                      <th className="px-6 py-3 font-bold">Client</th>
                      <th className="px-6 py-3 font-bold text-right">Qty</th>
                      <th className="px-6 py-3 font-bold">Delivery</th>
                    </tr>
                  </thead>
                  <tbody>
                    {stats.b2b.recent_pos.length === 0 ? (
                      <tr><td colSpan="4" className="px-6 py-10 text-center text-slate-400">No purchase orders yet.</td></tr>
                    ) : stats.b2b.recent_pos.map((po) => (
                      <tr key={po.id} className="border-b border-slate-100 hover:bg-slate-50">
                        <td className="px-6 py-3 font-mono font-bold text-slate-700">{po.po_number}</td>
                        <td className="px-6 py-3">{po.client_name}</td>
                        <td className="px-6 py-3 text-right font-mono">{po.total_quantity}</td>
                        <td className="px-6 py-3 text-xs text-slate-600">{po.delivery_date || "—"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </Card>
          )}

          {/* Recent Online Orders - Show on consolidated / online */}
          {dashTab !== "b2b" && (
            <Card className="overflow-hidden">
              <div className="px-4 sm:px-6 py-4 border-b-2 border-slate-200 flex items-baseline justify-between bg-slate-50">
                <h2 className="text-lg sm:text-xl font-bold text-slate-800">Recent Marketplace Orders (Online)</h2>
                <Link to="/online-orders" className="text-xs uppercase tracking-wider font-bold text-slate-600 hover:text-[#C27842]">View all →</Link>
              </div>
              <div className="overflow-x-auto">
                <table className="w-full text-sm">
                  <thead className="bg-slate-100 border-b border-slate-200">
                    <tr className="text-left text-[10px] uppercase tracking-wider text-slate-600">
                      <th className="px-6 py-3 font-bold">Order ID</th>
                      <th className="px-6 py-3 font-bold">Channel</th>
                      <th className="px-6 py-3 font-bold">Style</th>
                      <th className="px-6 py-3 font-bold text-right">Qty</th>
                    </tr>
                  </thead>
                  <tbody>
                    {stats.online.recent_orders.length === 0 ? (
                      <tr><td colSpan="4" className="px-6 py-10 text-center text-slate-400">No online orders imported yet.</td></tr>
                    ) : stats.online.recent_orders.map((ord) => (
                      <tr key={ord.id} className="border-b border-slate-100 hover:bg-slate-50">
                        <td className="px-6 py-3 font-mono font-bold text-slate-700">{ord.po_number}</td>
                        <td className="px-6 py-3 uppercase text-xs font-semibold text-slate-600">{ord.channel}</td>
                        <td className="px-6 py-3 font-mono text-xs">{ord.style_code} ({ord.color} · Sz {ord.size})</td>
                        <td className="px-6 py-3 text-right font-mono">{ord.quantity}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </Card>
          )}
        </div>

      </div>
    </div>
  );
}

function Row({ label, value, highlight = false }) {
  return (
    <div className="flex items-baseline justify-between border-b border-dashed border-slate-200 pb-2">
      <span className="text-xs uppercase tracking-wider text-slate-500 font-bold">{label}</span>
      <span className={`font-mono font-bold ${highlight ? "text-red-600 text-lg" : ""}`}>{value}</span>
    </div>
  );
}
