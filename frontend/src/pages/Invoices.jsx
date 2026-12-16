import { useEffect, useMemo, useState } from "react";
import { http, inr, API } from "../lib/api";
import { triggerApiExport } from "../lib/exportUtils";
import ImageViewModal from "../components/ImageViewModal";
import {

  PageHeader,
  Card,
  Badge,
  BtnPrimary,
  BtnSecondary,
  Input,
  PaginationControls,
  usePagination,
} from "../components/ui-kit";
import {
  FileText,
  FileDown,
  Eye,
  X,
  ReceiptIndianRupee,
  ClipboardCheck,
  IndianRupee,
  AlertCircle,
  Trash2,
  Calendar,
  TrendingUp,
  Clock,
  ChevronDown,
  ChevronUp,
  ArrowRight,
  Sparkles,
  CheckCircle2,
  CalendarDays,
  Coins,
  Plus,
  Building2,
  Percent,
  Check,
  Users,
  Maximize2,
  Package,
  Printer,
  Mail,
  Send,
  Paperclip,
  Edit3,
  RotateCcw,
  Ban,
} from "lucide-react";

const STATUS_COLOR = {
  paid: "green",
  partial: "blue",
  overdue: "red",
  pending: "yellow",
};
const PAYMENT_MODES = [
  "Bank Transfer",
  "RTGS",
  "NEFT",
  "Cheque",
  "UPI",
  "Cash",
  "Adjustment",
];

export default function Invoices() {
  const [rows, setRows] = useState([]);
  const [forecast, setForecast] = useState(null);
  const [filter, setFilter] = useState("all");
  const [search, setSearch] = useState("");
  const [view, setView] = useState(null);
  const [grnFor, setGrnFor] = useState(null);
  const [paymentFor, setPaymentFor] = useState(null);
  const [deleteFor, setDeleteFor] = useState(null);
  const [cancelFor, setCancelFor] = useState(null);
  const [cancelling, setCancelling] = useState(false);
  const [creditNoteFor, setCreditNoteFor] = useState(null);
  const [cnSaving, setCnSaving] = useState(false);
  const [showForecast, setShowForecast] = useState(true);
  const [bankAccounts, setBankAccounts] = useState([]);
  const [cashAccounts, setCashAccounts] = useState([]);
  const [styles, setStyles] = useState([]);
  const [showDirectModal, setShowDirectModal] = useState(false);
  const [editingDirectInvoice, setEditingDirectInvoice] = useState(null);
  const [reminderFor, setReminderFor] = useState(null);
  const [showBatchReminderModal, setShowBatchReminderModal] = useState(false);
  const [cleaningDups, setCleaningDups] = useState(false);

  const duplicateSummary = useMemo(() => {
    const counts = {};
    for (const r of rows) {
      const no = String(r.invoice_no || "").trim();
      if (!no) continue;
      counts[no] = (counts[no] || 0) + 1;
    }
    const entries = Object.entries(counts).filter(([, c]) => c > 1);
    return {
      numbers: entries.map(([no, c]) => `${no} (×${c})`),
      extraCount: entries.reduce((s, [, c]) => s + (c - 1), 0),
    };
  }, [rows]);

  const handleCleanupDuplicates = async () => {
    if (!window.confirm(`Clean up ${duplicateSummary.extraCount} duplicate invoice record(s)? The canonical original of each invoice number will be kept.`)) {
      return;
    }
    setCleaningDups(true);
    try {
      const res = await http.post("/admin/deduplicate-invoices");
      alert(`Cleaned up ${res.data?.voided_duplicate_count || 0} duplicate invoice(s): ${(res.data?.cleaned_invoice_numbers || []).join(", ")}`);
      await load();
    } catch (e) {
      alert("Duplicate cleanup failed: " + (e.response?.data?.detail || e.message));
    } finally {
      setCleaningDups(false);
    }
  };

  const load = async () => {
    try {
      const [{ data: invData }, { data: forecastData }, bankRes, cashRes, stylesRes] = await Promise.all([
        http.get("/invoices"),
        http.get("/invoices/cash-forecast").catch(() => ({ data: null })),
        http.get("/banking/accounts", { params: { active: true } }).catch(() => ({ data: [] })),
        http.get("/banking/cash-accounts").catch(() => ({ data: [] })),
        http.get("/styles").catch(() => ({ data: [] })),
      ]);
      setRows(invData || []);
      setForecast(forecastData || null);
      setStyles(Array.isArray(stylesRes?.data) ? stylesRes.data : []);
      setBankAccounts(Array.isArray(bankRes?.data) ? bankRes.data : bankRes?.data?.items || []);
      setCashAccounts(
        Array.isArray(cashRes?.data?.cash_accounts)
          ? cashRes.data.cash_accounts
          : Array.isArray(cashRes?.data?.items)
          ? cashRes.data.items
          : Array.isArray(cashRes?.data)
          ? cashRes.data
          : []
      );
    } catch (err) {
      console.error("Failed to load invoices or forecast", err);
    }
  };

  const styleByCode = useMemo(() => {
    const m = {};
    for (const s of styles) {
      if (s.code) m[s.code] = s;
    }
    return m;
  }, [styles]);
  useEffect(() => {
    load();
  }, []);

  const filtered = rows.filter((r) => {
    if (filter === "grn_recorded") {
      if (!r.grn_recorded && !r.grn_date) return false;
    } else if (filter === "awaiting_grn") {
      if (r.grn_recorded || r.grn_date) return false;
    } else if (filter === "credit_notes") {
      if (!(r.credit_note_total > 0 || r.sales_return_recorded)) return false;
    } else if (filter !== "all" && r.status !== filter) {
      return false;
    }
    if (search) {
      const q = search.toLowerCase();
      if (
        !`${r.invoice_no} ${r.client_name} ${r.po_number} ${r.grn_no || ""} ${r.grn_date || ""}`
          .toLowerCase()
          .includes(q)
      )
        return false;
    }
    return true;
  });

  const overdue = rows.filter((r) => r.status === "overdue");
  const partial = rows.filter((r) => r.status === "partial");
  const paid = rows.filter((r) => r.status === "paid");
  const pending = rows.filter((r) => r.status === "pending");
  const grnRecorded = rows.filter((r) => r.grn_recorded || r.grn_date);
  const awaitingGrn = rows.filter((r) => !r.grn_recorded && !r.grn_date);
  const totalOutstanding = rows.reduce((s, r) => s + (r.outstanding || 0), 0);

  const {
    paginatedItems: paginatedInvoices,
    paginationProps: invoicePaginationProps,
  } = usePagination(filtered, {
    initialPageSize: 25,
    pageSizeOptions: [10, 25, 50, 100],
    testIdPrefix: "invoices-pagination",
  });

  const openInvoice = async (id) => {
    const { data } = await http.get(`/invoices/${id}`);
    setView(data);
  };

  return (
    <div>
      <PageHeader
        title="Invoices"
        subtitle="Accounts / Receivables"
        testId="invoices-header"
        action={
          <div className="flex items-center gap-2">
            <button
              onClick={() => window.print()}
              className="flex items-center gap-1.5 px-3 py-2 text-xs font-bold uppercase tracking-wider bg-white border-2 border-slate-300 hover:border-slate-900 transition-colors shadow-sm text-slate-700"
              title="Print Ledger"
            >
              <Printer className="w-3.5 h-3.5" />
              <span>Print</span>
            </button>
            <div className="flex items-center gap-1">
              <button
                data-testid="invoices-export-btn"
                onClick={() =>
                  triggerApiExport(
                    "/invoices/export",
                    {
                      status: filter !== "all" ? filter : undefined,
                      search: search || undefined,
                      format: "xlsx",
                    },
                    `SSK_Invoices_${filter || "all"}.xlsx`
                  )
                }
                className="flex items-center gap-1.5 px-3 py-2 text-xs font-bold uppercase tracking-wider bg-white border-2 border-slate-300 hover:border-slate-900 transition-colors shadow-sm text-slate-700"
                title="Export current invoice register to Excel (.xlsx)"
              >
                <FileDown className="w-3.5 h-3.5 text-emerald-600" />
                <span>Export {filter === "overdue" ? "Overdue" : "Invoices"} (Excel)</span>
              </button>
              <button
                data-testid="invoices-export-csv-btn"
                onClick={() =>
                  triggerApiExport(
                    "/invoices/export",
                    {
                      status: filter !== "all" ? filter : undefined,
                      search: search || undefined,
                      format: "csv",
                    },
                    `SSK_Invoices_${filter || "all"}.csv`
                  )
                }
                className="px-2.5 py-2 text-xs font-bold uppercase tracking-wider bg-white border-2 border-slate-300 hover:border-slate-900 transition-colors shadow-sm text-slate-700"
                title="Export current invoice register to CSV"
              >
                CSV
              </button>
            </div>
            <BtnPrimary
              onClick={() => setShowDirectModal(true)}
              data-testid="btn-create-direct-invoice"
              className="bg-[#16A34A] border-[#16A34A] hover:bg-[#0F7A36] flex items-center gap-2 shadow-sm font-semibold"
            >
              <Plus className="w-4 h-4" />
              Create Direct Invoice
            </BtnPrimary>
            <a
              href="/gmail-inbox"
              data-testid="btn-gmail-inbox"
              className="inline-flex items-center gap-1.5 px-3 py-2 text-xs font-bold uppercase tracking-wider bg-purple-50 text-purple-900 border-2 border-purple-300 hover:bg-purple-100 transition-colors shadow-sm"
              title="Automate GRN and client payment recording directly from your Gmail inbox"
            >
              <Mail className="w-3.5 h-3.5 text-purple-700" />
              <span>Gmail Automation</span>
            </a>
          </div>
        }
      />
      <div className="p-2 sm:p-4 lg:p-8 space-y-5">
        {overdue.length > 0 && (
          <Card
            className="bg-red-50 border-2 border-red-300 px-4 py-3 flex flex-wrap items-center justify-between gap-3"
            data-testid="overdue-banner"
          >
            <div className="flex items-center gap-3">
              <AlertCircle className="w-5 h-5 text-red-600 flex-shrink-0" />
              <div>
                <div className="font-bold text-red-700 text-sm">
                  {overdue.length} invoice{overdue.length > 1 ? "s" : ""}{" "}
                  overdue ·{" "}
                  {inr(overdue.reduce((s, r) => s + r.outstanding, 0))} pending
                </div>
                <div className="text-xs text-red-600">
                  Payment terms exceeded — chase up with client.
                </div>
              </div>
            </div>
            <div className="flex items-center gap-2">
              <button
                data-testid="batch-remind-overdue-banner-btn"
                onClick={() => setShowBatchReminderModal(true)}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-bold uppercase tracking-wider rounded bg-[#0F172A] text-white hover:bg-slate-800 shadow-sm transition-colors"
                title="Send consolidated payment reminders for all overdue invoices grouped by client"
              >
                <Mail className="w-3.5 h-3.5 text-amber-400" />
                <span>Remind Overdue ({overdue.length})</span>
              </button>
              <button
                data-testid="export-overdue-banner-btn"
                onClick={() =>
                  triggerApiExport(
                    "/invoices/export",
                    { status: "overdue", format: "xlsx" },
                    "SSK_Overdue_Invoices.xlsx"
                  )
                }
                className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-bold uppercase tracking-wider rounded bg-red-600 text-white hover:bg-red-700 shadow-sm transition-colors"
                title="Export Overdue Invoices to Excel (.xlsx)"
              >
                <FileDown className="w-3.5 h-3.5" />
                <span>Export Overdue (Excel)</span>
              </button>
              <button
                data-testid="export-overdue-csv-banner-btn"
                onClick={() =>
                  triggerApiExport(
                    "/invoices/export",
                    { status: "overdue", format: "csv" },
                    "SSK_Overdue_Invoices.csv"
                  )
                }
                className="inline-flex items-center gap-1 px-2.5 py-1.5 text-xs font-bold uppercase tracking-wider rounded bg-white text-red-700 border border-red-300 hover:bg-red-50 transition-colors"
                title="Export Overdue Invoices to CSV"
              >
                CSV
              </button>
              <button
                onClick={() => setFilter("overdue")}
                className="text-xs uppercase tracking-wider font-bold text-red-700 hover:underline ml-2"
              >
                View overdue →
              </button>
            </div>
          </Card>
        )}

        {/* Duplicate Invoice Alert Banner */}
        {duplicateSummary.extraCount > 0 && (
          <Card className="p-4 border-l-4 border-red-600 bg-red-50 flex flex-wrap items-center justify-between gap-3" data-testid="duplicate-invoice-banner">
            <div className="flex items-start gap-2.5 text-sm text-red-900">
              <AlertCircle className="w-5 h-5 text-red-600 shrink-0 mt-0.5" />
              <div>
                <div className="font-bold">
                  Duplicate Invoice Numbers Detected ({duplicateSummary.extraCount} duplicate row{duplicateSummary.extraCount > 1 ? "s" : ""})
                </div>
                <div className="text-xs text-red-800 mt-0.5">
                  Conflicting invoice numbers: <strong>{duplicateSummary.numbers.join(", ")}</strong>
                </div>
              </div>
            </div>
            <BtnPrimary
              onClick={handleCleanupDuplicates}
              disabled={cleaningDups}
              data-testid="cleanup-duplicates-btn"
              className="bg-red-700 border-red-700 hover:bg-red-800 text-xs"
            >
              {cleaningDups ? "Cleaning up..." : "Clean Up Duplicates"}
            </BtnPrimary>
          </Card>
        )}

        <div className="grid grid-cols-2 md:grid-cols-5 gap-3">
          <Tile
            label="Total"
            value={rows.length}
            sub={inr(rows.reduce((s, r) => s + (r.net_amount || 0), 0))}
            active={filter === "all"}
            onClick={() => setFilter("all")}
            testId="tile-all"
          />
          <Tile
            label="Pending"
            value={pending.length}
            sub={inr(pending.reduce((s, r) => s + r.outstanding, 0))}
            accent="#F59E0B"
            active={filter === "pending"}
            onClick={() => setFilter("pending")}
            testId="tile-pending"
          />
          <Tile
            label="Partial"
            value={partial.length}
            sub={inr(partial.reduce((s, r) => s + r.outstanding, 0))}
            accent="#2563EB"
            active={filter === "partial"}
            onClick={() => setFilter("partial")}
            testId="tile-partial"
          />
          <Tile
            label="Overdue"
            value={overdue.length}
            sub={inr(overdue.reduce((s, r) => s + r.outstanding, 0))}
            accent="#DC2626"
            active={filter === "overdue"}
            onClick={() => setFilter("overdue")}
            testId="tile-overdue"
          />
          <Tile
            label="Paid"
            value={paid.length}
            sub={inr(paid.reduce((s, r) => s + (r.net_amount || 0), 0))}
            accent="#16A34A"
            active={filter === "paid"}
            onClick={() => setFilter("paid")}
            testId="tile-paid"
          />
        </div>

        {/* Weekly Cash Inflow Forecast & Vendor Payment Schedule */}
        {forecast && (
          <WeeklyCashInflowForecast
            forecast={forecast}
            onSelectInvoice={(invId) => openInvoice(invId)}
            onRecordGRN={(invSummary) => {
              const fullRow = rows.find((r) => r.id === invSummary.id) || invSummary;
              setGrnFor(fullRow);
            }}
          />
        )}

        <Card className="overflow-hidden" data-testid="invoices-card">
          <div className="px-5 py-3 border-b-2 border-slate-200 flex flex-col md:flex-row md:items-center justify-between gap-3">
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="text-sm font-bold uppercase tracking-wider flex items-center gap-2 mr-2">
                <FileText className="w-4 h-4 text-[#C27842]" />
                Invoices
                <span className="text-slate-500 font-mono ml-1">
                  ({filtered.length})
                </span>
              </h2>

              <div className="flex flex-wrap items-center gap-1.5 text-xs">
                <button
                  onClick={() => setFilter("all")}
                  className={`px-2.5 py-1 rounded font-semibold transition-colors ${
                    filter === "all"
                      ? "bg-slate-900 text-white"
                      : "bg-slate-100 text-slate-700 hover:bg-slate-200"
                  }`}
                >
                  All ({rows.length})
                </button>
                <button
                  onClick={() => setFilter("grn_recorded")}
                  className={`px-2.5 py-1 rounded font-semibold flex items-center gap-1 transition-colors ${
                    filter === "grn_recorded"
                      ? "bg-purple-700 text-white"
                      : "bg-purple-50 text-purple-800 border border-purple-200 hover:bg-purple-100"
                  }`}
                >
                  <ClipboardCheck className="w-3.5 h-3.5" />
                  GRN Recorded ({grnRecorded.length})
                </button>
                <button
                  onClick={() => setFilter("awaiting_grn")}
                  className={`px-2.5 py-1 rounded font-semibold flex items-center gap-1 transition-colors ${
                    filter === "awaiting_grn"
                      ? "bg-amber-600 text-white"
                      : "bg-amber-50 text-amber-800 border border-amber-200 hover:bg-amber-100"
                  }`}
                >
                  <Clock className="w-3.5 h-3.5" />
                  Awaiting GRN ({awaitingGrn.length})
                </button>
                <button
                  onClick={() => setFilter("overdue")}
                  className={`px-2.5 py-1 rounded font-semibold transition-colors ${
                    filter === "overdue"
                      ? "bg-red-600 text-white"
                      : "bg-red-50 text-red-700 border border-red-200 hover:bg-red-100"
                  }`}
                >
                  Overdue ({overdue.length})
                </button>
                <button
                  onClick={() => setFilter("paid")}
                  className={`px-2.5 py-1 rounded font-semibold transition-colors ${
                    filter === "paid"
                      ? "bg-green-600 text-white"
                      : "bg-green-50 text-green-700 border border-green-200 hover:bg-green-100"
                  }`}
                >
                  Paid ({paid.length})
                </button>
                <button
                  onClick={() => setFilter("credit_notes")}
                  className={`px-2.5 py-1 rounded font-semibold flex items-center gap-1 transition-colors ${
                    filter === "credit_notes"
                      ? "bg-rose-600 text-white"
                      : "bg-rose-50 text-rose-700 border border-rose-200 hover:bg-rose-100"
                  }`}
                >
                  <RotateCcw className="w-3 h-3" />
                  Credit Notes ({rows.filter((r) => r.credit_note_total > 0 || r.sales_return_recorded).length})
                </button>
              </div>
            </div>

            <input
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Search invoice / PO / client / GRN"
              data-testid="invoices-search"
              className="border-2 border-slate-300 px-3 py-1.5 text-sm focus:border-[#C27842] outline-none w-full md:w-72"
            />
          </div>
          <div className="overflow-x-auto">
            <table className="w-full text-sm" data-testid="invoices-table">
              <thead className="bg-slate-50 border-b border-slate-200 sticky top-0 z-20">
                <tr className="text-left text-[10px] uppercase tracking-wider text-slate-600">
                  <th className="px-4 py-2.5 font-bold sticky left-0 z-30 bg-slate-50 border-r border-slate-200 whitespace-nowrap">Invoice #</th>
                  <th className="px-4 py-2.5 font-bold whitespace-nowrap">Date</th>
                  <th className="px-4 py-2.5 font-bold whitespace-nowrap">Client</th>
                  <th className="px-4 py-2.5 font-bold whitespace-nowrap">PO #</th>
                  <th className="px-4 py-2.5 font-bold text-right whitespace-nowrap">Amount</th>
                  <th className="px-4 py-2.5 font-bold text-right whitespace-nowrap">Received</th>
                  <th className="px-4 py-2.5 font-bold text-right whitespace-nowrap">
                    Outstanding
                  </th>
                  <th className="px-4 py-2.5 font-bold whitespace-nowrap">GRN Status</th>
                  <th className="px-4 py-2.5 font-bold whitespace-nowrap">Due (45d)</th>
                  <th className="px-4 py-2.5 font-bold whitespace-nowrap">Status</th>
                  <th className="px-4 py-2.5 font-bold text-right whitespace-nowrap">Actions</th>
                </tr>
              </thead>
              <tbody>
                {filtered.length === 0 ? (
                  <tr>
                    <td
                      colSpan="11"
                      className="text-center text-slate-400 py-12 text-sm"
                    >
                      No invoices match.
                    </td>
                  </tr>
                ) : (
                  paginatedInvoices.map((r) => (
                    <tr
                      key={r.id}
                      className="group border-b border-slate-100 hover:bg-slate-50/90 transition-colors"
                      data-testid={`invoice-row-${r.invoice_no}`}
                    >
                      <td className="px-4 py-2.5 font-mono font-bold text-slate-900 whitespace-nowrap sticky left-0 z-10 bg-white group-hover:bg-slate-50 border-r border-slate-100">
                        {r.invoice_no}
                      </td>
                      <td className="px-4 py-2.5 font-mono text-xs text-slate-600 whitespace-nowrap">
                        {r.invoice_date}
                      </td>
                      <td className="px-4 py-2.5 text-xs font-medium text-slate-800 min-w-[140px] max-w-[190px] truncate" title={r.client_name}>
                        {r.client_name}
                      </td>
                      <td className="px-4 py-2.5 font-mono text-xs text-slate-700 whitespace-nowrap">
                        {r.po_number || (r.po_numbers || []).join(", ")}
                      </td>
                      <td className="px-4 py-2.5 text-right font-mono tabular-nums whitespace-nowrap">
                        {inr(r.net_amount || 0)}
                      </td>

                      <td className="px-4 py-2.5 text-right font-mono tabular-nums text-[#16A34A] whitespace-nowrap">
                        {inr(r.received_amount || 0)}
                      </td>
                      <td className="px-4 py-2.5 text-right font-mono tabular-nums font-bold whitespace-nowrap">
                        {inr(r.outstanding || 0)}
                      </td>
                      <td className="px-4 py-2 whitespace-nowrap">
                        {r.grn_recorded || r.grn_date ? (
                          <div>
                            <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded text-[10px] font-bold bg-purple-100 text-purple-900 border border-purple-300">
                              <ClipboardCheck className="w-3.5 h-3.5 text-purple-700" />
                              GRN Recorded
                            </span>
                            <div className="text-[10px] font-mono text-purple-700 mt-0.5">
                              {r.grn_date} {r.grn_no ? `· ${r.grn_no}` : ""}
                            </div>
                            {r.credit_note_total > 0 && (
                              <div className="mt-1 inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-rose-50 border border-rose-200 text-rose-700 text-[10px] font-mono font-bold">
                                <RotateCcw className="w-2.5 h-2.5" />
                                CN: {inr(r.credit_note_total)}
                              </div>
                            )}
                          </div>
                        ) : (
                          <div>
                            <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded text-[10px] font-semibold bg-amber-50 text-amber-800 border border-amber-200">
                              <Clock className="w-3.5 h-3.5 text-amber-600" />
                              Awaiting GRN
                            </span>
                          </div>
                        )}
                      </td>
                      <td className="px-4 py-2 text-xs whitespace-nowrap">
                        {r.due_date ? (
                          <>
                            <span
                              className={
                                r.status === "overdue"
                                  ? "text-red-600 font-bold font-mono"
                                  : "text-slate-800 font-bold font-mono"
                              }
                            >
                              {r.due_date}
                            </span>
                            <div className="flex flex-wrap items-center gap-1 mt-0.5">
                              {r.status !== "paid" && r.days_to_due != null && (
                                <span
                                  className={`text-[10px] font-semibold ${r.days_to_due < 0 ? "text-red-600 font-bold" : r.days_to_due < 7 ? "text-amber-600" : "text-slate-500"}`}
                                >
                                  {r.days_to_due < 0
                                    ? `${-r.days_to_due}d overdue`
                                    : `${r.days_to_due}d to go`}
                                </span>
                              )}
                              {r.last_reminder_sent_at && (
                                <span
                                  className="inline-flex items-center gap-0.5 text-[9px] font-bold text-blue-700 bg-blue-50 border border-blue-200 px-1 py-0.5 rounded"
                                  title={`Reminder sent ${new Date(r.last_reminder_sent_at).toLocaleDateString()} to ${r.last_reminder_sent_to || 'client'}`}
                                >
                                  <Mail className="w-2.5 h-2.5 text-blue-600" />
                                  {r.reminder_count > 1 ? `${r.reminder_count}x sent` : "Sent"}
                                </span>
                              )}
                            </div>
                          </>
                        ) : (
                          <div className="text-[10px] text-slate-400">
                            {r.payment_terms_days || 45}d from GRN
                          </div>
                        )}
                      </td>
                      <td className="px-4 py-2">
                        <Badge color={STATUS_COLOR[r.status] || "yellow"}>
                          {r.status}
                        </Badge>
                      </td>
                      <td className="px-4 py-2.5 text-right whitespace-nowrap">
                        <div className="inline-flex items-center justify-end gap-0.5">
                        <button
                          onClick={() => openInvoice(r.id)}
                          className="text-slate-600 hover:text-[#2563EB] hover:bg-blue-50 p-1.5 rounded-lg transition-colors"
                          title="View Invoice"
                          data-testid={`inv-view-${r.invoice_no}`}
                        >
                          <Eye className="w-4 h-4" />
                        </button>
                        <a
                          href={`${API}/invoices/${r.id}/file?token=${localStorage.getItem('token') || ''}`}
                          target="_blank"
                          rel="noreferrer"
                          className="text-slate-600 hover:text-[#C27842] hover:bg-amber-50 p-1.5 rounded-lg inline-block transition-colors"
                          title="Download PDF"
                          data-testid={`inv-download-${r.invoice_no}`}
                        >

                          <FileDown className="w-4 h-4" />
                        </a>
                        {r.status === "overdue" && (
                          <button
                            onClick={() => setReminderFor(r)}
                            className={`p-1.5 rounded inline-block transition-colors ${
                              r.last_reminder_sent_at
                                ? "text-blue-700 bg-blue-50 hover:bg-blue-100 border border-blue-200"
                                : "text-red-600 hover:text-red-700 hover:bg-red-50 border border-red-200"
                            }`}
                            title={
                              r.last_reminder_sent_at
                                ? `Reminder sent ${new Date(r.last_reminder_sent_at).toLocaleDateString()} (Total: ${r.reminder_count || 1}). Click to send another.`
                                : "Send Overdue Payment Reminder via Gmail"
                            }
                            data-testid={`inv-reminder-${r.invoice_no}`}
                          >
                            <Mail className="w-4 h-4 text-red-600" />
                          </button>
                        )}
                        {r.status !== "paid" && (
                          <>
                            <button
                              onClick={() => setGrnFor(r)}
                              className={`p-1.5 rounded inline-block ${
                                r.grn_recorded || r.grn_date
                                  ? "text-purple-700 bg-purple-50 hover:bg-purple-100 border border-purple-200"
                                  : "text-slate-600 hover:text-[#7C3AED]"
                              }`}
                              title={r.grn_recorded || r.grn_date ? "GRN Recorded: click to view or add details" : "Record GRN"}
                              data-testid={`inv-grn-${r.invoice_no}`}
                            >
                              <ClipboardCheck className="w-4 h-4" />
                            </button>
                            <button
                              onClick={() => setPaymentFor(r)}
                              className="text-slate-600 hover:text-[#16A34A] p-1.5"
                              title="Record Payment"
                              data-testid={`inv-payment-${r.invoice_no}`}
                            >
                              <IndianRupee className="w-4 h-4" />
                            </button>
                          </>
                        )}
                        {r.is_direct_invoice && (() => {
                          const createdMs = r.created_at ? new Date(r.created_at).getTime() : 0;
                          const canEdit72h = createdMs > 0 && (Date.now() - createdMs) <= 72 * 3600 * 1000;
                          if (!canEdit72h) return null;
                          return (
                            <button
                              onClick={() => setEditingDirectInvoice(r)}
                              className="text-slate-600 hover:text-blue-600 hover:bg-blue-50 p-1.5 rounded-lg transition-colors"
                              title="Edit Direct Invoice (within 72h window)"
                              data-testid={`inv-edit-${r.invoice_no}`}
                            >
                              <Edit3 className="w-4 h-4" />
                            </button>
                          );
                        })()}
                        <span className="w-px h-4 bg-slate-200 mx-1 inline-block" />
                        <button
                          onClick={async () => {
                            let existingCns = [];
                            try {
                              const res = await http.get(`/invoices/${r.id}/credit-notes`);
                              existingCns = res.data || [];
                            } catch {}
                            const baseLines = (r.line_items && r.line_items.length > 0 ? r.line_items : []).map((li) => ({
                              style_code: li.style_code || "",
                              color: li.color || "",
                              size: li.size || "",
                              invoiced_qty: Number(li.quantity || 0),
                              return_qty: 0,
                              rate: Number(li.unit_price || li.rate || 0),
                              gst_rate: Number(li.gst_rate ?? r.gst_rate ?? 5),
                            }));
                            if (baseLines.length === 0) {
                              baseLines.push({
                                style_code: "RETURN",
                                color: "",
                                size: "",
                                invoiced_qty: 0,
                                return_qty: 0,
                                rate: 0,
                                gst_rate: Number(r.gst_rate ?? 5),
                              });
                            }
                            setCreditNoteFor({
                              inv: r,
                              existingCns,
                              return_date: new Date().toISOString().slice(0, 10),
                              reason: "Goods Returned (Sales Return)",
                              restock_fg: true,
                              notes: "",
                              items: baseLines,
                            });
                          }}
                          className="text-slate-600 hover:text-rose-600 p-1.5"
                          title="Sales Return / Issue GST Credit Note"
                          data-testid={`inv-credit-note-${r.invoice_no}`}
                        >
                          <RotateCcw className="w-4 h-4" />
                        </button>
                        {!(r.grn_recorded || r.grn_date) && (() => {
                          if (r.is_direct_invoice) {
                            const createdMs = r.created_at ? new Date(r.created_at).getTime() : 0;
                            const canDelete72h = createdMs > 0 && (Date.now() - createdMs) <= 72 * 3600 * 1000;
                            if (!canDelete72h) return null;
                            return (
                              <button
                                onClick={() => setDeleteFor(r)}
                                className="text-slate-600 hover:text-red-600 hover:bg-red-50 p-1.5 rounded-lg transition-colors"
                                title="Delete Direct Invoice (within 72h window)"
                                data-testid={`inv-delete-${r.invoice_no}`}
                              >
                                <Trash2 className="w-4 h-4" />
                              </button>
                            );
                          }
                          return (
                            <button
                              onClick={() => setCancelFor(r)}
                              className="text-slate-600 hover:text-amber-700 hover:bg-amber-50 p-1.5 rounded-lg transition-colors"
                              title="Cancel Kanban Invoice (reverts job to QC & Pack)"
                              data-testid={`inv-cancel-${r.invoice_no}`}
                            >
                              <Ban className="w-4 h-4" />
                            </button>
                          );
                        })()}
                        </div>
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
              {filtered.length > 0 && (
                <tfoot className="bg-slate-900 text-white">
                  <tr>
                    <td
                      colSpan="4"
                      className="px-4 py-2.5 text-[10px] uppercase tracking-wider font-bold text-[#C27842]"
                    >
                      Filter totals
                    </td>
                    <td className="px-4 py-2.5 text-right font-mono font-bold">
                      {inr(
                        filtered.reduce((s, r) => s + (r.net_amount || 0), 0),
                      )}
                    </td>
                    <td className="px-4 py-2.5 text-right font-mono font-bold text-[#16A34A]">
                      {inr(
                        filtered.reduce(
                          (s, r) => s + (r.received_amount || 0),
                          0,
                        ),
                      )}
                    </td>
                    <td className="px-4 py-2.5 text-right font-mono font-bold text-[#C27842]">
                      {inr(
                        filtered.reduce((s, r) => s + (r.outstanding || 0), 0),
                      )}
                    </td>
                    <td
                      colSpan="4"
                      className="px-4 py-2.5 text-right font-mono text-xs text-slate-300"
                    >
                      Grand Total Outstanding ·{" "}
                      <b className="text-white">{inr(totalOutstanding)}</b>
                    </td>
                  </tr>
                </tfoot>
              )}
            </table>
          </div>
          <div className="px-5 py-3 bg-white border-t border-slate-200">
            <PaginationControls {...invoicePaginationProps} />
          </div>
        </Card>
      </div>

      {creditNoteFor && (() => {
        const cnSubtotal = creditNoteFor.items.reduce(
          (s, it) => s + (Number(it.return_qty) || 0) * (Number(it.rate) || 0),
          0
        );
        const cnTax = creditNoteFor.items.reduce(
          (s, it) =>
            s + (Number(it.return_qty) || 0) * (Number(it.rate) || 0) * ((Number(it.gst_rate) || 0) / 100),
          0
        );
        const cnTotal = cnSubtotal + cnTax;
        return (
          <div className="fixed inset-0 z-50 bg-black/50 flex items-center justify-center p-4" data-testid="credit-note-modal">
            <div className="bg-white border-2 border-slate-900 rounded-xl shadow-2xl max-w-2xl w-full p-5 space-y-4 max-h-[90vh] overflow-y-auto">
              <div className="flex items-center justify-between border-b border-slate-200 pb-2">
                <div>
                  <h3 className="font-bold text-sm text-slate-900">
                    GST Credit Note / Sales Return — {creditNoteFor.inv.invoice_no}
                  </h3>
                  <p className="text-[11px] text-slate-500">
                    {creditNoteFor.inv.client_name} · Invoice Total: {inr(creditNoteFor.inv.grand_total)} · Outstanding: {inr(creditNoteFor.inv.outstanding)}
                  </p>
                </div>
                <button onClick={() => setCreditNoteFor(null)} className="text-slate-400 hover:text-slate-700">
                  ✕
                </button>
              </div>

              {creditNoteFor.existingCns?.length > 0 && (
                <div className="bg-slate-50 border border-slate-200 rounded-lg p-3 space-y-1.5 text-xs">
                  <div className="font-bold text-slate-700 uppercase text-[10px] tracking-wider">
                    Issued Credit Notes ({creditNoteFor.existingCns.length})
                  </div>
                  {creditNoteFor.existingCns.map((cn) => (
                    <div key={cn.id} className="flex items-center justify-between font-mono text-[11px] bg-white px-2.5 py-1.5 rounded border border-slate-200">
                      <span className="font-bold text-rose-700">{cn.credit_note_no}</span>
                      <span className="text-slate-600">{cn.return_date} · {cn.reason}</span>
                      <span className="font-bold text-slate-900">{inr(cn.total_credit_amount)}</span>
                    </div>
                  ))}
                </div>
              )}

              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 text-xs">
                <Input
                  label="Return / Credit Note Date"
                  type="date"
                  value={creditNoteFor.return_date}
                  onChange={(e) => setCreditNoteFor((c) => ({ ...c, return_date: e.target.value }))}
                />
                <Input
                  label="Return Reason (GST Section 34)"
                  value={creditNoteFor.reason}
                  onChange={(e) => setCreditNoteFor((c) => ({ ...c, reason: e.target.value }))}
                  placeholder="e.g. Goods Returned / Quality Rejection"
                />
              </div>

              <div className="border border-slate-200 rounded-lg overflow-x-auto">
                <table className="w-full text-xs">
                  <thead className="bg-slate-50 border-b border-slate-200 text-[10px] uppercase text-slate-600 font-bold">
                    <tr>
                      <th className="px-3 py-2 text-left">Style / Color / Size</th>
                      <th className="px-2 py-2 text-right">Invoiced</th>
                      <th className="px-2 py-2 text-right w-24">Return Qty</th>
                      <th className="px-2 py-2 text-right w-24">Rate (₹)</th>
                      <th className="px-2 py-2 text-right w-16">GST %</th>
                      <th className="px-3 py-2 text-right">Total</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-100 font-mono">
                    {creditNoteFor.items.map((it, idx) => {
                      const lineVal = (Number(it.return_qty) || 0) * (Number(it.rate) || 0) * (1 + (Number(it.gst_rate) || 0) / 100);
                      return (
                        <tr key={idx}>
                          <td className="px-3 py-1.5">
                            <div className="font-bold text-slate-900">{it.style_code || "Item"}</div>
                            <div className="text-[10px] text-slate-500">
                              {[it.color, it.size ? `Size ${it.size}` : ""].filter(Boolean).join(" · ") || "—"}
                            </div>
                          </td>
                          <td className="px-2 py-1.5 text-right text-slate-500">{it.invoiced_qty || "—"}</td>
                          <td className="px-2 py-1.5">
                            <input
                              type="number"
                              min="0"
                              max={it.invoiced_qty > 0 ? it.invoiced_qty : undefined}
                              value={it.return_qty}
                              onChange={(e) => {
                                const val = e.target.value;
                                setCreditNoteFor((c) => ({
                                  ...c,
                                  items: c.items.map((row, i) => (i === idx ? { ...row, return_qty: val } : row)),
                                }));
                              }}
                              data-testid={`cn-return-qty-${idx}`}
                              className="w-full px-2 py-1 border border-slate-300 rounded text-right bg-white font-bold"
                            />
                          </td>
                          <td className="px-2 py-1.5">
                            <input
                              type="number"
                              min="0"
                              step="0.01"
                              value={it.rate}
                              onChange={(e) => {
                                const val = e.target.value;
                                setCreditNoteFor((c) => ({
                                  ...c,
                                  items: c.items.map((row, i) => (i === idx ? { ...row, rate: val } : row)),
                                }));
                              }}
                              className="w-full px-2 py-1 border border-slate-300 rounded text-right bg-white"
                            />
                          </td>
                          <td className="px-2 py-1.5 text-right text-slate-600">{it.gst_rate}%</td>
                          <td className="px-3 py-1.5 text-right font-bold text-rose-700">{inr(lineVal)}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>

              <div className="flex flex-wrap items-center justify-between gap-3 bg-slate-50 border border-slate-200 rounded-lg p-3 text-xs">
                <label className="flex items-center gap-2 cursor-pointer text-slate-700">
                  <input
                    type="checkbox"
                    checked={creditNoteFor.restock_fg}
                    onChange={(e) => setCreditNoteFor((c) => ({ ...c, restock_fg: e.target.checked }))}
                    className="rounded border-slate-300 text-[#C27842]"
                  />
                  <span>Restock returned pairs into Finished Goods inventory</span>
                </label>
                <div className="text-right font-mono space-y-0.5">
                  <div className="text-slate-600">Taxable: {inr(cnSubtotal)} · GST: {inr(cnTax)}</div>
                  <div className="text-sm font-extrabold text-rose-700">Credit Note Total: {inr(cnTotal)}</div>
                </div>
              </div>

              <div className="flex justify-end gap-2 pt-2 border-t border-slate-200">
                <BtnSecondary onClick={() => setCreditNoteFor(null)} disabled={cnSaving}>
                  Cancel
                </BtnSecondary>
                <BtnPrimary
                  disabled={cnSaving || cnTotal <= 0}
                  data-testid="confirm-issue-credit-note-btn"
                  onClick={async () => {
                    try {
                      setCnSaving(true);
                      await http.post(`/invoices/${creditNoteFor.inv.id}/credit-note`, {
                        return_date: creditNoteFor.return_date,
                        reason: creditNoteFor.reason,
                        restock_fg: creditNoteFor.restock_fg,
                        notes: creditNoteFor.notes,
                        items: creditNoteFor.items.filter((i) => Number(i.return_qty) > 0),
                      });
                      setCreditNoteFor(null);
                      await load();
                    } catch (err) {
                      alert(err?.response?.data?.detail || "Failed to issue GST Credit Note");
                    } finally {
                      setCnSaving(false);
                    }
                  }}
                >
                  {cnSaving ? "Issuing..." : "Issue GST Credit Note"}
                </BtnPrimary>
              </div>
            </div>
          </div>
        );
      })()}

      {cancelFor && (
        <div className="fixed inset-0 z-50 bg-black/50 flex items-center justify-center p-4" data-testid="cancel-invoice-modal">
          <div className="bg-white border-2 border-slate-900 rounded-xl shadow-2xl max-w-md w-full p-5 space-y-4">
            <div className="flex items-center justify-between border-b border-slate-200 pb-2">
              <h3 className="font-bold text-sm text-slate-900">
                Cancel Kanban Invoice — {cancelFor.invoice_no}
              </h3>
              <button onClick={() => setCancelFor(null)} className="text-slate-400 hover:text-slate-700">
                ✕
              </button>
            </div>
            <div className="p-3 bg-amber-50 border border-amber-200 rounded-lg text-xs text-amber-900 space-y-1">
              <p className="font-bold">This will mark invoice {cancelFor.invoice_no} as Cancelled (Voided) in the GST audit log.</p>
              <p>Linked Kanban production job(s) will be reverted to <strong>QC &amp; Pack</strong>, and any packed cartons will be released.</p>
            </div>
            <div className="flex justify-end gap-2 pt-2 border-t border-slate-200">
              <BtnSecondary onClick={() => setCancelFor(null)} disabled={cancelling}>
                Keep Invoice
              </BtnSecondary>
              <BtnPrimary
                disabled={cancelling}
                data-testid="confirm-cancel-invoice-btn"
                onClick={async () => {
                  try {
                    setCancelling(true);
                    await http.post(`/invoices/${cancelFor.id}/void`, {});
                    setCancelFor(null);
                    await load();
                  } catch (err) {
                    alert(err?.response?.data?.detail || "Failed to cancel invoice");
                  } finally {
                    setCancelling(false);
                  }
                }}
              >
                {cancelling ? "Cancelling..." : "Confirm Cancel Invoice"}
              </BtnPrimary>
            </div>
          </div>
        </div>
      )}

      {view && (
        <InvoiceDetailModal
          inv={view}
          styleByCode={styleByCode}
          onClose={() => setView(null)}
          onSendReminder={(inv) => {
            setView(null);
            setReminderFor(inv);
          }}
        />
      )}
      {reminderFor && (
        <PaymentReminderModal
          invoiceMeta={reminderFor}
          onClose={() => setReminderFor(null)}
          onSent={() => {
            setReminderFor(null);
            load();
          }}
        />
      )}
      {showBatchReminderModal && (
        <BatchOverdueReminderModal
          onClose={() => setShowBatchReminderModal(false)}
          onSent={() => {
            setShowBatchReminderModal(false);
            load();
          }}
        />
      )}
      {grnFor && (
        <GRNDialog
          invoiceMeta={grnFor}
          onClose={() => setGrnFor(null)}
          onSaved={() => {
            setGrnFor(null);
            load();
          }}
        />
      )}
      {paymentFor && (
        <PaymentDialog
          invoiceMeta={paymentFor}
          bankAccounts={bankAccounts}
          cashAccounts={cashAccounts}
          onClose={() => setPaymentFor(null)}
          onSaved={() => {
            setPaymentFor(null);
            load();
          }}
        />
      )}
      {deleteFor && (
        <DeleteConfirmDialog
          invoice={deleteFor}
          onClose={() => setDeleteFor(null)}
          onDeleted={() => {
            setDeleteFor(null);
            load();
          }}
        />
      )}
      {(showDirectModal || editingDirectInvoice) && (
        <DirectInvoiceModal
          editingInvoice={editingDirectInvoice}
          onClose={() => {
            setShowDirectModal(false);
            setEditingDirectInvoice(null);
          }}
          onCreated={(newInv) => {
            setShowDirectModal(false);
            setEditingDirectInvoice(null);
            load();
            if (newInv?.invoice_id && !editingDirectInvoice) {
              const token = localStorage.getItem("token") || "";
              window.open(`${API}/invoices/${newInv.invoice_id}/file?token=${token}`, "_blank");
            }
          }}
        />
      )}
    </div>
  );
}

function Tile({
  label,
  value,
  sub,
  accent = "#0F172A",
  active,
  onClick,
  testId,
}) {
  return (
    <button
      onClick={onClick}
      data-testid={testId}
      className={`text-left p-3 sm:p-4 border-2 transition-colors ${active ? "bg-slate-900 text-white border-slate-900" : "bg-white border-slate-200 hover:border-slate-900"}`}
    >
      <div
        className="text-[10px] uppercase tracking-[0.2em] font-bold opacity-80 truncate"
        style={!active ? { color: accent } : {}}
      >
        {label}
      </div>
      <div
        className="font-mono text-lg sm:text-2xl font-bold mt-1 truncate"
        title={String(value)}
      >
        {value}
      </div>
      <div
        className={`text-[10px] sm:text-xs font-mono mt-1 truncate ${active ? "text-slate-300" : "text-slate-500"}`}
        title={String(sub)}
      >
        {sub}
      </div>
    </button>
  );
}

/* ------------------- INVOICE DETAIL MODAL ------------------- */
function InvoiceDetailModal({ inv, onClose, styleByCode = {}, onSendReminder }) {
  const [localStyles, setLocalStyles] = useState(styleByCode);
  const [previewImage, setPreviewImage] = useState(null);

  useEffect(() => {
    if (styleByCode && Object.keys(styleByCode).length > 0) {
      setLocalStyles(styleByCode);
      return;
    }
    http.get("/styles")
      .then((res) => {
        const m = {};
        for (const s of res.data || []) {
          if (s.code) m[s.code] = s;
        }
        setLocalStyles(m);
      })
      .catch(() => {});
  }, [styleByCode]);
  return (
    <div
      className="fixed inset-0 z-50 bg-black/50 grid place-items-center p-4"
      data-testid="invoice-modal"
    >
      <div className="bg-white w-full max-w-5xl max-h-[92vh] overflow-y-auto border-2 border-slate-200 shadow-2xl">
        <div className="bg-[#0F172A] text-white px-6 py-4 flex items-center justify-between">
          <div>
            <div className="text-[10px] uppercase tracking-[0.2em] text-[#C27842] font-bold">
              Tax Invoice
            </div>
            <div className="text-xl font-bold">
              {inv.invoice_no} · {inv.client_name}
            </div>
          </div>
          <div className="flex items-center gap-2">
            {inv.status === "overdue" && (
              <button
                onClick={() => onSendReminder && onSendReminder(inv)}
                className="px-3 py-1.5 bg-red-600 hover:bg-red-700 text-white text-xs font-bold uppercase tracking-wider rounded flex items-center gap-1.5 transition-colors shadow-sm"
                title="Send overdue payment reminder email to client via Gmail"
                data-testid="detail-send-reminder-btn"
              >
                <Mail className="w-3.5 h-3.5" />
                <span>Send Overdue Reminder</span>
              </button>
            )}
            <button onClick={onClose} className="hover:bg-white/10 p-1 text-slate-300 hover:text-white rounded">
              <X className="w-5 h-5" />
            </button>
          </div>
        </div>
        <div className="p-6 space-y-5">
          {/* Prominent GRN Recording Status Banner */}
          {inv.grn_recorded || inv.grn_date ? (
            <div className="bg-purple-50 border-2 border-purple-300 p-3.5 rounded-lg flex items-center justify-between">
              <div className="flex items-center gap-3">
                <div className="p-2 bg-purple-600 text-white rounded-lg">
                  <ClipboardCheck className="w-5 h-5" />
                </div>
                <div>
                  <div className="text-xs font-bold text-purple-950 flex items-center gap-2">
                    <span>GRN Recorded</span>
                    <span className="font-mono text-purple-700 bg-purple-200/70 px-2 py-0.5 rounded text-[11px]">
                      {inv.grn_no ? `${inv.grn_no} · ` : ""}Date: {inv.grn_date}
                    </span>
                  </div>
                  <div className="text-xs text-purple-800 mt-0.5">
                    Goods received & accepted. 45-day payment term ends on <b className="font-mono">{inv.due_date}</b>.
                  </div>
                </div>
              </div>
              <span className="text-[10px] uppercase font-bold tracking-wider bg-purple-200 text-purple-900 px-2.5 py-1 rounded">
                Clock Running
              </span>
            </div>
          ) : (
            <div className="bg-amber-50 border-2 border-amber-300 p-3.5 rounded-lg flex items-center justify-between">
              <div className="flex items-center gap-3">
                <div className="p-2 bg-amber-500 text-white rounded-lg">
                  <Clock className="w-5 h-5" />
                </div>
                <div>
                  <div className="text-xs font-bold text-amber-950">
                    Awaiting Client GRN Confirmation
                  </div>
                  <div className="text-xs text-amber-800 mt-0.5">
                    Goods dispatched. The 45-day payment due date will be calculated as soon as the GRN date is recorded.
                  </div>
                </div>
              </div>
              <span className="text-[10px] uppercase font-bold tracking-wider bg-amber-200 text-amber-900 px-2.5 py-1 rounded">
                Awaiting GRN
              </span>
            </div>
          )}

          <div className="grid grid-cols-2 md:grid-cols-4 gap-3 text-sm">
            <DLPair label="Invoice Date" value={inv.invoice_date} />
            <DLPair
              label="GRN Date"
              value={inv.grn_date || "Awaiting GRN"}
              highlight={!inv.grn_date}
            />
            <DLPair
              label="Due Date"
              value={inv.due_date || "Calculates 45d from GRN"}
              highlight={inv.status === "overdue"}
            />
            <DLPair
              label="Payment Terms"
              value={`${inv.payment_terms_days || 45} days from GRN`}
            />
            <DLPair
              label="PO #"
              value={inv.po_number || (inv.po_numbers || []).join(" + ")}
            />
            <DLPair label="Subtotal" value={inr(inv.subtotal || 0)} />
            <DLPair label="IGST" value={inr(inv.igst_amount || 0)} />
            <DLPair label="Grand Total" value={inr(inv.grand_total || 0)} />
            <DLPair
              label="Status"
              value={inv.status?.toUpperCase()}
              highlight={inv.status === "overdue"}
            />
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <BalanceTile label="Gross" value={inr(inv.grand_total || 0)} />
            <BalanceTile
              label="Short / Adjusted"
              value={`- ${inr(inv.grn_adjustment || 0)}`}
              accent="#DC2626"
            />
            <BalanceTile
              label="Outstanding"
              value={inr(inv.outstanding || 0)}
              accent="#C27842"
              big
            />
          </div>

          <Section title="Line items">
            <table className="w-full text-xs border-2 border-slate-200">
              <thead className="bg-slate-50">
                <tr className="text-left text-[10px] uppercase tracking-wider text-slate-600">
                  <th className="px-3 py-2 font-bold w-14 text-center">Thumbnail</th>
                  <th className="px-3 py-2 font-bold">Style</th>
                  <th className="px-3 py-2 font-bold">Color</th>
                  <th className="px-3 py-2 font-bold">Size</th>
                  <th className="px-3 py-2 font-bold text-right">Qty</th>
                  <th className="px-3 py-2 font-bold text-right">Rate</th>
                  <th className="px-3 py-2 font-bold text-right">Amount</th>
                </tr>
              </thead>
              <tbody>
                {(inv.line_items_snapshot || inv.line_items || []).map((li, i) => {
                  const st = localStyles[li.style_code] || localStyles[li.style_id];
                  const thumb = li.thumbnail_url || st?.image_thumbnail_url || st?.image_display_url || st?.image_url || li.image_url;
                  const fullImg = li.image_url || st?.image_url || st?.image_display_url || st?.image_thumbnail_url || li.thumbnail_url;
                  return (
                    <tr key={i} className="border-t border-slate-100 hover:bg-slate-50 transition-colors">
                      <td className="px-3 py-1.5 text-center">
                        {thumb ? (
                          <div
                            className="relative group w-10 h-10 mx-auto rounded border border-slate-200 bg-slate-50 overflow-hidden cursor-pointer shadow-2xs hover:border-[#C27842] hover:ring-2 hover:ring-[#C27842]/30 transition-all flex items-center justify-center"
                            onClick={() => setPreviewImage({
                              src: fullImg || thumb,
                              title: `${st?.name ? `${st.name} (${li.style_code})` : li.style_code}${li.color ? ` · ${li.color}` : ""}`,
                              subtitle: `Invoice #${inv.invoice_no || "—"} · Size: ${li.size || "—"} · Qty: ${li.quantity ?? li.qty ?? 0}`,
                              alt: li.style_code,
                            })}
                            title="Click to view full image in modal"
                            data-testid={`inv-line-item-thumb-${i}`}
                          >
                            <img
                              src={thumb}
                              alt={li.style_code}
                              className="w-full h-full object-cover group-hover:scale-110 transition-transform duration-200"
                            />
                            <div className="absolute inset-0 bg-black/40 opacity-0 group-hover:opacity-100 transition-opacity flex items-center justify-center text-white pointer-events-none">
                              <Maximize2 className="w-3.5 h-3.5" />
                            </div>
                          </div>
                        ) : (
                          <div
                            className="w-10 h-10 mx-auto rounded border border-slate-100 bg-slate-50 flex items-center justify-center text-slate-300"
                            title="No image"
                            data-testid={`inv-line-item-no-thumb-${i}`}
                          >
                            <Package className="w-4 h-4 text-slate-300" />
                          </div>
                        )}
                      </td>
                      <td className="px-3 py-1.5 font-mono font-bold text-slate-900">{li.style_code}</td>
                      <td className="px-3 py-1.5">{li.color}</td>
                      <td className="px-3 py-1.5 font-mono">{li.size || "—"}</td>
                      <td className="px-3 py-1.5 text-right font-mono">
                        {li.quantity ?? li.qty ?? 0}
                      </td>
                      <td className="px-3 py-1.5 text-right font-mono">
                        {inr(li.unit_price || 0)}
                      </td>
                      <td className="px-3 py-1.5 text-right font-mono font-bold">
                        {inr(li.amount || 0)}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </Section>

          {(inv.grns || []).length > 0 && (
            <Section title={`Goods Receipts (${inv.grns.length})`}>
              {inv.grns.map((g, i) => (
                <Card key={i} className="p-3 mb-2">
                  <div className="flex items-baseline justify-between text-xs">
                    <div>
                      <div className="font-bold font-mono">
                        {g.grn_no} · {g.grn_date}
                      </div>
                      <div className="text-slate-500 text-[10px]">
                        Ref: {g.client_reference || "—"}
                      </div>
                    </div>
                    <div className="text-right font-mono">
                      <div>
                        Dispatched {g.total_dispatched} → Accepted{" "}
                        {g.total_accepted}{" "}
                        {g.total_rejected > 0 && (
                          <span className="text-red-600">
                            (Rej {g.total_rejected})
                          </span>
                        )}
                      </div>
                    </div>
                  </div>
                  {g.notes && (
                    <div className="text-xs text-slate-600 mt-1 italic">
                      {g.notes}
                    </div>
                  )}
                </Card>
              ))}
            </Section>
          )}

          {(inv.payments || []).length > 0 && (
            <Section title={`Payments received (${inv.payments.length})`}>
              <table className="w-full text-xs">
                <thead className="bg-slate-50">
                  <tr className="text-left text-[10px] uppercase tracking-wider text-slate-600 border-b border-slate-200">
                    <th className="px-3 py-2 font-bold">Receipt #</th>
                    <th className="px-3 py-2 font-bold">Date</th>
                    <th className="px-3 py-2 font-bold">Mode</th>
                    <th className="px-3 py-2 font-bold">Account</th>
                    <th className="px-3 py-2 font-bold">Reference</th>
                    <th className="px-3 py-2 font-bold text-right">Amount</th>
                  </tr>
                </thead>
                <tbody>
                  {inv.payments.map((p, i) => (
                    <tr key={i} className="border-b border-slate-100">
                      <td className="px-3 py-1.5 font-mono font-bold">
                        {p.payment_no}
                      </td>
                      <td className="px-3 py-1.5 font-mono">
                        {p.payment_date}
                      </td>
                      <td className="px-3 py-1.5">{p.mode}</td>
                      <td className="px-3 py-1.5">
                        {p.account_type === "cash" ? (
                          <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-bold bg-emerald-50 text-emerald-700 border border-emerald-200">
                            💵 {p.account_name || p.bank || "Cash Account"}
                          </span>
                        ) : (
                          <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-bold bg-blue-50 text-blue-700 border border-blue-200">
                            🏦 {p.account_name || p.bank || "Bank Account"}
                          </span>
                        )}
                      </td>
                      <td className="px-3 py-1.5 font-mono text-slate-600">
                        {p.reference || "—"}
                      </td>
                      <td className="px-3 py-1.5 text-right font-mono font-bold text-[#16A34A]">
                        {inr(p.allocations?.[inv.id] || p.amount || 0)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </Section>
          )}
        </div>
      </div>
      {previewImage && (
        <ImageViewModal
          isOpen={!!previewImage}
          src={previewImage.src}
          title={previewImage.title}
          subtitle={previewImage.subtitle}
          alt={previewImage.alt}
          onClose={() => setPreviewImage(null)}
        />
      )}
    </div>
  );
}

/* -------------------- PAYMENT REMINDER MODAL -------------------- */
function PaymentReminderModal({ invoiceMeta, onClose, onSent }) {
  const [loading, setLoading] = useState(true);
  const [sending, setSending] = useState(false);
  const [preview, setPreview] = useState(null);
  const [error, setError] = useState(null);

  // Form fields
  const [toEmail, setToEmail] = useState("");
  const [ccEmails, setCcEmails] = useState("");
  const [subject, setSubject] = useState("");
  const [customMessage, setCustomMessage] = useState("");
  const [attachPdf, setAttachPdf] = useState(false);
  const [includeBankDetails, setIncludeBankDetails] = useState(true);
  const [showHistory, setShowHistory] = useState(false);

  // Multi-overdue support
  const [consolidateOverdue, setConsolidateOverdue] = useState(true);
  const [selectedInvoiceIds, setSelectedInvoiceIds] = useState([]);

  useEffect(() => {
    let mounted = true;
    setLoading(true);
    setError(null);
    http
      .get(`/invoices/${invoiceMeta.id}/payment-reminder-preview`)
      .then((res) => {
        if (!mounted) return;
        const d = res.data || {};
        setPreview(d);
        setToEmail(d.client_email || "");
        setCcEmails(d.default_cc || "");
        setCustomMessage("");
        setAttachPdf(false);

        if (d.client_all_overdue && d.client_all_overdue.length > 1) {
          setSelectedInvoiceIds(d.client_all_overdue.map((x) => x.id));
          setConsolidateOverdue(true);
          setSubject(
            `OVERDUE STATEMENT: ${d.client_overdue_count} Overdue Invoices (${d.client_name || invoiceMeta.client_name}) - ${inr(d.client_total_overdue)}`
          );
        } else {
          setSelectedInvoiceIds([invoiceMeta.id]);
          setConsolidateOverdue(false);
          setSubject(d.default_subject || "");
        }
      })
      .catch((err) => {
        if (!mounted) return;
        console.error("Failed to load reminder preview", err);
        setError(err.response?.data?.detail || err.message || "Could not load invoice reminder preview");
      })
      .finally(() => {
        if (mounted) setLoading(false);
      });

    return () => {
      mounted = false;
    };
  }, [invoiceMeta.id, invoiceMeta.client_name]);

  const handleSend = async () => {
    if (!toEmail || !toEmail.includes("@")) {
      alert("Please provide a valid recipient email address.");
      return;
    }
    setSending(true);
    try {
      const payload = {
        to_email: toEmail.trim(),
        cc_emails: ccEmails.trim(),
        subject: subject.trim(),
        custom_message: customMessage.trim(),
        attach_pdf: attachPdf,
        include_bank_details: includeBankDetails,
        invoice_ids: consolidateOverdue ? selectedInvoiceIds : [invoiceMeta.id],
      };
      const { data } = await http.post(`/invoices/${invoiceMeta.id}/send-payment-reminder`, payload);
      alert(data.message || `Payment reminder sent successfully to ${toEmail}`);
      onSent();
    } catch (err) {
      alert(err.response?.data?.detail || err.message || "Failed to send payment reminder");
    } finally {
      setSending(false);
    }
  };

  const invNo = invoiceMeta.invoice_no || preview?.invoice_no || "Invoice";
  const clientName = invoiceMeta.client_name || preview?.client_name || "Client";
  const outstandingAmount = preview ? preview.outstanding : invoiceMeta.outstanding || 0;
  const isOverdue = preview ? preview.is_overdue : invoiceMeta.status === "overdue";
  const dueDate = preview?.due_date || invoiceMeta.due_date || "—";
  const daysOverdue = preview?.days_to_due != null && preview.days_to_due < 0 ? -preview.days_to_due : 0;

  return (
    <div
      className="fixed inset-0 z-50 bg-black/50 grid place-items-center p-3 sm:p-4 overflow-y-auto"
      data-testid="payment-reminder-modal"
    >
      <div className="bg-white w-full max-w-2xl border-2 border-slate-200 shadow-2xl my-6 flex flex-col max-h-[92vh]">
        {/* Header */}
        <div className="bg-[#0F172A] text-white px-5 py-4 flex items-center justify-between">
          <div className="flex items-center gap-2">
            <div className="p-1.5 bg-red-600 text-white rounded">
              <Mail className="w-4 h-4" />
            </div>
            <div>
              <div className="text-[10px] uppercase tracking-[0.2em] text-red-400 font-bold">
                Direct Email Advisory · Overdue
              </div>
              <div className="text-lg font-bold">
                Send Overdue Reminder · {invNo}
              </div>
            </div>
          </div>
          <button onClick={onClose} className="hover:bg-white/10 p-1 rounded transition-colors text-slate-300 hover:text-white">
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* Content */}
        <div className="p-5 space-y-4 overflow-y-auto flex-1">
          {loading ? (
            <div className="py-12 text-center text-sm text-slate-500">
              <div className="animate-spin inline-block w-6 h-6 border-2 border-slate-300 border-t-red-600 rounded-full mb-2" />
              <div>Loading invoice preview & recipient details...</div>
            </div>
          ) : error ? (
            <div className="p-4 bg-red-50 border border-red-200 text-red-700 text-xs rounded">
              <b>Error:</b> {error}
            </div>
          ) : (
            <>
              {/* Gmail Connection Status Banner */}
              {preview?.email_configured ? (
                <div className="bg-emerald-50 border border-emerald-200 px-3.5 py-2.5 rounded flex items-center justify-between text-xs">
                  <div className="flex items-center gap-2 text-emerald-800">
                    <CheckCircle2 className="w-4 h-4 text-emerald-600 flex-shrink-0" />
                    <span>
                      Company Gmail: <b>{preview.from_email}</b> ({preview.from_name || "SSK Footcare"})
                    </span>
                  </div>
                  <span className="text-[10px] uppercase font-bold text-emerald-700 bg-emerald-100 px-2 py-0.5 rounded">
                    Connected
                  </span>
                </div>
              ) : (
                <div className="bg-amber-50 border-2 border-amber-300 p-3.5 rounded flex items-start justify-between gap-3 text-xs">
                  <div className="flex items-start gap-2.5 text-amber-900">
                    <AlertCircle className="w-5 h-5 text-amber-600 flex-shrink-0 mt-0.5" />
                    <div>
                      <div className="font-bold">Company Gmail is not connected</div>
                      <div className="text-amber-800 text-[11px] mt-0.5">
                        To mail reminders directly from the ERP, connect your company Gmail and Google App Password in Settings.
                      </div>
                    </div>
                  </div>
                  <a
                    href="/settings"
                    target="_blank"
                    rel="noreferrer"
                    className="flex-shrink-0 bg-amber-600 hover:bg-amber-700 text-white font-bold px-3 py-1.5 rounded text-xs transition-colors"
                  >
                    Open Settings
                  </a>
                </div>
              )}

              {/* Multi-Overdue Detection Banner */}
              {preview?.client_all_overdue?.length > 1 && (
                <div className="bg-red-50 border-2 border-red-300 p-3 rounded text-xs space-y-2">
                  <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
                    <div className="flex items-center gap-2 text-red-900 font-bold">
                      <AlertCircle className="w-4 h-4 text-red-600 flex-shrink-0" />
                      <span>
                        Multiple Overdue Invoices: {clientName} has {preview.client_overdue_count} overdue invoices totaling {inr(preview.client_total_overdue)}
                      </span>
                    </div>
                    <label className="flex items-center gap-1.5 text-xs font-bold text-red-900 cursor-pointer select-none">
                      <input
                        type="checkbox"
                        checked={consolidateOverdue}
                        onChange={(e) => {
                          const checked = e.target.checked;
                          setConsolidateOverdue(checked);
                          if (checked) {
                            setSelectedInvoiceIds(preview.client_all_overdue.map((x) => x.id));
                            setSubject(
                              `OVERDUE STATEMENT: ${preview.client_overdue_count} Overdue Invoices (${clientName}) - ${inr(preview.client_total_overdue)}`
                            );
                          } else {
                            setSelectedInvoiceIds([invoiceMeta.id]);
                            setSubject(preview.default_subject || "");
                          }
                        }}
                        className="rounded border-red-300 text-red-600 focus:ring-0"
                      />
                      <span>Consolidate in one email</span>
                    </label>
                  </div>

                  {consolidateOverdue && (
                    <div className="bg-white border border-red-200 rounded max-h-40 overflow-y-auto">
                      <table className="w-full text-[11px] text-left">
                        <thead className="bg-red-100/60 text-red-900 font-bold border-b border-red-200">
                          <tr>
                            <th className="p-1.5 pl-2 w-8"></th>
                            <th className="p-1.5">Invoice #</th>
                            <th className="p-1.5">Invoice Date</th>
                            <th className="p-1.5">GRN Date</th>
                            <th className="p-1.5">Due Date</th>
                            <th className="p-1.5">Overdue</th>
                            <th className="p-1.5 text-right pr-2">Balance Due</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-red-100">
                          {preview.client_all_overdue.map((od) => {
                            const isSelected = selectedInvoiceIds.includes(od.id);
                            return (
                              <tr key={od.id} className={isSelected ? "bg-red-50/40" : "opacity-50"}>
                                <td className="p-1.5 pl-2">
                                  <input
                                    type="checkbox"
                                    checked={isSelected}
                                    onChange={() => {
                                      let updated;
                                      if (isSelected) {
                                        if (selectedInvoiceIds.length === 1) return; // Keep at least one
                                        updated = selectedInvoiceIds.filter((id) => id !== od.id);
                                      } else {
                                        updated = [...selectedInvoiceIds, od.id];
                                      }
                                      setSelectedInvoiceIds(updated);
                                      const selItems = preview.client_all_overdue.filter((x) => updated.includes(x.id));
                                      const selTotal = selItems.reduce((acc, curr) => acc + (curr.outstanding || 0), 0);
                                      setSubject(
                                        `OVERDUE STATEMENT: ${selItems.length} Overdue Invoices (${clientName}) - ${inr(selTotal)}`
                                      );
                                    }}
                                  />
                                </td>
                                <td className="p-1.5 font-mono font-bold text-slate-800">{od.invoice_no}</td>
                                <td className="p-1.5 text-slate-600">{od.invoice_date || "—"}</td>
                                <td className="p-1.5">
                                  {od.grn_date ? (
                                    <span className="px-1.5 py-0.5 rounded bg-blue-50 text-blue-700 font-medium text-[10px]">
                                      {od.grn_date}
                                    </span>
                                  ) : (
                                    <span className="text-slate-400">—</span>
                                  )}
                                </td>
                                <td className="p-1.5 text-slate-600">{od.due_date}</td>
                                <td className="p-1.5 text-red-600 font-bold">{od.days_overdue}d</td>
                                <td className="p-1.5 text-right font-mono font-bold text-red-700 pr-2">{inr(od.outstanding)}</td>
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </div>
                  )}
                </div>
              )}

              {/* Invoice Highlights Card */}
              <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 bg-slate-50 border border-slate-200 p-3 rounded text-xs">
                <div>
                  <div className="text-[10px] text-slate-500 uppercase font-bold">Client</div>
                  <div className="font-bold text-slate-900 truncate" title={clientName}>
                    {clientName}
                  </div>
                  {preview?.contact_person && (
                    <div className="text-[10px] text-slate-500">Attn: {preview.contact_person}</div>
                  )}
                </div>
                <div>
                  <div className="text-[10px] text-slate-500 uppercase font-bold">Due Date</div>
                  <div className={`font-mono font-bold ${isOverdue ? "text-red-600" : "text-slate-900"}`}>
                    {dueDate}
                  </div>
                  {isOverdue && (
                    <div className="text-[10px] text-red-600 font-bold">{daysOverdue}d overdue</div>
                  )}
                </div>
                <div>
                  <div className="text-[10px] text-slate-500 uppercase font-bold">Total Invoiced</div>
                  <div className="font-mono text-slate-700">{inr(preview?.net_amount || 0)}</div>
                </div>
                <div>
                  <div className="text-[10px] text-slate-500 uppercase font-bold">Outstanding Due</div>
                  <div className="font-mono font-bold text-red-600 text-sm">
                    {inr(outstandingAmount)}
                  </div>
                </div>
              </div>

              {/* Form Fields */}
              <div className="space-y-3 pt-1">
                <div className="space-y-1">
                  <div className="text-[10px] uppercase tracking-wider font-bold text-slate-600 flex items-center justify-between">
                    <span>Recipient Email (To) *</span>
                    {!preview?.client_email && (
                      <span className="text-[10px] text-amber-600 font-normal">
                        Not in client profile — please enter
                      </span>
                    )}
                  </div>
                  <input
                    type="email"
                    value={toEmail}
                    onChange={(e) => setToEmail(e.target.value)}
                    placeholder="e.g. accounts@client.com or finance@bata.com"
                    data-testid="reminder-to-email-input"
                    className="w-full border-2 border-slate-300 bg-white px-3 py-2 text-sm focus:border-[#2563EB] focus:outline-none font-mono"
                  />
                </div>

                <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                  <Input
                    label="CC Emails (optional)"
                    value={ccEmails}
                    onChange={(e) => setCcEmails(e.target.value)}
                    placeholder="e.g. audit@sskfootcare.com"
                    testId="reminder-cc-email-input"
                  />
                  <Input
                    label="Subject Line"
                    value={subject}
                    onChange={(e) => setSubject(e.target.value)}
                    testId="reminder-subject-input"
                  />
                </div>

                <div className="space-y-1">
                  <div className="text-[10px] uppercase tracking-wider font-bold text-slate-600">
                    Custom Message / Note to Client (optional)
                  </div>
                  <textarea
                    rows={3}
                    value={customMessage}
                    onChange={(e) => setCustomMessage(e.target.value)}
                    placeholder="e.g. Urgent reminder: Kindly expedite the outstanding payment today..."
                    data-testid="reminder-custom-message-input"
                    className="w-full border-2 border-slate-300 bg-white px-3 py-2 text-xs focus:border-[#2563EB] focus:outline-none leading-relaxed"
                  />
                  <div className="text-[10px] text-slate-400">
                    Leave blank to use the standardized, polite SSK Footcare reminder message.
                  </div>
                </div>

                {/* Options and Statement Details Notice */}
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 pt-2 border-t border-slate-200">
                  <div className="flex items-center gap-2 text-xs text-slate-700 bg-slate-50 border border-slate-200 px-3 py-2 rounded">
                    <CheckCircle2 className="w-4 h-4 text-emerald-600 flex-shrink-0" />
                    <span>Table of details (Invoice #, Date, GRN Date, Due Date, Overdue days) itemized in email body</span>
                  </div>

                  <label className="flex items-center gap-2 text-xs text-slate-700 cursor-pointer select-none px-3 py-2">
                    <input
                      type="checkbox"
                      checked={includeBankDetails}
                      onChange={(e) => setIncludeBankDetails(e.target.checked)}
                      className="rounded border-slate-300 text-[#0F172A] focus:ring-0"
                    />
                    <span>
                      Include Company Bank Remittance Details
                    </span>
                  </label>
                </div>

                {/* Previous Reminder History */}
                {(preview?.reminder_history?.length > 0 || preview?.last_reminder_sent_at) && (
                  <div className="pt-2 border-t border-slate-200">
                    <button
                      type="button"
                      onClick={() => setShowHistory(!showHistory)}
                      className="text-xs text-slate-600 hover:text-slate-900 flex items-center gap-1 font-semibold"
                    >
                      <span>
                        Previous Reminders Sent ({preview.reminder_history?.length || preview.reminder_count || 1})
                      </span>
                      {showHistory ? <ChevronUp className="w-3.5 h-3.5" /> : <ChevronDown className="w-3.5 h-3.5" />}
                    </button>
                    {showHistory && (
                      <div className="mt-2 space-y-1.5 max-h-36 overflow-y-auto bg-slate-50 p-2.5 rounded border border-slate-200 text-[11px]">
                        {(preview.reminder_history || []).map((h, i) => (
                          <div key={i} className="flex items-center justify-between border-b border-slate-200 pb-1 last:border-0 last:pb-0">
                            <div>
                              <span className="font-bold text-slate-800">{new Date(h.sent_at).toLocaleString()}</span>
                              <span className="text-slate-500 ml-1.5">to {h.sent_to}</span>
                            </div>
                            <span className="text-slate-400">by {h.sent_by}</span>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                )}
              </div>
            </>
          )}
        </div>

        {/* Footer */}
        <div className="bg-slate-50 px-5 py-3.5 border-t border-slate-200 flex items-center justify-between">
          <div className="text-[11px] text-slate-500">
            {preview?.email_configured ? (
              <span>Emails are delivered securely through company Gmail SMTP.</span>
            ) : (
              <span className="text-amber-700 font-semibold">Configure Gmail in Settings to enable sending.</span>
            )}
          </div>
          <div className="flex items-center gap-2">
            <BtnSecondary onClick={onClose} disabled={sending}>
              Cancel
            </BtnSecondary>
            <BtnPrimary
              onClick={handleSend}
              disabled={sending || loading || !toEmail || !preview?.email_configured}
              data-testid="send-reminder-submit-btn"
              className="bg-red-600 border-red-600 hover:bg-red-700"
            >
              {sending ? (
                <>
                  <div className="animate-spin inline-block w-3 h-3 border-2 border-white border-t-transparent rounded-full mr-1.5 -mt-0.5" />
                  Sending via Gmail...
                </>
              ) : (
                <>
                  <Send className="w-3.5 h-3.5 inline mr-1 -mt-0.5" />
                  Send Overdue Reminder
                </>
              )}
            </BtnPrimary>
          </div>
        </div>
      </div>
    </div>
  );
}


/* -------------------- BATCH OVERDUE REMINDER MODAL -------------------- */
function BatchOverdueReminderModal({ onClose, onSent }) {
  const [loading, setLoading] = useState(true);
  const [sending, setSending] = useState(false);
  const [summary, setSummary] = useState(null);
  const [error, setError] = useState(null);
  const [selectedClients, setSelectedClients] = useState({});
  const [clientEmails, setClientEmails] = useState({});

  const [expandedClients, setExpandedClients] = useState({});

  useEffect(() => {
    let mounted = true;
    setLoading(true);
    setError(null);
    http
      .get("/invoices/overdue-reminders-summary")
      .then((res) => {
        if (!mounted) return;
        const data = res.data || { clients: [] };
        setSummary(data);
        const sel = {};
        const emails = {};
        const exp = {};
        (data.clients || []).forEach((c, idx) => {
          sel[c.client_name] = true;
          emails[c.client_name] = c.client_email || "";
          exp[c.client_name] = idx === 0; // expand first client by default
        });
        setSelectedClients(sel);
        setClientEmails(emails);
        setExpandedClients(exp);
      })
      .catch((err) => {
        if (!mounted) return;
        console.error("Failed to load overdue summary", err);
        setError(err.response?.data?.detail || err.message || "Failed to load overdue summary");
      })
      .finally(() => {
        if (mounted) setLoading(false);
      });

    return () => {
      mounted = false;
    };
  }, []);

  const clients = summary?.clients || [];
  const selectedCount = Object.values(selectedClients).filter(Boolean).length;
  const allSelected = clients.length > 0 && selectedCount === clients.length;

  const toggleAll = () => {
    const nextVal = !allSelected;
    const sel = {};
    clients.forEach((c) => {
      sel[c.client_name] = nextVal;
    });
    setSelectedClients(sel);
  };

  const toggleExpand = (cName) => {
    setExpandedClients((prev) => ({
      ...prev,
      [cName]: !prev[cName],
    }));
  };

  const handleSendBatch = async () => {
    const batches = [];
    for (const c of clients) {
      if (selectedClients[c.client_name]) {
        const email = (clientEmails[c.client_name] || "").trim();
        if (!email || !email.includes("@")) {
          alert(`Please provide a valid email address for client "${c.client_name}".`);
          return;
        }
        batches.push({
          client_name: c.client_name,
          to_email: email,
          invoice_ids: c.invoice_ids,
        });
      }
    }

    if (batches.length === 0) {
      alert("Please select at least one client to send overdue reminders.");
      return;
    }

    setSending(true);
    try {
      const { data } = await http.post("/invoices/send-batch-overdue-reminders", { batches });
      const sent = data.sent_count || 0;
      const failed = data.failed_count || 0;
      if (failed === 0) {
        alert(`Successfully sent overdue payment reminders to ${sent} client(s).`);
      } else {
        alert(`Sent ${sent} reminder(s). ${failed} failed to deliver. Check logs for details.`);
      }
      onSent();
    } catch (err) {
      alert(err.response?.data?.detail || err.message || "Failed to dispatch batch reminders");
    } finally {
      setSending(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 bg-black/60 backdrop-blur-xs grid place-items-center p-3 sm:p-4 overflow-y-auto"
      data-testid="batch-overdue-reminder-modal"
    >
      <div className="bg-white w-full max-w-4xl border border-slate-300 rounded-xl shadow-2xl my-6 flex flex-col max-h-[92vh] overflow-hidden">
        {/* Header */}
        <div className="bg-gradient-to-r from-slate-900 via-slate-800 to-slate-900 text-white px-6 py-4 flex items-center justify-between border-b border-slate-700">
          <div className="flex items-center gap-3">
            <div className="w-10 h-10 rounded-lg bg-[#C27842] text-white flex items-center justify-center shadow-inner">
              <Mail className="w-5 h-5" />
            </div>
            <div>
              <div className="text-[10px] uppercase tracking-[0.2em] text-orange-400 font-bold">
                Batch Collection Automation
              </div>
              <div className="text-lg font-extrabold tracking-tight">
                Send Overdue Payment Statements
              </div>
            </div>
          </div>
          <button
            onClick={onClose}
            className="hover:bg-white/10 p-1.5 rounded-lg transition-colors text-slate-400 hover:text-white"
            title="Close"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* Content */}
        <div className="p-6 space-y-5 overflow-y-auto flex-1 bg-slate-50/50">
          {loading ? (
            <div className="py-16 text-center text-sm text-slate-500">
              <div className="animate-spin inline-block w-8 h-8 border-3 border-slate-300 border-t-[#C27842] rounded-full mb-3" />
              <div className="font-medium">Scanning overdue invoices and reconciliation dates...</div>
            </div>
          ) : error ? (
            <div className="p-4 bg-red-50 border border-red-200 text-red-700 text-xs rounded-lg">
              <b>Error loading summary:</b> {error}
            </div>
          ) : clients.length === 0 ? (
            <div className="py-16 text-center text-sm text-slate-500 bg-white rounded-xl border border-slate-200">
              <CheckCircle2 className="w-10 h-10 text-emerald-600 mx-auto mb-2" />
              <div className="font-bold text-slate-900 text-base">All Client Accounts Are Up to Date!</div>
              <div className="text-xs text-slate-500 mt-1">
                No overdue invoices pending payment across your active client database.
              </div>
            </div>
          ) : (
            <>
              {/* Executive Metrics Overview */}
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 bg-white border border-slate-200 rounded-xl p-4 shadow-xs">
                <div className="flex items-center gap-3">
                  <div className="w-10 h-10 rounded-lg bg-orange-100 text-[#C27842] flex items-center justify-center font-bold">
                    <Building2 className="w-5 h-5" />
                  </div>
                  <div>
                    <div className="text-[10px] text-slate-500 uppercase tracking-wider font-bold">Clients with Overdue</div>
                    <div className="text-lg font-extrabold text-slate-900">{clients.length} Accounts</div>
                  </div>
                </div>

                <div className="flex items-center gap-3">
                  <div className="w-10 h-10 rounded-lg bg-red-100 text-red-600 flex items-center justify-center font-bold">
                    <FileText className="w-5 h-5" />
                  </div>
                  <div>
                    <div className="text-[10px] text-slate-500 uppercase tracking-wider font-bold">Total Overdue Invoices</div>
                    <div className="text-lg font-extrabold text-slate-900">{summary.total_overdue_invoices} Invoices</div>
                  </div>
                </div>

                <div className="flex items-center gap-3">
                  <div className="w-10 h-10 rounded-lg bg-emerald-100 text-emerald-700 flex items-center justify-center font-bold">
                    <IndianRupee className="w-5 h-5" />
                  </div>
                  <div>
                    <div className="text-[10px] text-slate-500 uppercase tracking-wider font-bold">Total Overdue Balance</div>
                    <div className="text-lg font-extrabold font-mono text-red-600">{inr(summary.total_overdue_amount)}</div>
                  </div>
                </div>
              </div>

              {/* Instructions Bar */}
              <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 text-xs px-1">
                <div className="text-slate-600 flex items-center gap-1.5">
                  <CheckCircle2 className="w-4 h-4 text-[#C27842]" />
                  <span>
                    Select accounts below. Each client will receive an itemized table with <b>Invoice #, Dates, GRN Date, Due Date, and Overdue aging</b>.
                  </span>
                </div>
                <button
                  type="button"
                  onClick={toggleAll}
                  className="text-xs font-bold text-[#C27842] hover:text-[#9A5B2E] self-start sm:self-auto hover:underline"
                >
                  {allSelected ? "Deselect All" : "Select All"}
                </button>
              </div>

              {/* Client Cards List */}
              <div className="space-y-3.5 max-h-[50vh] overflow-y-auto pr-1">
                {clients.map((c) => {
                  const isChecked = Boolean(selectedClients[c.client_name]);
                  const emailVal = clientEmails[c.client_name] || "";
                  const isExpanded = Boolean(expandedClients[c.client_name]);

                  return (
                    <div
                      key={c.client_name}
                      className={`border rounded-xl transition-all duration-150 overflow-hidden ${
                        isChecked
                          ? "border-slate-300 bg-white shadow-sm ring-1 ring-slate-900/5"
                          : "border-slate-200 bg-slate-50/70 opacity-60"
                      }`}
                    >
                      {/* Client Header Row */}
                      <div className="p-3.5 sm:p-4 bg-white flex flex-col sm:flex-row sm:items-center justify-between gap-3 border-b border-slate-100">
                        <label className="flex items-start sm:items-center gap-3 cursor-pointer select-none flex-1">
                          <input
                            type="checkbox"
                            checked={isChecked}
                            onChange={(e) => {
                              setSelectedClients((prev) => ({
                                ...prev,
                                [c.client_name]: e.target.checked,
                              }));
                            }}
                            className="w-4 h-4 rounded border-slate-300 text-[#C27842] focus:ring-0 mt-0.5 sm:mt-0"
                          />
                          <div>
                            <div className="flex items-center gap-2 flex-wrap">
                              <span className="font-extrabold text-slate-900 text-sm tracking-tight">
                                {c.client_name}
                              </span>
                              {c.contact_person && (
                                <span className="text-[11px] font-medium text-slate-600 bg-slate-100 border border-slate-200 px-2 py-0.5 rounded-full">
                                  Attn: {c.contact_person}
                                </span>
                              )}
                            </div>
                            {c.last_reminder_sent_at && (
                              <div className="text-[10px] text-blue-600 font-medium mt-0.5">
                                Last reminder sent: {new Date(c.last_reminder_sent_at).toLocaleDateString()}
                              </div>
                            )}
                          </div>
                        </label>

                        <div className="flex items-center justify-between sm:justify-end gap-3 pl-7 sm:pl-0">
                          <span className="text-[11px] uppercase font-bold px-2.5 py-1 rounded-full bg-red-100 text-red-800 border border-red-200">
                            {c.invoices.length} Overdue ({c.max_days_overdue}d max)
                          </span>
                          <span className="font-mono font-extrabold text-red-600 text-base">
                            {inr(c.total_outstanding)}
                          </span>
                        </div>
                      </div>

                      {/* Recipient Input and Table Toggle */}
                      <div className="p-3.5 sm:p-4 bg-slate-50/70 space-y-3">
                        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                          <div className="flex-1 max-w-md">
                            <div className="text-[10px] text-slate-500 font-bold uppercase tracking-wider mb-1 flex items-center gap-1">
                              <span>Recipient Email Address</span>
                              {!c.client_email && (
                                <span className="text-amber-600 font-normal lowercase">(not in master)</span>
                              )}
                            </div>
                            <div className="relative">
                              <Mail className="w-3.5 h-3.5 text-slate-400 absolute left-2.5 top-1/2 -translate-y-1/2 pointer-events-none" />
                              <input
                                type="email"
                                value={emailVal}
                                onChange={(e) => {
                                  const val = e.target.value;
                                  setClientEmails((prev) => ({
                                    ...prev,
                                    [c.client_name]: val,
                                  }));
                                }}
                                placeholder="e.g. accounts@client.com"
                                className="w-full border border-slate-300 bg-white pl-8 pr-3 py-1.5 text-xs rounded-lg focus:border-[#C27842] focus:outline-none font-mono"
                              />
                            </div>
                          </div>

                          {/* Table Expand / Collapse Action */}
                          <button
                            type="button"
                            onClick={() => toggleExpand(c.client_name)}
                            className="flex items-center gap-1 text-xs font-bold text-[#C27842] hover:text-[#9A5B2E] transition-colors self-start sm:self-end py-1.5"
                          >
                            <span>
                              {isExpanded
                                ? "Hide Itemized Breakdown"
                                : `Inspect ${c.invoices.length} Invoices Table`}
                            </span>
                            {isExpanded ? <ChevronUp className="w-4 h-4" /> : <ChevronDown className="w-4 h-4" />}
                          </button>
                        </div>

                        {/* EXPANDED INVOICE DETAILS TABLE */}
                        {isExpanded ? (
                          <div className="border border-slate-200 rounded-lg overflow-hidden bg-white shadow-xs">
                            <div className="bg-slate-100/70 px-3 py-2 border-b border-slate-200 text-[10px] font-bold text-slate-600 uppercase tracking-wider flex items-center justify-between">
                              <span>Itemized Table Sent in Email</span>
                              <span className="text-slate-400">Directly embedded in email body</span>
                            </div>
                            <div className="overflow-x-auto">
                              <table className="w-full text-left text-[11px]">
                                <thead className="bg-slate-50 text-slate-700 font-bold border-b border-slate-200 uppercase text-[10px] tracking-wider">
                                  <tr>
                                    <th className="py-2 px-3">Invoice #</th>
                                    <th className="py-2 px-2.5">Inv Date</th>
                                    <th className="py-2 px-2.5">GRN Date</th>
                                    <th className="py-2 px-2">PO #</th>
                                    <th className="py-2 px-2.5 text-right">Amount</th>
                                    <th className="py-2 px-2.5">Due Date</th>
                                    <th className="py-2 px-2.5 text-center">Overdue</th>
                                    <th className="py-2 px-3 text-right">Balance Due</th>
                                  </tr>
                                </thead>
                                <tbody className="divide-y divide-slate-100">
                                  {c.invoices.map((inv) => (
                                    <tr key={inv.id || inv.invoice_no} className="hover:bg-slate-50/80 transition-colors">
                                      <td className="py-2 px-3 font-mono font-bold text-slate-900">{inv.invoice_no}</td>
                                      <td className="py-2 px-2.5 text-slate-600">{inv.invoice_date || "—"}</td>
                                      <td className="py-2 px-2.5">
                                        {inv.grn_date ? (
                                          <span className="px-1.5 py-0.5 rounded bg-blue-50 text-blue-700 font-medium text-[10px] border border-blue-200/80">
                                            {inv.grn_date}
                                          </span>
                                        ) : (
                                          <span className="text-slate-400">—</span>
                                        )}
                                      </td>
                                      <td className="py-2 px-2 text-slate-600">{inv.po_number || "—"}</td>
                                      <td className="py-2 px-2.5 text-right font-mono text-slate-700">{inr(inv.net_amount)}</td>
                                      <td className="py-2 px-2.5 font-medium text-slate-800">{inv.due_date || "—"}</td>
                                      <td className="py-2 px-2.5 text-center">
                                        <span className="px-2 py-0.5 rounded-full font-bold text-[10px] bg-red-100 text-red-800 border border-red-200">
                                          {inv.days_overdue}d overdue
                                        </span>
                                      </td>
                                      <td className="py-2 px-3 text-right font-mono font-bold text-red-600">
                                        {inr(inv.outstanding)}
                                      </td>
                                    </tr>
                                  ))}
                                </tbody>
                              </table>
                            </div>
                          </div>
                        ) : (
                          /* COLLAPSED QUICK PILLS */
                          <div className="flex items-center gap-1.5 flex-wrap pt-0.5">
                            {c.invoices.map((inv) => (
                              <span
                                key={inv.invoice_no}
                                className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-md bg-white border border-slate-200 text-[11px] font-mono text-slate-800 shadow-2xs"
                              >
                                <span className="font-bold">{inv.invoice_no}</span>
                                <span className="text-slate-300">|</span>
                                <span className="text-red-600 font-bold">{inr(inv.outstanding)}</span>
                              </span>
                            ))}
                          </div>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            </>
          )}
        </div>

        {/* Footer */}
        <div className="bg-slate-100/80 px-6 py-4 border-t border-slate-200 flex flex-col sm:flex-row items-center justify-between gap-3">
          <div className="text-[11px] text-slate-600 flex items-center gap-1.5">
            <CheckCircle2 className="w-4 h-4 text-emerald-600 flex-shrink-0" />
            <span>
              Executive statements with full itemized details (Invoice #, Dates, GRN Date, Due Date, Overdue aging) are dispatched directly in the email body.
            </span>
          </div>
          <div className="flex items-center gap-2.5 self-end sm:self-auto">
            <BtnSecondary onClick={onClose} disabled={sending}>
              Cancel
            </BtnSecondary>
            <BtnPrimary
              onClick={handleSendBatch}
              disabled={sending || loading || selectedCount === 0 || clients.length === 0}
              data-testid="send-batch-reminders-submit-btn"
              className="bg-[#C27842] border-[#C27842] hover:bg-[#A35D2E] text-white px-5 py-2 font-bold shadow-sm"
            >
              {sending ? (
                <>
                  <div className="animate-spin inline-block w-3.5 h-3.5 border-2 border-white border-t-transparent rounded-full mr-1.5 -mt-0.5" />
                  Dispatching Statements...
                </>
              ) : (
                <>
                  <Send className="w-3.5 h-3.5 inline mr-1.5 -mt-0.5" />
                  Send to {selectedCount} Client{selectedCount === 1 ? "" : "s"}
                </>
              )}
            </BtnPrimary>
          </div>
        </div>
      </div>
    </div>
  );
}


function DLPair({ label, value, highlight = false }) {
  return (
    <div className="border-b border-dashed border-slate-200 pb-2">
      <div className="text-[10px] uppercase tracking-wider text-slate-500 font-bold">
        {label}
      </div>
      <div className={`font-mono font-bold ${highlight ? "text-red-600" : ""}`}>
        {value || "—"}
      </div>
    </div>
  );
}

function BalanceTile({ label, value, accent = "#0F172A", big = false }) {
  return (
    <div className="border-2 border-slate-200 px-4 py-3 relative">
      <div
        className="text-[10px] uppercase tracking-wider font-bold"
        style={{ color: accent }}
      >
        {label}
      </div>
      <div className={`font-mono font-bold ${big ? "text-2xl" : "text-lg"}`}>
        {value}
      </div>
      <div
        className="absolute left-0 top-0 bottom-0 w-1.5"
        style={{ background: accent }}
      />
    </div>
  );
}

function Section({ title, children }) {
  return (
    <div>
      <h3 className="text-[11px] uppercase tracking-[0.2em] font-bold text-[#C27842] mb-2 border-b border-slate-200 pb-1">
        {title}
      </h3>
      {children}
    </div>
  );
}

/* ------------------- GRN DIALOG ------------------- */
function GRNDialog({ invoiceMeta, onClose, onSaved }) {
  const [inv, setInv] = useState(null);
  const [existingGrnInfo, setExistingGrnInfo] = useState(null);
  const [form, setForm] = useState({
    grn_date: new Date().toISOString().slice(0, 10),
    client_reference: "",
    notes: "",
    lines: [],
  });
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    const invId = invoiceMeta?.id || invoiceMeta?._id;
    if (!invId) return;

    http.get(`/invoices/${invId}`).then(({ data }) => {
      setInv(data);

      const existingGrn = Array.isArray(data.grns) && data.grns.length > 0 ? data.grns[0] : null;
      const existingLines = existingGrn?.line_items || [];

      const rawLines = data.line_items_snapshot || data.line_items || [];
      const lines = rawLines.map((li, idx) => {
        const disp = Number(li.quantity ?? li.qty ?? 0);
        const sc = String(li.style_code || "").trim().toUpperCase();
        const col = String(li.color || "").trim().toUpperCase();
        const sz = String(li.size || "").trim();

        // 1. Match by exact style + color + size
        let matched = existingLines.find(
          (el) =>
            String(el.style_code || "").trim().toUpperCase() === sc &&
            String(el.color || "").trim().toUpperCase() === col &&
            String(el.size || "").trim() === sz
        );
        // 2. Match by style + color
        if (!matched) {
          matched = existingLines.find(
            (el) =>
              String(el.style_code || "").trim().toUpperCase() === sc &&
              String(el.color || "").trim().toUpperCase() === col
          );
        }
        // 3. Match by index if style matches
        if (!matched && existingLines[idx] && String(existingLines[idx].style_code || "").trim().toUpperCase() === sc) {
          matched = existingLines[idx];
        }

        const recv = matched != null && matched.received_qty != null ? Number(matched.received_qty) : disp;
        const rej = matched != null && matched.rejected_qty != null ? Number(matched.rejected_qty) : 0;
        const acc = matched != null && matched.accepted_qty != null ? Number(matched.accepted_qty) : Math.max(0, recv - rej);
        const reason = matched != null ? (matched.rejection_reason || "") : "";

        return {
          style_code: li.style_code || "",
          description: li.description || "",
          color: li.color || "",
          size: li.size || "",
          unit_price: Number(li.unit_price ?? li.rate ?? 0),
          dispatched_qty: disp,
          received_qty: recv,
          accepted_qty: acc,
          rejected_qty: rej,
          rejection_reason: reason,
        };
      });

      if (existingGrn) {
        setForm({
          grn_date: existingGrn.grn_date || new Date().toISOString().slice(0, 10),
          client_reference: existingGrn.client_reference || "",
          notes: existingGrn.notes || "",
          lines,
        });
        setExistingGrnInfo({
          grn_no: existingGrn.grn_no,
          grn_date: existingGrn.grn_date,
          updated_at: existingGrn.updated_at || existingGrn.created_at,
        });
      } else {
        setForm({
          grn_date: new Date().toISOString().slice(0, 10),
          client_reference: "",
          notes: "",
          lines,
        });
        setExistingGrnInfo(null);
      }
    });
  }, [invoiceMeta?.id, invoiceMeta?._id]);

  const updLine = (i, k, v) =>
    setForm((f) => {
      const lines = [...f.lines];
      lines[i] = { ...lines[i], [k]: v };
      if (k === "received_qty" || k === "rejected_qty") {
        const recv = Number(lines[i].received_qty || 0),
          rej = Number(lines[i].rejected_qty || 0);
        lines[i].accepted_qty = Math.max(0, recv - rej);
      }
      return { ...f, lines };
    });

  const submit = async () => {
    // Immediate frontend validation
    for (let i = 0; i < form.lines.length; i++) {
      const l = form.lines[i];
      const disp = Number(l.dispatched_qty || 0);
      const recv = Number(l.received_qty || 0);
      const rej = Number(l.rejected_qty || 0);
      const desc = l.style_code
        ? `${l.style_code} (${l.color}/${l.size})`
        : `Line #${i + 1}`;
      if (recv > disp) {
        alert(
          `Received quantity (${recv}) cannot exceed dispatched quantity (${disp}) for ${desc}.`,
        );
        return;
      }
      if (rej > recv) {
        alert(
          `Rejected quantity (${rej}) cannot exceed received quantity (${recv}) for ${desc}.`,
        );
        return;
      }
    }

    setSaving(true);
    try {
      const invId = invoiceMeta.id || invoiceMeta._id || inv?.id || inv?._id;
      await http.post("/grns", {
        invoice_id: invId,
        grn_date: form.grn_date,
        client_reference: form.client_reference,
        notes: form.notes,
        line_items: form.lines.map((l) => ({
          ...l,
          dispatched_qty: Number(l.dispatched_qty || 0),
          received_qty: Number(l.received_qty || 0),
          accepted_qty: Number(l.accepted_qty || 0),
          rejected_qty: Number(l.rejected_qty || 0),
        })),
      });
      onSaved();
    } catch (e) {
      alert("GRN failed: " + (e.response?.data?.detail || e.message));
    } finally {
      setSaving(false);
    }
  };

  if (!inv) return null;

  const grandTotal = Number(inv.grand_total || 0);
  const subTotal = Number(inv.subtotal || 0);
  const taxPct =
    Number(inv.cgst_rate || 0) +
    Number(inv.sgst_rate || 0) +
    Number(inv.igst_rate || 0);
  const taxMultiplier =
    taxPct > 0
      ? 1 + taxPct / 100
      : subTotal > 0 && grandTotal > 0
      ? grandTotal / subTotal
      : 1.0;

  let totDisp = 0;
  let totRecv = 0;
  let totRej = 0;
  let totAccepted = 0;
  let totalShortBase = 0;
  let totalShortGross = 0;

  form.lines.forEach((l) => {
    const disp = Number(l.dispatched_qty || 0);
    const recv = Number(l.received_qty || 0);
    const rej = Number(l.rejected_qty || 0);
    const acc = Number(l.accepted_qty || 0);
    const short = Math.max(0, disp - acc);

    totDisp += disp;
    totRecv += recv;
    totRej += rej;
    totAccepted += acc;

    const unitPrice =
      Number(l.unit_price || 0) ||
      (totDisp > 0 && subTotal > 0 ? subTotal / totDisp : 0);
    const lineBaseShort = short * unitPrice;
    totalShortBase += lineBaseShort;
    totalShortGross += lineBaseShort * taxMultiplier;
  });

  const totShort = Math.max(0, totDisp - totAccepted);
  const grnAdjustment = Math.round(totalShortGross * 100) / 100;
  const netExpectedPayable = Math.max(
    0,
    Math.round((grandTotal - grnAdjustment) * 100) / 100,
  );

  return (
    <div
      className="fixed inset-0 z-50 bg-black/50 grid place-items-center p-4"
      data-testid="grn-dialog"
    >
      <div className="bg-white w-full max-w-5xl max-h-[92vh] overflow-y-auto border-2 border-slate-200 shadow-2xl">
        <div className="bg-[#7C3AED] text-white px-6 py-4 flex items-baseline justify-between">
          <div>
            <div className="flex items-center gap-2">
              <span className="text-[10px] uppercase tracking-[0.2em] font-bold opacity-90">
                Goods Receipt Note
              </span>
              {existingGrnInfo?.grn_no && (
                <span className="bg-purple-900/60 text-purple-100 border border-purple-300/40 text-[10px] px-2 py-0.5 rounded font-mono font-bold">
                  {existingGrnInfo.grn_no}
                </span>
              )}
            </div>
            <div className="text-xl font-bold">
              {invoiceMeta.invoice_no} · {invoiceMeta.client_name}
            </div>
          </div>
          <button onClick={onClose} className="hover:bg-white/20 p-1">
            <X className="w-5 h-5" />
          </button>
        </div>
        <div className="p-6 space-y-4">
          {existingGrnInfo && (
            <div className="bg-emerald-50 border border-emerald-300 px-3 py-2 text-xs text-emerald-900 rounded flex items-center justify-between">
              <div className="flex items-center gap-2">
                <CheckCircle2 className="w-4 h-4 text-emerald-600 flex-shrink-0" />
                <span>
                  <b>Existing GRN Loaded:</b> Record{" "}
                  <span className="font-mono font-bold">{existingGrnInfo.grn_no}</span> (Date:{" "}
                  <span className="font-mono">{existingGrnInfo.grn_date}</span>) is preloaded below. Saving will update this note.
                </span>
              </div>
              <span className="text-[10px] font-bold uppercase tracking-wider bg-emerald-200 text-emerald-800 px-2 py-0.5 rounded">
                Active Record
              </span>
            </div>
          )}

          <div className="bg-amber-50 border border-amber-200 px-3 py-2 text-xs text-slate-700">
            Update the <b>Received qty</b> and <b>Rejected qty</b> per line as
            per the client's confirmation email.{" "}
            <b>Accepted = Received − Rejected</b>. Short / rejected pcs
            auto-reduce the invoice receivable in the ledger (including applicable GST) so payment received matches exactly.
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <div>
              <div className="text-[10px] uppercase tracking-wider text-slate-500 font-bold mb-1">
                GRN Date
              </div>
              <input
                type="date"
                value={form.grn_date}
                onChange={(e) =>
                  setForm((f) => ({ ...f, grn_date: e.target.value }))
                }
                data-testid="grn-date"
                className="w-full border-2 border-slate-300 px-3 py-2 font-mono text-sm focus:border-[#7C3AED] outline-none"
              />
            </div>
            <div>
              <div className="text-[10px] uppercase tracking-wider text-slate-500 font-bold mb-1">
                Client reference / email
              </div>
              <input
                value={form.client_reference}
                onChange={(e) =>
                  setForm((f) => ({ ...f, client_reference: e.target.value }))
                }
                placeholder="SIYARAM/GRN/2026/123"
                data-testid="grn-ref"
                className="w-full border-2 border-slate-300 px-3 py-2 font-mono text-sm focus:border-[#7C3AED] outline-none"
              />
            </div>
            <div>
              <div className="text-[10px] uppercase tracking-wider text-slate-500 font-bold mb-1">
                Notes
              </div>
              <input
                value={form.notes}
                onChange={(e) =>
                  setForm((f) => ({ ...f, notes: e.target.value }))
                }
                placeholder="Optional notes"
                data-testid="grn-notes"
                className="w-full border-2 border-slate-300 px-3 py-2 text-sm focus:border-[#7C3AED] outline-none"
              />
            </div>
          </div>

          {form.grn_date && (
            <div className="text-xs bg-purple-50 border border-purple-200 px-3 py-2 text-purple-900 rounded flex items-center justify-between font-mono">
              <span className="flex items-center gap-1.5">
                <span>🗓️</span>
                <span>
                  <b>Payment Due Date:</b>{" "}
                  {(() => {
                    try {
                      const d = new Date(form.grn_date);
                      d.setDate(d.getDate() + (invoiceMeta.payment_terms_days || 45));
                      return d.toISOString().slice(0, 10);
                    } catch {
                      return "—";
                    }
                  })()}{" "}
                  <span className="text-slate-600 font-sans text-[11px]">
                    ({invoiceMeta.payment_terms_days || 45} days credit from GRN Date)
                  </span>
                </span>
              </span>
              <span className="text-[10px] font-bold uppercase tracking-wider bg-purple-200 text-purple-800 px-2 py-0.5 rounded font-sans">
                Payment Clock Starts
              </span>
            </div>
          )}

          <table className="w-full text-xs border-2 border-slate-200">
            <thead className="bg-slate-50">
              <tr className="text-left text-[10px] uppercase tracking-wider text-slate-600">
                <th className="px-2 py-2 font-bold">Style</th>
                <th className="px-2 py-2 font-bold">Color</th>
                <th className="px-2 py-2 font-bold">Size</th>
                <th className="px-2 py-2 font-bold text-right">Dispatched</th>
                <th className="px-2 py-2 font-bold text-right">Received</th>
                <th className="px-2 py-2 font-bold text-right">Rejected</th>
                <th className="px-2 py-2 font-bold text-right">Accepted</th>
                <th className="px-2 py-2 font-bold">Rejection reason</th>
              </tr>
            </thead>
            <tbody>
              {form.lines.map((l, i) => {
                const isOverDispatched =
                  Number(l.received_qty || 0) > Number(l.dispatched_qty || 0);
                const isOverReceived =
                  Number(l.rejected_qty || 0) > Number(l.received_qty || 0);

                return (
                  <tr
                    key={i}
                    className={`border-t border-slate-100 ${
                      isOverDispatched || isOverReceived ? "bg-red-50/50" : ""
                    }`}
                    data-testid={`grn-line-${i}`}
                  >
                    <td className="px-2 py-1.5 font-mono">{l.style_code}</td>
                    <td className="px-2 py-1.5">{l.color}</td>
                    <td className="px-2 py-1.5 font-mono">{l.size}</td>
                    <td className="px-2 py-1.5 text-right font-mono">
                      {l.dispatched_qty}
                    </td>
                    <td className="px-2 py-1">
                      <input
                        type="number"
                        min="0"
                        max={l.dispatched_qty}
                        value={l.received_qty}
                        onChange={(e) =>
                          updLine(i, "received_qty", e.target.value)
                        }
                        data-testid={`grn-recv-${i}`}
                        className={`w-20 border px-2 py-1 font-mono text-right outline-none ${
                          isOverDispatched
                            ? "border-red-500 bg-red-50 text-red-700 font-bold"
                            : "border-slate-300 focus:border-[#7C3AED]"
                        }`}
                        title={
                          isOverDispatched
                            ? `Cannot exceed dispatched qty (${l.dispatched_qty})`
                            : ""
                        }
                      />
                    </td>
                    <td className="px-2 py-1">
                      <input
                        type="number"
                        min="0"
                        max={l.received_qty}
                        value={l.rejected_qty}
                        onChange={(e) =>
                          updLine(i, "rejected_qty", e.target.value)
                        }
                        data-testid={`grn-rej-${i}`}
                        className={`w-20 border px-2 py-1 font-mono text-right outline-none ${
                          isOverReceived
                            ? "border-red-500 bg-red-50 text-red-700 font-bold"
                            : "border-slate-300 focus:border-[#7C3AED]"
                        }`}
                        title={
                          isOverReceived
                            ? `Cannot exceed received qty (${l.received_qty})`
                            : ""
                        }
                      />
                    </td>
                    <td className="px-2 py-1.5 text-right font-mono font-bold text-[#16A34A]">
                      {l.accepted_qty}
                    </td>
                    <td className="px-2 py-1">
                      <input
                        value={l.rejection_reason}
                        onChange={(e) =>
                          updLine(i, "rejection_reason", e.target.value)
                        }
                        data-testid={`grn-reason-${i}`}
                        placeholder={l.rejected_qty > 0 ? "Reason required" : ""}
                        className="w-full border border-slate-300 px-2 py-1 text-xs focus:border-[#7C3AED] outline-none"
                      />
                    </td>
                  </tr>
                );
              })}
            </tbody>

            <tfoot className="bg-slate-900 text-white">
              <tr>
                <td
                  colSpan="3"
                  className="px-2 py-2 font-bold text-[#C27842] uppercase tracking-wider text-[10px]"
                >
                  Totals
                </td>
                <td className="px-2 py-2 text-right font-mono">{totDisp}</td>
                <td className="px-2 py-2 text-right font-mono">{totRecv}</td>
                <td className="px-2 py-2 text-right font-mono text-red-300">{totRej}</td>
                <td className="px-2 py-2 text-right font-mono font-bold text-emerald-400">
                  {totAccepted}
                </td>
                <td className="px-2 py-2 text-right text-[10px] uppercase tracking-wider text-slate-300">
                  Short: <b className="text-red-300 font-mono text-xs">{totShort}</b>
                </td>
              </tr>
            </tfoot>
          </table>

          {/* Real-time Shortage & Receivable Impact Summary */}
          <div className="bg-slate-50 border border-slate-200 p-3 rounded space-y-2">
            <div className="flex items-center justify-between text-xs border-b border-slate-200 pb-2">
              <span className="font-bold text-slate-700 uppercase tracking-wider text-[10px]">
                Financial Settlement Breakdown
              </span>
              <span className="text-[11px] text-slate-500 font-mono">
                {taxPct > 0 ? `GST Rate: ${taxPct}%` : "GST Included"}
              </span>
            </div>
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 pt-1">
              <div className="bg-white border border-slate-200 p-2.5 rounded">
                <div className="text-[10px] uppercase tracking-wider text-slate-500 font-bold">
                  Original Invoice Total
                </div>
                <div className="text-base font-bold font-mono text-slate-800 mt-0.5">
                  {inr(grandTotal)}
                </div>
                <div className="text-[10px] text-slate-400">
                  {totDisp} pairs dispatched
                </div>
              </div>

              <div className={`p-2.5 rounded border ${
                grnAdjustment > 0
                  ? "bg-amber-50/70 border-amber-300 text-amber-900"
                  : "bg-white border-slate-200 text-slate-700"
              }`}>
                <div className="text-[10px] uppercase tracking-wider font-bold flex items-center justify-between">
                  <span>GRN Shortage Deduction</span>
                  {totShort > 0 && (
                    <span className="text-[9px] px-1.5 py-0.2 rounded bg-amber-200 text-amber-800 font-mono">
                      -{totShort} pcs
                    </span>
                  )}
                </div>
                <div className={`text-base font-bold font-mono mt-0.5 ${
                  grnAdjustment > 0 ? "text-amber-700" : "text-slate-800"
                }`}>
                  {grnAdjustment > 0 ? `- ${inr(grnAdjustment)}` : inr(0)}
                </div>
                <div className="text-[10px] opacity-80">
                  {grnAdjustment > 0
                    ? `Base: -${inr(totalShortBase)} | GST: -${inr(grnAdjustment - totalShortBase)}`
                    : "No shortage recorded"}
                </div>
              </div>

              <div className="bg-emerald-50 border border-emerald-300 p-2.5 rounded text-emerald-900">
                <div className="text-[10px] uppercase tracking-wider font-bold text-emerald-800">
                  Expected Net Receivable
                </div>
                <div className="text-base font-bold font-mono text-emerald-700 mt-0.5">
                  {inr(netExpectedPayable)}
                </div>
                <div className="text-[10px] text-emerald-700/80">
                  {totShort > 0
                    ? `Matches ${totAccepted} accepted pairs (receivable & ledger balance)`
                    : "Full shipment accepted"}
                </div>
              </div>
            </div>
          </div>

          <div className="flex gap-2 pt-2 border-t border-slate-200">
            <BtnPrimary
              onClick={submit}
              disabled={saving}
              data-testid="grn-submit"
              className="bg-[#7C3AED] border-[#7C3AED] hover:bg-[#5B21B6]"
            >
              {saving ? "Saving…" : existingGrnInfo ? "Update GRN" : "Save GRN"}
            </BtnPrimary>
            <BtnSecondary onClick={onClose}>Cancel</BtnSecondary>
          </div>
        </div>
      </div>
    </div>
  );
}

/* ------------------- PAYMENT DIALOG ------------------- */
export function PaymentDialog({
  invoiceMeta,
  onClose,
  onSaved,
  bankAccounts: propBankAccounts,
  cashAccounts: propCashAccounts,
}) {
  const [bankAccounts, setBankAccounts] = useState(propBankAccounts || []);
  const [cashAccounts, setCashAccounts] = useState(propCashAccounts || []);
  const [form, setForm] = useState({
    amount: invoiceMeta.outstanding || 0,
    payment_date: new Date().toISOString().slice(0, 10),
    mode: "NEFT",
    reference: "",
    bank: "",
    account_type: "bank",
    bank_account_id: "",
    cash_account_id: "",
    notes: "",
  });
  const [saving, setSaving] = useState(false);
  const set = (k, v) => setForm((f) => ({ ...f, [k]: v }));

  useEffect(() => {
    if (propBankAccounts && propBankAccounts.length > 0) {
      setBankAccounts(propBankAccounts);
      return;
    }
    let mounted = true;
    http
      .get("/banking/accounts", { params: { active: true } })
      .then((res) => {
        if (!mounted) return;
        const list = Array.isArray(res?.data) ? res.data : res?.data?.items || [];
        setBankAccounts(list);
      })
      .catch((err) => {
        console.error("Failed to load bank accounts for PaymentDialog:", err);
      });
    return () => {
      mounted = false;
    };
  }, [propBankAccounts]);

  useEffect(() => {
    if (propCashAccounts && propCashAccounts.length > 0) {
      setCashAccounts(propCashAccounts);
      return;
    }
    let mounted = true;
    http
      .get("/banking/cash-accounts")
      .then((res) => {
        if (!mounted) return;
        const list = Array.isArray(res?.data?.cash_accounts)
          ? res.data.cash_accounts
          : Array.isArray(res?.data?.items)
          ? res.data.items
          : Array.isArray(res?.data)
          ? res.data
          : [];
        setCashAccounts(list);
      })
      .catch((err) => {
        console.error("Failed to load cash accounts for PaymentDialog:", err);
      });
    return () => {
      mounted = false;
    };
  }, [propCashAccounts]);

  const handleModeChange = (newMode) => {
    setForm((f) => {
      const updated = { ...f, mode: newMode };
      if (newMode === "Cash" && f.account_type !== "cash" && cashAccounts.length > 0) {
        const matched = cashAccounts.find((c) => c.source_bank_account_id === f.bank_account_id) || cashAccounts[0];
        if (matched) {
          const cId = matched.id || matched._id;
          updated.account_type = "cash";
          updated.cash_account_id = cId;
          updated.bank_account_id = matched.source_bank_account_id || "";
          updated.bank = matched.name || "Cash Account";
        }
      } else if (newMode !== "Cash" && f.account_type === "cash" && bankAccounts.length > 0) {
        const matched = bankAccounts.find((b) => (b.id || b._id) === f.bank_account_id) || bankAccounts[0];
        if (matched) {
          const bId = matched.id || matched._id;
          updated.account_type = "bank";
          updated.bank_account_id = bId;
          updated.cash_account_id = "";
          updated.bank = matched.bank_name || matched.name || "Bank";
        }
      }
      return updated;
    });
  };

  const handleAccountChange = (val) => {
    if (!val) {
      setForm((f) => ({
        ...f,
        account_type: "bank",
        bank_account_id: "",
        cash_account_id: "",
        bank: "",
      }));
      return;
    }

    const cashAcc = cashAccounts.find(
      (c) => (c.id || c._id) === val || `cash_${c.id || c._id}` === val
    );
    if (cashAcc || val.startsWith("cash_")) {
      const ca = cashAcc || cashAccounts.find((c) => `cash_${c.id || c._id}` === val);
      const cId = ca ? (ca.id || ca._id) : val.replace(/^cash_/, "");
      const bankName = ca ? (ca.name || `Cash (${ca.bank_name || "Bank"})`) : "Cash Account";
      setForm((f) => ({
        ...f,
        account_type: "cash",
        cash_account_id: cId,
        bank_account_id: ca?.source_bank_account_id || "",
        bank: bankName,
        mode: f.mode === "NEFT" || f.mode === "RTGS" ? "Cash" : f.mode,
      }));
      return;
    }

    const bankAcc = bankAccounts.find(
      (b) => (b.id || b._id) === val || `bank_${b.id || b._id}` === val
    );
    const bId = bankAcc ? (bankAcc.id || bankAcc._id) : val.replace(/^bank_/, "");
    const bankName = bankAcc ? (bankAcc.bank_name || bankAcc.name || f.bank) : f.bank;
    setForm((f) => ({
      ...f,
      account_type: "bank",
      bank_account_id: bId,
      cash_account_id: "",
      bank: bankName,
    }));
  };

  const submit = async () => {
    if (!Number(form.amount)) return alert("Amount must be > 0");
    if (!form.bank_account_id && !form.cash_account_id) return alert("Please select a bank account");
    setSaving(true);
    try {
      const payload = {
        invoice_ids: [invoiceMeta.id],
        amount: Number(form.amount),
        payment_date: form.payment_date,
        mode: form.mode,
        reference: form.reference,
        bank: form.bank,
        bank_account_id: form.bank_account_id,
        notes: form.notes,
      };
      if (form.account_type === "cash") {
        payload.account_type = "cash";
        payload.cash_account_id = form.cash_account_id;
      }
      await http.post("/payments", payload);
      onSaved();
    } catch (e) {
      alert("Payment failed: " + (e.response?.data?.detail || e.message));
    } finally {
      setSaving(false);
    }
  };

  const currentSelectValue =
    form.account_type === "cash"
      ? (form.cash_account_id ? (cashAccounts.some(c => (c.id || c._id) === form.cash_account_id) ? `cash_${form.cash_account_id}` : form.cash_account_id) : "")
      : (form.bank_account_id || "");

  return (
    <div
      className="fixed inset-0 z-50 bg-black/50 grid place-items-center p-4"
      data-testid="payment-dialog"
    >
      <div className="bg-white w-full max-w-2xl border-2 border-slate-200 shadow-2xl">
        <div className="bg-[#16A34A] text-white px-6 py-4 flex items-baseline justify-between">
          <div>
            <div className="text-[10px] uppercase tracking-[0.2em] font-bold opacity-90">
              Record Payment
            </div>
            <div className="text-xl font-bold">
              {invoiceMeta.invoice_no} · {invoiceMeta.client_name}
            </div>
          </div>
          <button onClick={onClose} className="hover:bg-white/20 p-1">
            <X className="w-5 h-5" />
          </button>
        </div>
        <div className="p-6 space-y-4">
          <div className="grid grid-cols-2 gap-3">
            <BalanceTile
              label="Invoice Total"
              value={inr(invoiceMeta.net_amount || 0)}
            />
            <BalanceTile
              label="Outstanding"
              value={inr(invoiceMeta.outstanding || 0)}
              accent="#C27842"
              big
            />
          </div>

          <div className="grid grid-cols-2 gap-3">
            <Field label="Amount received">
              <input
                type="number"
                min="0"
                step="0.01"
                value={form.amount}
                onChange={(e) => set("amount", e.target.value)}
                data-testid="pay-amount"
                className="w-full border-2 border-slate-300 px-3 py-2 font-mono text-lg focus:border-[#16A34A] outline-none"
              />
            </Field>
            <Field label="Payment date">
              <input
                type="date"
                value={form.payment_date}
                onChange={(e) => set("payment_date", e.target.value)}
                data-testid="pay-date"
                className="w-full border-2 border-slate-300 px-3 py-2 font-mono text-sm focus:border-[#16A34A] outline-none"
              />
            </Field>
            <Field label="Mode">
              <select
                value={form.mode}
                onChange={(e) => handleModeChange(e.target.value)}
                data-testid="pay-mode"
                className="w-full border-2 border-slate-300 px-3 py-2 text-sm focus:border-[#16A34A] outline-none"
              >
                {PAYMENT_MODES.map((m) => (
                  <option key={m} value={m}>
                    {m}
                  </option>
                ))}
              </select>
            </Field>
            <Field label="Deposit / Receiving Account *">
              <select
                value={currentSelectValue}
                onChange={(e) => handleAccountChange(e.target.value)}
                data-testid="pay-bank-account"
                className="w-full border-2 border-slate-300 px-3 py-2 text-sm focus:border-[#16A34A] outline-none"
                required
              >
                <option value="">-- Select Bank Account --</option>
                {bankAccounts.length > 0 && (
                  <optgroup label="🏦 Bank Accounts">
                    {bankAccounts.map((acc) => {
                      const id = acc.id || acc._id;
                      return (
                        <option key={`bank_${id}`} value={id}>
                          {`${acc.name} (${acc.bank_name || "Bank"}${acc.account_number_last4 ? ` - ••${acc.account_number_last4}` : ""})`}
                        </option>
                      );
                    })}
                  </optgroup>
                )}
                {cashAccounts.length > 0 && (
                  <optgroup label="💵 Cash Accounts">
                    {cashAccounts.map((ca) => {
                      const id = ca.id || ca._id;
                      return (
                        <option key={`cash_${id}`} value={`cash_${id}`}>
                          {`${ca.name || "Cash"} (In Hand: ₹${Number(ca.current_balance || 0).toLocaleString("en-IN")})`}
                        </option>
                      );
                    })}
                  </optgroup>
                )}
              </select>
              {form.account_type === "cash" && (
                <div className="text-[11px] text-emerald-700 font-medium mt-1 flex items-center gap-1">
                  💵 Physical Cash Account selected: funds will increase Cash in Hand.
                </div>
              )}
            </Field>
            <Field label="Reference (UTR / Cheque #)">
              <input
                value={form.reference}
                onChange={(e) => set("reference", e.target.value)}
                data-testid="pay-ref"
                placeholder={form.account_type === "cash" ? "Cash Receipt # / Memo" : "NEFT-UTR-XXXXXXXX"}
                className="w-full border-2 border-slate-300 px-3 py-2 font-mono text-sm focus:border-[#16A34A] outline-none"
              />
            </Field>
            <Field label="Bank / Counter">
              <input
                value={form.bank}
                onChange={(e) => set("bank", e.target.value)}
                data-testid="pay-bank"
                placeholder={form.account_type === "cash" ? "Cash Counter / Drawer" : "HDFC / ICICI / SBI"}
                className="w-full border-2 border-slate-300 px-3 py-2 text-sm focus:border-[#16A34A] outline-none"
              />
            </Field>
            <Field label="Notes" className="col-span-2">
              <input
                value={form.notes}
                onChange={(e) => set("notes", e.target.value)}
                data-testid="pay-notes"
                className="w-full border-2 border-slate-300 px-3 py-2 text-sm focus:border-[#16A34A] outline-none"
              />
            </Field>
          </div>

          <div className="flex gap-2 pt-3 border-t border-slate-200">
            <BtnPrimary
              onClick={submit}
              disabled={saving}
              data-testid="pay-submit"
              className="bg-[#16A34A] border-[#16A34A] hover:bg-[#0F7A36]"
            >
              {saving ? "Saving…" : "Save payment"}
            </BtnPrimary>
            <BtnSecondary onClick={onClose}>Cancel</BtnSecondary>
          </div>
        </div>
      </div>
    </div>
  );
}

function Field({ label, children, className }) {
  return (
    <div className={className}>
      <label className="text-[10px] uppercase tracking-wider font-bold text-slate-500 mb-1 block">
        {label}
      </label>
      {children}
    </div>
  );
}

function DeleteConfirmDialog({ invoice, onClose, onDeleted }) {
  const [deleting, setDeleting] = useState(false);

  const handleDelete = async () => {
    setDeleting(true);
    try {
      await http.delete(`/invoices/${invoice.id}`);
      onDeleted();
    } catch (err) {
      alert(
        "Failed to delete invoice: " +
          (err.response?.data?.detail || err.message),
      );
      setDeleting(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 bg-black/50 grid place-items-center p-4"
      data-testid="delete-dialog"
    >
      <div className="bg-white w-full max-w-md border-2 border-red-200 shadow-2xl">
        <div className="bg-red-600 text-white px-6 py-4 flex items-baseline justify-between">
          <div>
            <div className="text-[10px] uppercase tracking-[0.2em] font-bold opacity-90">
              Confirm Delete
            </div>
            <div className="text-xl font-bold">{invoice.invoice_no}</div>
          </div>
          <button onClick={onClose} className="hover:bg-white/20 p-1">
            <X className="w-5 h-5" />
          </button>
        </div>
        <div className="p-6 space-y-4">
          <p className="text-sm text-slate-700">
            Are you sure you want to delete invoice <b>{invoice.invoice_no}</b>?
            This action cannot be undone.
          </p>
          <div className="bg-amber-50 border border-amber-200 px-3 py-2 text-xs text-slate-700">
            <b>Note:</b> This will also delete any associated payments and
            revert the original production jobs back to the "Dispatched" state.
          </div>
          <div className="flex gap-2 pt-4 border-t border-slate-200">
            <BtnPrimary
              onClick={handleDelete}
              disabled={deleting}
              className="bg-red-600 border-red-600 hover:bg-red-700"
            >
              {deleting ? "Deleting…" : "Yes, Delete"}
            </BtnPrimary>
            <BtnSecondary onClick={onClose}>Cancel</BtnSecondary>
          </div>
        </div>
      </div>
    </div>
  );
}

/* ------------------- WEEKLY CASH INFLOW FORECAST WIDGET ------------------- */
function WeeklyCashInflowForecast({ forecast, onSelectInvoice, onRecordGRN }) {
  const [viewMode, setViewMode] = useState("weekly"); // 'weekly' | 'date'
  const [selectedWeekIdx, setSelectedWeekIdx] = useState(() => {
    // default to first non-empty week if available
    const firstActive = (forecast.weeks || []).findIndex((w) => w.total_amount > 0);
    return firstActive !== -1 ? firstActive : 0;
  });
  const [isCollapsed, setIsCollapsed] = useState(false);

  const weeks = forecast.weeks || [];
  const selectedWeek = weeks[selectedWeekIdx] || weeks[0];
  const overdue = forecast.overdue || { total_amount: 0, invoices: [] };
  const awaitingGrn = forecast.awaiting_grn || { total_amount: 0, invoices: [] };
  const byDate = forecast.by_date || [];

  return (
    <Card className="overflow-hidden border-2 border-purple-300 shadow-md" data-testid="cash-inflow-forecast-card">
      {/* Header Banner */}
      <div className="bg-gradient-to-r from-slate-900 via-purple-950 to-slate-900 text-white px-5 py-4 flex flex-col md:flex-row md:items-center md:justify-between gap-3 border-b border-purple-900/50">
        <div className="flex items-center gap-3">
          <div className="p-2.5 bg-purple-600/30 border border-purple-400/40 rounded-lg text-purple-300">
            <CalendarDays className="w-5 h-5" />
          </div>
          <div>
            <div className="flex items-center gap-2">
              <h2 className="text-base font-bold text-white tracking-wide flex items-center gap-2">
                Cash Inflow & Vendor Payment Planning Schedule
              </h2>
              <span className="text-[10px] uppercase font-bold tracking-wider bg-purple-500/30 text-purple-200 border border-purple-400/30 px-2 py-0.5 rounded">
                GRN 45-Day Clock
              </span>
            </div>
            <p className="text-xs text-purple-200/80 mt-0.5">
              Exact weekly dates & expected client receivables so you know when cash arrives and can safely commit vendor payments.
            </p>
          </div>
        </div>

        <div className="flex items-center gap-2.5 self-end md:self-auto">
          <div className="flex bg-slate-800/80 p-0.5 rounded border border-slate-700 text-xs">
            <button
              onClick={() => setViewMode("weekly")}
              className={`px-3 py-1 font-semibold rounded transition-colors ${
                viewMode === "weekly"
                  ? "bg-purple-600 text-white"
                  : "text-slate-300 hover:text-white"
              }`}
            >
              Weekly Forecast
            </button>
            <button
              onClick={() => setViewMode("date")}
              className={`px-3 py-1 font-semibold rounded transition-colors ${
                viewMode === "date"
                  ? "bg-purple-600 text-white"
                  : "text-slate-300 hover:text-white"
              }`}
            >
              Exact Date Timeline ({byDate.length})
            </button>
          </div>

          <button
            onClick={() => setIsCollapsed(!isCollapsed)}
            className="text-slate-400 hover:text-white p-1 rounded hover:bg-slate-800"
            title={isCollapsed ? "Expand" : "Collapse"}
          >
            {isCollapsed ? <ChevronDown className="w-5 h-5" /> : <ChevronUp className="w-5 h-5" />}
          </button>
        </div>
      </div>

      {!isCollapsed && (
        <div className="p-4 sm:p-5 space-y-5 bg-slate-50/50">
          {/* Summary Stats Row */}
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <div className="bg-white border-2 border-slate-200 p-3 rounded-lg flex items-center justify-between">
              <div>
                <div className="text-[10px] uppercase tracking-wider font-bold text-slate-500">
                  Total Scheduled Inflows
                </div>
                <div className="text-xl font-bold font-mono text-slate-900 mt-0.5">
                  {inr(forecast.total_scheduled || 0)}
                </div>
                <div className="text-[11px] text-[#16A34A] font-semibold mt-0.5 flex items-center gap-1">
                  <CheckCircle2 className="w-3.5 h-3.5" />
                  GRN verified & locked into 45-day cycle
                </div>
              </div>
              <div className="p-2.5 bg-green-50 rounded-full text-[#16A34A]">
                <IndianRupee className="w-5 h-5" />
              </div>
            </div>

            <div className="bg-white border-2 border-slate-200 p-3 rounded-lg flex items-center justify-between">
              <div>
                <div className="text-[10px] uppercase tracking-wider font-bold text-slate-500">
                  Dispatched · Awaiting GRN
                </div>
                <div className="text-xl font-bold font-mono text-amber-600 mt-0.5">
                  {inr(awaitingGrn.total_amount || 0)}
                </div>
                <div className="text-[11px] text-slate-500 mt-0.5">
                  {awaitingGrn.invoice_count} invoice{awaitingGrn.invoice_count !== 1 ? "s" : ""} pending client receipt
                </div>
              </div>
              <div className="p-2.5 bg-amber-50 rounded-full text-amber-600">
                <Clock className="w-5 h-5" />
              </div>
            </div>

            <div className="bg-white border-2 border-slate-200 p-3 rounded-lg flex items-center justify-between">
              <div>
                <div className="text-[10px] uppercase tracking-wider font-bold text-slate-500">
                  Total AR Pipeline
                </div>
                <div className="text-xl font-bold font-mono text-[#7C3AED] mt-0.5">
                  {inr(forecast.total_pipeline || 0)}
                </div>
                <div className="text-[11px] text-slate-500 mt-0.5">
                  Scheduled + Awaiting GRN
                </div>
              </div>
              <div className="p-2.5 bg-purple-50 rounded-full text-[#7C3AED]">
                <TrendingUp className="w-5 h-5" />
              </div>
            </div>
          </div>

          {/* VIEW MODE 1: WEEKLY FORECAST BUCKETS */}
          {viewMode === "weekly" && (
            <div className="space-y-4">
              {/* Weekly Tabs / Cards */}
              <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-8 gap-2">
                {weeks.map((w, idx) => {
                  const isSelected = selectedWeekIdx === idx;
                  const hasAmount = w.total_amount > 0;
                  return (
                    <button
                      key={idx}
                      onClick={() => setSelectedWeekIdx(idx)}
                      className={`text-left p-3 rounded-lg border-2 transition-all flex flex-col justify-between relative ${
                        isSelected
                          ? "bg-purple-900 text-white border-purple-900 shadow-md ring-2 ring-purple-400/50"
                          : hasAmount
                          ? "bg-white border-purple-200 hover:border-purple-400 text-slate-800"
                          : "bg-slate-100/70 border-slate-200 text-slate-400 hover:border-slate-300"
                      }`}
                    >
                      <div>
                        <div className="flex items-center justify-between">
                          <span
                            className={`text-[10px] font-bold uppercase tracking-wider ${
                              isSelected ? "text-purple-200" : hasAmount ? "text-purple-700" : "text-slate-400"
                            }`}
                          >
                            {w.label}
                          </span>
                          {hasAmount && (
                            <span
                              className={`w-2 h-2 rounded-full ${
                                isSelected ? "bg-green-400" : "bg-purple-500"
                              }`}
                            />
                          )}
                        </div>
                        <div className={`text-[10px] font-mono mt-0.5 ${isSelected ? "text-purple-300" : "text-slate-500"}`}>
                          {w.display_range}
                        </div>
                      </div>

                      <div className="mt-3">
                        <div className="font-mono text-sm sm:text-base font-bold truncate">
                          {inr(w.total_amount)}
                        </div>
                        <div className={`text-[10px] ${isSelected ? "text-purple-200" : "text-slate-400"}`}>
                          {w.invoice_count} inv
                        </div>
                      </div>
                    </button>
                  );
                })}
              </div>

              {/* Selected Week Detailed Inflow Table & Vendor Promise Recommendation */}
              {selectedWeek && (
                <div className="bg-white border-2 border-purple-200 rounded-lg p-4 space-y-3">
                  <div className="flex flex-col sm:flex-row sm:items-center justify-between pb-3 border-b border-slate-200 gap-2">
                    <div>
                      <div className="text-xs uppercase tracking-wider font-bold text-purple-700">
                        {selectedWeek.label} · {selectedWeek.display_range}
                      </div>
                      <div className="text-lg font-bold text-slate-900 mt-0.5">
                        Expected Inflow: <span className="text-purple-700 font-mono">{inr(selectedWeek.total_amount)}</span>{" "}
                        <span className="text-xs font-normal text-slate-500">
                          ({selectedWeek.invoice_count} invoice{selectedWeek.invoice_count !== 1 ? "s" : ""} due)
                        </span>
                      </div>
                    </div>

                    {selectedWeek.total_amount > 0 && (
                      <div className="bg-purple-50 border border-purple-200 px-3 py-1.5 rounded-md text-xs text-purple-900 flex items-center gap-2">
                        <span>🤝</span>
                        <span>
                          <b>Vendor Promise Safe Amount:</b> You can promise up to{" "}
                          <b className="font-mono text-[#16A34A]">{inr(selectedWeek.total_amount)}</b> during this week.
                        </span>
                      </div>
                    )}
                  </div>

                  {selectedWeek.invoices.length === 0 ? (
                    <div className="text-center py-8 text-sm text-slate-400">
                      No client invoices are scheduled to mature during {selectedWeek.label} ({selectedWeek.display_range}).
                    </div>
                  ) : (
                    <div className="overflow-x-auto">
                      <table className="w-full text-xs">
                        <thead className="bg-slate-50 border-b border-slate-200 text-slate-600 uppercase text-[10px] tracking-wider">
                          <tr>
                            <th className="px-3 py-2 text-left font-bold">Expected Inflow Date</th>
                            <th className="px-3 py-2 text-left font-bold">Timeline</th>
                            <th className="px-3 py-2 text-left font-bold">Invoice #</th>
                            <th className="px-3 py-2 text-left font-bold">Client Name</th>
                            <th className="px-3 py-2 text-left font-bold">GRN Date</th>
                            <th className="px-3 py-2 text-right font-bold">Expected Cash Inflow</th>
                            <th className="px-3 py-2 text-left font-bold">Vendor Payment Recommendation</th>
                            <th className="px-3 py-2 text-right font-bold">Action</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-100">
                          {selectedWeek.invoices.map((inv, i) => (
                            <tr key={i} className="hover:bg-purple-50/40">
                              <td className="px-3 py-2 font-mono font-bold text-slate-900">
                                {inv.due_date}
                              </td>
                              <td className="px-3 py-2">
                                <span className={`text-[10px] font-semibold px-1.5 py-0.5 rounded ${
                                  inv.days_to_due < 0
                                    ? "bg-red-100 text-red-700"
                                    : inv.days_to_due <= 7
                                    ? "bg-amber-100 text-amber-800"
                                    : "bg-slate-100 text-slate-700"
                                }`}>
                                  {inv.days_to_due < 0
                                    ? `${-inv.days_to_due}d overdue`
                                    : `in ${inv.days_to_due} days`}
                                </span>
                              </td>
                              <td className="px-3 py-2 font-mono font-bold text-purple-700">
                                {inv.invoice_no}
                              </td>
                              <td className="px-3 py-2 font-medium text-slate-800">
                                {inv.client_name}
                              </td>
                              <td className="px-3 py-2 font-mono text-slate-600">
                                <span className="bg-purple-50 text-purple-700 px-1.5 py-0.5 rounded border border-purple-200">
                                  {inv.grn_date} (+45d)
                                </span>
                              </td>
                              <td className="px-3 py-2 text-right font-mono font-bold text-[#16A34A] text-sm">
                                {inr(inv.outstanding)}
                              </td>
                              <td className="px-3 py-2 text-[11px] text-slate-600">
                                Safe to promise vendors on or after <b>{inv.due_date}</b>
                              </td>
                              <td className="px-3 py-2 text-right">
                                <button
                                  onClick={() => onSelectInvoice(inv.id)}
                                  className="text-slate-500 hover:text-purple-700 p-1"
                                  title="View Invoice"
                                >
                                  <Eye className="w-4 h-4" />
                                </button>
                              </td>
                            </tr>
                          ))}
                        </tbody>
                        <tfoot className="bg-purple-50/70 border-t border-purple-200 font-bold">
                          <tr>
                            <td colSpan="5" className="px-3 py-2 text-purple-900 uppercase text-[10px] tracking-wider">
                              Week Total Inflow
                            </td>
                            <td className="px-3 py-2 text-right font-mono text-purple-900 text-sm">
                              {inr(selectedWeek.total_amount)}
                            </td>
                            <td colSpan="2" className="px-3 py-2 text-[10px] text-purple-700">
                              Available for supplier payments
                            </td>
                          </tr>
                        </tfoot>
                      </table>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}

          {/* VIEW MODE 2: EXACT DATE TIMELINE */}
          {viewMode === "date" && (
            <div className="bg-white border-2 border-purple-200 rounded-lg p-4 space-y-4">
              <div className="text-xs uppercase tracking-wider font-bold text-purple-700 border-b border-slate-200 pb-2 flex items-center justify-between">
                <span>Exact Due Dates & Inflow Amounts</span>
                <span className="text-slate-500 font-normal">Sorted chronologically by GRN maturity date</span>
              </div>

              {byDate.length === 0 ? (
                <div className="text-center py-8 text-sm text-slate-400">
                  No scheduled due dates available. Record GRNs for pending invoices to populate the timeline.
                </div>
              ) : (
                <div className="space-y-3">
                  {byDate.map((group, idx) => (
                    <div key={idx} className="border-2 border-slate-200 rounded-lg overflow-hidden hover:border-purple-300 transition-colors">
                      <div className="bg-slate-50 px-4 py-2.5 flex items-center justify-between border-b border-slate-200">
                        <div className="flex items-center gap-3">
                          <div className="p-1.5 bg-purple-100 text-purple-700 rounded font-mono font-bold text-xs">
                            {group.date}
                          </div>
                          <div>
                            <span className="font-bold text-slate-900 text-sm">{group.formatted_date}</span>
                            <span className="text-xs text-slate-500 ml-2">
                              ({group.days_to_go < 0 ? `${-group.days_to_go} days overdue` : `in ${group.days_to_go} days`})
                            </span>
                          </div>
                        </div>

                        <div className="text-right">
                          <span className="text-[10px] uppercase font-bold text-slate-500 mr-2">Inflow On This Date:</span>
                          <span className="font-mono font-bold text-base text-[#16A34A]">
                            {inr(group.total_amount)}
                          </span>
                        </div>
                      </div>

                      <div className="p-3 bg-white">
                        <div className="text-[11px] text-slate-600 mb-2 flex items-center gap-1.5">
                          <Coins className="w-3.5 h-3.5 text-purple-600" />
                          <span>
                            <b>Vendor Payment Promise:</b> You will receive <b>{inr(group.total_amount)}</b> from{" "}
                            {group.invoices.map((i) => i.client_name).join(", ")}. You can promise vendors payment for{" "}
                            <b>{group.formatted_date}</b>.
                          </span>
                        </div>

                        <div className="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-3 gap-2">
                          {group.invoices.map((inv, invIdx) => (
                            <div
                              key={invIdx}
                              onClick={() => onSelectInvoice(inv.id)}
                              className="p-2.5 rounded border border-slate-200 bg-slate-50/50 hover:bg-purple-50 hover:border-purple-300 cursor-pointer flex items-center justify-between"
                            >
                              <div>
                                <div className="font-mono font-bold text-purple-700 text-xs">{inv.invoice_no}</div>
                                <div className="text-[11px] text-slate-600 truncate max-w-[180px]">{inv.client_name}</div>
                                <div className="text-[10px] text-slate-400 font-mono">GRN: {inv.grn_date}</div>
                              </div>
                              <div className="text-right font-mono font-bold text-xs text-[#16A34A]">
                                {inr(inv.outstanding)}
                              </div>
                            </div>
                          ))}
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}

          {/* AWAITING GRN UNSCHEDULED SECTION */}
          {awaitingGrn.invoices.length > 0 && (
            <div className="bg-amber-50/80 border border-amber-200 rounded-lg p-3.5 flex flex-col md:flex-row md:items-center justify-between gap-3">
              <div className="flex items-start gap-2.5">
                <AlertCircle className="w-5 h-5 text-amber-600 shrink-0 mt-0.5" />
                <div>
                  <div className="text-xs font-bold text-amber-900">
                    {awaitingGrn.invoices.length} Dispatched Invoice{awaitingGrn.invoices.length !== 1 ? "s" : ""} ({inr(awaitingGrn.total_amount)}) Awaiting GRN
                  </div>
                  <div className="text-[11px] text-amber-800/80 mt-0.5">
                    As soon as you enter the GRN date from the client's confirmation email, their 45-day payment due date will automatically appear in the weekly schedule above.
                  </div>
                </div>
              </div>

              <div className="flex flex-wrap items-center gap-1.5">
                {awaitingGrn.invoices.slice(0, 3).map((inv, idx) => (
                  <button
                    key={idx}
                    onClick={() => onRecordGRN(inv)}
                    className="px-2.5 py-1 text-[11px] bg-white border border-amber-300 hover:bg-amber-100 text-amber-900 rounded font-mono flex items-center gap-1"
                  >
                    <ClipboardCheck className="w-3.5 h-3.5 text-amber-700" />
                    Record GRN: {inv.invoice_no}
                  </button>
                ))}
                {awaitingGrn.invoices.length > 3 && (
                  <span className="text-[11px] text-amber-700 font-semibold px-1">
                    +{awaitingGrn.invoices.length - 3} more
                  </span>
                )}
              </div>
            </div>
          )}
        </div>
      )}
    </Card>
  );
}

const INDIAN_STATES = [
  { code: "09", name: "Uttar Pradesh" },
  { code: "07", name: "Delhi" },
  { code: "27", name: "Maharashtra" },
  { code: "08", name: "Rajasthan" },
  { code: "06", name: "Haryana" },
  { code: "03", name: "Punjab" },
  { code: "23", name: "Madhya Pradesh" },
  { code: "10", name: "Bihar" },
  { code: "24", name: "Gujarat" },
  { code: "19", name: "West Bengal" },
  { code: "33", name: "Tamil Nadu" },
  { code: "29", name: "Karnataka" },
  { code: "36", name: "Telangana" },
  { code: "37", name: "Andhra Pradesh" },
  { code: "05", name: "Uttarakhand" },
  { code: "02", name: "Himachal Pradesh" },
  { code: "01", name: "Jammu and Kashmir" },
  { code: "21", name: "Odisha" },
  { code: "20", name: "Jharkhand" },
  { code: "22", name: "Chhattisgarh" },
  { code: "32", name: "Kerala" },
  { code: "18", name: "Assam" },
  { code: "30", name: "Goa" },
  { code: "04", name: "Chandigarh" },
  { code: "11", name: "Sikkim" },
  { code: "12", name: "Arunachal Pradesh" },
  { code: "13", name: "Nagaland" },
  { code: "14", name: "Manipur" },
  { code: "15", name: "Mizoram" },
  { code: "16", name: "Tripura" },
  { code: "17", name: "Meghalaya" },
  { code: "26", name: "Dadra and Nagar Haveli and Daman and Diu" },
  { code: "31", name: "Lakshadweep" },
  { code: "34", name: "Puducherry" },
  { code: "35", name: "Andaman and Nicobar Islands" },
  { code: "38", name: "Ladakh" },
];

function DirectInvoiceModal({ onClose, onCreated, editingInvoice = null }) {
  const isEdit = Boolean(editingInvoice?.id || editingInvoice?._id);
  const [clientType, setClientType] = useState(isEdit ? "existing" : "existing");
  const [savedClients, setSavedClients] = useState([]);
  const [selectedClientId, setSelectedClientId] = useState(editingInvoice?.client_id || "");
  const [sameAsBilling, setSameAsBilling] = useState(
    editingInvoice ? (!editingInvoice.shipping_address || editingInvoice.shipping_address === editingInvoice.billing_address) : true
  );

  // Supplier / Seller State (Fetched from company settings, default UP 09)
  const [supplierStateCode, setSupplierStateCode] = useState(editingInvoice?.supplier_state_code || "09");
  const [supplierStateName, setSupplierStateName] = useState("Uttar Pradesh");

  // Client Details
  const [clientName, setClientName] = useState(editingInvoice?.client_name || "");
  const [contactPerson, setContactPerson] = useState(editingInvoice?.contact_person || "");
  const [phone, setPhone] = useState(editingInvoice?.phone || "");
  const [email, setEmail] = useState(editingInvoice?.email || "");
  const [gstin, setGstin] = useState(editingInvoice?.client_gstin || "");
  const [pan, setPan] = useState("");
  const [billingAddress, setBillingAddress] = useState(editingInvoice?.billing_address || "");
  const [shippingAddress, setShippingAddress] = useState(editingInvoice?.shipping_address || "");
  const [stateCode, setStateCode] = useState(editingInvoice?.client_state_code || "09");
  const [placeOfSupply, setPlaceOfSupply] = useState(editingInvoice?.place_of_supply || "09-Uttar Pradesh");
  const [poNumber, setPoNumber] = useState(
    editingInvoice?.po_number && editingInvoice.po_number !== "DIRECT" ? editingInvoice.po_number : ""
  );
  const [paymentTermsDays, setPaymentTermsDays] = useState(editingInvoice?.payment_terms_days ?? 30);
  const [invoiceDate, setInvoiceDate] = useState(
    editingInvoice?.invoice_iso_date || new Date().toISOString().slice(0, 10)
  );
  const [saveClientToMaster, setSaveClientToMaster] = useState(!isEdit);

  // Tax Mode: 'auto' | 'intra' | 'inter'
  const initTotalGst = editingInvoice
    ? Number(editingInvoice.cgst_rate || 0) + Number(editingInvoice.sgst_rate || 0) + Number(editingInvoice.igst_rate || 0)
    : 5;
  const [taxMode, setTaxMode] = useState(editingInvoice?.tax_mode || "auto");
  const [gstPreset, setGstPreset] = useState(["0", "5", "12", "18"].includes(String(initTotalGst)) ? String(initTotalGst) : "custom");
  const [customGstRate, setCustomGstRate] = useState(initTotalGst);

  // Line items (blank by default — no hardcoded sample/default entries)
  const [items, setItems] = useState(
    Array.isArray(editingInvoice?.line_items_snapshot) && editingInvoice.line_items_snapshot.length > 0
      ? editingInvoice.line_items_snapshot.map((it) => ({
          style_code: it.style_code || "",
          color: it.color || "",
          size: it.size || "",
          hsn_code: it.hsn_code || "",
          qty: it.quantity ?? it.qty ?? "",
          unit_price: it.unit_price ?? it.rate ?? "",
        }))
      : [{ style_code: "", color: "", size: "", hsn_code: "", qty: "", unit_price: "" }]
  );

  // Logistics / Dispatch
  const [transportMode, setTransportMode] = useState(editingInvoice?.transport_mode || "");
  const [vehicleNo, setVehicleNo] = useState(editingInvoice?.vehicle_no || "");
  const [notes, setNotes] = useState(editingInvoice?.notes || "");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(null);

  // Load saved clients & company profile
  useEffect(() => {
    http.get("/settings/company")
      .then((res) => {
        const p = res.data || {};
        let sCode = p.state_code;
        if (!sCode && p.gstin && p.gstin.length >= 2 && /^\d{2}/.test(p.gstin)) {
          sCode = p.gstin.slice(0, 2);
        }
        if (sCode) {
          setSupplierStateCode(sCode);
          const st = INDIAN_STATES.find((s) => s.code === sCode);
          if (st) setSupplierStateName(st.name);
        }
      })
      .catch(() => {});

    http.get("/clients/master")
      .then((res) => {
        const list = Array.isArray(res.data) ? res.data : [];
        setSavedClients(list);
        if (list.length > 0) {
          setClientType("existing");
        } else {
          setClientType("new");
        }
      })
      .catch(() => setClientType("new"));
  }, []);

  // Handle client selection
  const handleSelectClient = (cid) => {
    setSelectedClientId(cid);
    if (!cid) return;
    const c = savedClients.find((cl) => (cl.id || cl._id) === cid);
    if (c) {
      setClientName(c.company_name || c.name || "");
      setContactPerson(c.contact_person || "");
      setPhone(c.phone || "");
      setEmail(c.email || "");
      setGstin(c.gstin || "");
      setPan(c.pan || "");
      setBillingAddress(c.billing_address || "");
      setShippingAddress(c.shipping_address || c.billing_address || "");
      setSameAsBilling(Boolean(!c.shipping_address || c.shipping_address === c.billing_address));

      let cCode = c.state_code;
      if (c.gstin && c.gstin.length >= 2 && /^\d{2}/.test(c.gstin)) {
        cCode = c.gstin.slice(0, 2);
      }
      if (cCode) {
        setStateCode(cCode);
        const st = INDIAN_STATES.find((s) => s.code === cCode);
        if (st) setPlaceOfSupply(`${st.code}-${st.name}`);
      } else if (c.state) {
        setPlaceOfSupply(c.state);
        const matched = INDIAN_STATES.find(
          (s) => c.state.toLowerCase().includes(s.name.toLowerCase()) || c.state.startsWith(s.code)
        );
        if (matched) setStateCode(matched.code);
      }
      if (c.payment_terms_days) {
        setPaymentTermsDays(Number(c.payment_terms_days));
      }
    }
  };

  // Auto-detect state code from GSTIN
  const handleGstinChange = (val) => {
    const clean = val.toUpperCase().trim();
    setGstin(clean);
    if (clean.length >= 2 && /^\d{2}/.test(clean)) {
      const code = clean.slice(0, 2);
      const matched = INDIAN_STATES.find((s) => s.code === code);
      if (matched) {
        setStateCode(matched.code);
        setPlaceOfSupply(`${matched.code}-${matched.name}`);
      }
    }
  };

  const handleStateChange = (code) => {
    setStateCode(code);
    const matched = INDIAN_STATES.find((s) => s.code === code);
    if (matched) setPlaceOfSupply(`${matched.code}-${matched.name}`);
  };

  // Dynamic GST Determination: Compare client state code with supplier state code unless forced
  const isIntraState =
    taxMode === "intra"
      ? true
      : taxMode === "inter"
      ? false
      : stateCode === supplierStateCode;

  const effectiveGstRate = gstPreset === "custom" ? Number(customGstRate) || 0 : Number(gstPreset);
  const cgstRate = isIntraState ? effectiveGstRate / 2 : 0;
  const sgstRate = isIntraState ? effectiveGstRate / 2 : 0;
  const igstRate = isIntraState ? 0 : effectiveGstRate;

  // Item modifications
  const handleItemChange = (idx, field, val) => {
    setItems((prev) => {
      const next = [...prev];
      next[idx] = { ...next[idx], [field]: val };
      return next;
    });
  };

  const addItem = () => {
    setItems((prev) => [
      ...prev,
      { style_code: "", color: "", size: "", hsn_code: "", qty: "", unit_price: "" },
    ]);
  };

  const removeItem = (idx) => {
    if (items.length <= 1) return;
    setItems((prev) => prev.filter((_, i) => i !== idx));
  };

  // Calculations
  const subtotal = items.reduce((sum, it) => sum + (Number(it.qty) || 0) * (Number(it.unit_price) || 0), 0);
  const totalPairs = items.reduce((sum, it) => sum + (Number(it.qty) || 0), 0);
  const cgstAmount = Number((subtotal * (cgstRate / 100)).toFixed(2));
  const sgstAmount = Number((subtotal * (sgstRate / 100)).toFixed(2));
  const igstAmount = Number((subtotal * (igstRate / 100)).toFixed(2));
  const grandTotal = Number((subtotal + cgstAmount + sgstAmount + igstAmount).toFixed(2));

  // Compute estimated due date
  const computeDueDate = () => {
    try {
      const d = new Date(invoiceDate);
      d.setDate(d.getDate() + Number(paymentTermsDays));
      return d.toLocaleDateString("en-IN", { day: "2-digit", month: "short", year: "numeric" });
    } catch {
      return "—";
    }
  };

  const handleSubmit = async (e) => {
    e.preventDefault();
    setError(null);

    if (!clientName.trim()) {
      setError("Please enter client / company name.");
      return;
    }

    if (items.some((it) => !it.style_code.trim() || Number(it.qty) <= 0 || Number(it.unit_price) < 0)) {
      setError("Please enter a valid style code, positive quantity, and rate for all line items.");
      return;
    }

    setSaving(true);
    try {
      const payload = {
        client_id: clientType === "existing" ? selectedClientId : undefined,
        client_name: clientName.trim(),
        contact_person: contactPerson.trim(),
        phone: phone.trim(),
        email: email.trim(),
        client_gstin: gstin.trim(),
        pan: pan.trim(),
        billing_address: billingAddress.trim(),
        shipping_address: sameAsBilling ? billingAddress.trim() : shippingAddress.trim(),
        place_of_supply: placeOfSupply,
        client_state_code: stateCode,
        supplier_state_code: supplierStateCode,
        tax_mode: taxMode,
        po_number: poNumber.trim(),
        payment_terms_days: Number(paymentTermsDays),
        invoice_date: invoiceDate,
        gst_rate: effectiveGstRate,
        cgst_rate: cgstRate,
        sgst_rate: sgstRate,
        igst_rate: igstRate,
        transport_mode: transportMode,
        vehicle_no: vehicleNo,
        notes: notes,
        save_client_to_master: saveClientToMaster,
        line_items: items.map((it) => ({
          style_code: it.style_code.trim(),
          color: it.color ? it.color.trim() : "",
          size: it.size ? it.size.trim() : "",
          hsn_code: it.hsn_code || "6403",
          qty: Number(it.qty),
          quantity: Number(it.qty),
          unit_price: Number(it.unit_price),
        })),
      };

      const res = isEdit
        ? await http.put(`/invoices/${editingInvoice.id || editingInvoice._id}/direct`, payload)
        : await http.post("/invoices/direct", payload);
      onCreated(res.data);
    } catch (err) {
      setError(err.response?.data?.detail || err.message || "Failed to generate direct invoice.");
      setSaving(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 bg-black/60 backdrop-blur-sm flex items-center justify-center p-2 sm:p-4 overflow-y-auto">
      <div className="bg-white w-full max-w-4xl max-h-[92vh] flex flex-col rounded-xl shadow-2xl border border-slate-200 overflow-hidden my-auto">
        {/* Modal Header */}
        <div className="bg-gradient-to-r from-slate-900 via-slate-800 to-slate-900 text-white px-6 py-4 flex items-center justify-between shrink-0">
          <div>
            <div className="flex items-center gap-2">
              <Building2 className="w-5 h-5 text-[#16A34A]" />
              <h2 className="text-lg font-bold">
                {isEdit ? `Edit Direct Tax Invoice (${editingInvoice?.invoice_no || ""})` : "Create Direct Tax Invoice"}
              </h2>
              <Badge color="green" className="ml-2 font-mono text-[10px]">
                {isEdit ? "72H EDIT WINDOW" : "OPTIONAL PO / ORDER NO."}
              </Badge>
            </div>
            <p className="text-xs text-slate-300 mt-0.5">
              Issue direct invoices to clients with automatic footwear GST rates & custom payment terms.
            </p>
          </div>
          <button onClick={onClose} className="p-1.5 hover:bg-white/10 rounded-lg transition-colors">
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* Modal Body */}
        <form onSubmit={handleSubmit} className="flex-1 overflow-y-auto p-6 space-y-6">
          {error && (
            <div className="bg-red-50 border border-red-200 p-3 rounded-lg flex items-center gap-3 text-red-700 text-xs">
              <AlertCircle className="w-4 h-4 shrink-0 text-red-500" />
              <span>{error}</span>
            </div>
          )}

          {/* Section 1: Client Selection & Mode */}
          <div className="space-y-3">
            <div className="flex items-center justify-between border-b border-slate-200 pb-2">
              <div className="text-xs uppercase tracking-wider font-bold text-slate-700 flex items-center gap-2">
                <Users className="w-4 h-4 text-purple-600" /> 1. Client Details
              </div>
              <div className="flex gap-2">
                <button
                  type="button"
                  onClick={() => setClientType("existing")}
                  className={`px-3 py-1 rounded text-xs font-semibold transition-colors ${
                    clientType === "existing"
                      ? "bg-purple-600 text-white"
                      : "bg-slate-100 text-slate-600 hover:bg-slate-200"
                  }`}
                >
                  Saved Clients ({savedClients.length})
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setClientType("new");
                    setSelectedClientId("");
                  }}
                  className={`px-3 py-1 rounded text-xs font-semibold transition-colors ${
                    clientType === "new"
                      ? "bg-purple-600 text-white"
                      : "bg-slate-100 text-slate-600 hover:bg-slate-200"
                  }`}
                >
                  + New Client
                </button>
              </div>
            </div>

            {clientType === "existing" && savedClients.length > 0 && (
              <Field label="Choose from Master Directory">
                <select
                  value={selectedClientId}
                  onChange={(e) => handleSelectClient(e.target.value)}
                  className="w-full border border-slate-300 rounded-lg px-3 py-2 text-sm bg-slate-50 focus:bg-white focus:border-purple-600 outline-none"
                >
                  <option value="">-- Select Client --</option>
                  {savedClients.map((cl) => {
                    const id = cl.id || cl._id;
                    return (
                      <option key={id} value={id}>
                        {cl.company_name || cl.name} {cl.gstin ? `(${cl.gstin})` : ""}
                      </option>
                    );
                  })}
                </select>
              </Field>
            )}

            <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
              <Field label="Company / Business Name *">
                <input
                  type="text"
                  required
                  placeholder="e.g. Apex Footwear Stores"
                  value={clientName}
                  onChange={(e) => setClientName(e.target.value)}
                  className="w-full border border-slate-300 rounded-lg px-3 py-2 text-sm focus:border-purple-600 outline-none"
                />
              </Field>
              <Field label="Contact Person">
                <input
                  type="text"
                  placeholder="e.g. Rajesh Kumar"
                  value={contactPerson}
                  onChange={(e) => setContactPerson(e.target.value)}
                  className="w-full border border-slate-300 rounded-lg px-3 py-2 text-sm focus:border-purple-600 outline-none"
                />
              </Field>
              <Field label="Phone / Mobile">
                <input
                  type="text"
                  placeholder="e.g. 9876543210"
                  value={phone}
                  onChange={(e) => setPhone(e.target.value)}
                  className="w-full border border-slate-300 rounded-lg px-3 py-2 text-sm focus:border-purple-600 outline-none"
                />
              </Field>
              <Field label="GSTIN (15 Digits)">
                <input
                  type="text"
                  placeholder="e.g. 09ABCDE1234F1Z5"
                  maxLength={15}
                  value={gstin}
                  onChange={(e) => handleGstinChange(e.target.value)}
                  className="w-full border border-slate-300 rounded-lg px-3 py-2 text-sm font-mono uppercase focus:border-purple-600 outline-none"
                />
              </Field>
              <Field label="Place of Supply (State)">
                <select
                  value={stateCode}
                  onChange={(e) => handleStateChange(e.target.value)}
                  className="w-full border border-slate-300 rounded-lg px-3 py-2 text-sm focus:border-purple-600 outline-none"
                >
                  {INDIAN_STATES.map((s) => (
                    <option key={s.code} value={s.code}>
                      {`${s.code}-${s.name}${s.code === supplierStateCode ? " (Factory Home State)" : ""}`}
                    </option>
                  ))}
                </select>
              </Field>
              <Field label="Email Address">
                <input
                  type="email"
                  placeholder="billing@client.com"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  className="w-full border border-slate-300 rounded-lg px-3 py-2 text-sm focus:border-purple-600 outline-none"
                />
              </Field>
            </div>

            <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
              <Field label="Billing Address">
                <textarea
                  rows={2}
                  placeholder="Complete billing address..."
                  value={billingAddress}
                  onChange={(e) => {
                    setBillingAddress(e.target.value);
                    if (sameAsBilling) setShippingAddress(e.target.value);
                  }}
                  className="w-full border border-slate-300 rounded-lg px-3 py-2 text-sm focus:border-purple-600 outline-none resize-none"
                />
              </Field>
              <div>
                <div className="flex items-center justify-between mb-1">
                  <label className="text-[10px] uppercase tracking-wider font-bold text-slate-500 block">
                    Shipping Address
                  </label>
                  <label className="text-[11px] text-slate-600 flex items-center gap-1 cursor-pointer font-medium">
                    <input
                      type="checkbox"
                      checked={sameAsBilling}
                      onChange={(e) => {
                        setSameAsBilling(e.target.checked);
                        if (e.target.checked) setShippingAddress(billingAddress);
                      }}
                      className="rounded text-purple-600"
                    />
                    Same as Billing
                  </label>
                </div>
                <textarea
                  rows={2}
                  disabled={sameAsBilling}
                  placeholder="Shipping address if different..."
                  value={sameAsBilling ? billingAddress : shippingAddress}
                  onChange={(e) => setShippingAddress(e.target.value)}
                  className={`w-full border border-slate-300 rounded-lg px-3 py-2 text-sm outline-none resize-none ${
                    sameAsBilling ? "bg-slate-100 text-slate-500" : "focus:border-purple-600"
                  }`}
                />
              </div>
            </div>

            <div className="flex items-center gap-2 pt-1">
              <input
                type="checkbox"
                id="saveClient"
                checked={saveClientToMaster}
                onChange={(e) => setSaveClientToMaster(e.target.checked)}
                className="rounded text-purple-600 w-4 h-4"
              />
              <label htmlFor="saveClient" className="text-xs text-slate-700 cursor-pointer font-medium">
                Save / update client data in master directory for future invoices
              </label>
            </div>
          </div>

          {/* Section 2: Invoice Dates, Payment Terms & GST Norms */}
          <div className="space-y-3 bg-slate-50 p-4 rounded-xl border border-slate-200">
            <div className="text-xs uppercase tracking-wider font-bold text-slate-700 flex items-center gap-2 border-b border-slate-200 pb-2">
              <Percent className="w-4 h-4 text-[#16A34A]" /> 2. Invoice Terms & Footwear GST Rates
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-4 gap-3">
              <Field label="PO / Order No.">
                <input
                  type="text"
                  placeholder="e.g. PO-2026-045"
                  value={poNumber}
                  onChange={(e) => setPoNumber(e.target.value)}
                  className="w-full border border-slate-300 rounded-lg px-3 py-2 text-sm bg-white font-mono focus:border-[#16A34A] outline-none"
                />
              </Field>
              <Field label="Invoice Date">
                <input
                  type="date"
                  value={invoiceDate}
                  onChange={(e) => setInvoiceDate(e.target.value)}
                  className="w-full border border-slate-300 rounded-lg px-3 py-2 text-sm bg-white font-mono focus:border-[#16A34A] outline-none"
                />
              </Field>

              <Field label="Payment Terms (Credit Days)">
                <div className="flex gap-1">
                  {[0, 15, 30, 45, 60].map((days) => (
                    <button
                      key={days}
                      type="button"
                      onClick={() => setPaymentTermsDays(days)}
                      className={`px-2 py-1.5 rounded text-xs font-semibold flex-1 transition-colors ${
                        paymentTermsDays === days
                          ? "bg-slate-900 text-white"
                          : "bg-white border border-slate-300 text-slate-700 hover:bg-slate-100"
                      }`}
                    >
                      {days === 0 ? "Immediate" : `${days}d`}
                    </button>
                  ))}
                </div>
              </Field>

              <Field label="Computed Due Date">
                <div className="bg-white border border-slate-300 rounded-lg px-3 py-2 text-sm font-semibold text-slate-800 flex items-center gap-2">
                  <Calendar className="w-4 h-4 text-blue-600" />
                  <span>{computeDueDate()}</span>
                  <span className="text-[11px] text-slate-500 font-normal">({paymentTermsDays} days)</span>
                </div>
              </Field>
            </div>

            {/* GST & Tax Mode Selector */}
            <div className="pt-2 space-y-3">
              <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
                <div>
                  <label className="text-[10px] uppercase tracking-wider font-bold text-slate-500 block">
                    Tax Billing Mode
                  </label>
                  <div className="flex items-center gap-1 bg-slate-200/80 p-0.5 rounded-lg text-xs mt-1">
                    <button
                      type="button"
                      onClick={() => setTaxMode("auto")}
                      className={`px-2.5 py-1 rounded-md font-medium transition-all ${
                        taxMode === "auto"
                          ? "bg-white text-slate-900 shadow-xs font-semibold"
                          : "text-slate-600 hover:text-slate-900"
                      }`}
                    >
                      Auto Match
                    </button>
                    <button
                      type="button"
                      onClick={() => setTaxMode("intra")}
                      className={`px-2.5 py-1 rounded-md font-medium transition-all ${
                        taxMode === "intra"
                          ? "bg-white text-emerald-700 shadow-xs font-semibold"
                          : "text-slate-600 hover:text-slate-900"
                      }`}
                    >
                      Intra-State (CGST+SGST)
                    </button>
                    <button
                      type="button"
                      onClick={() => setTaxMode("inter")}
                      className={`px-2.5 py-1 rounded-md font-medium transition-all ${
                        taxMode === "inter"
                          ? "bg-white text-blue-700 shadow-xs font-semibold"
                          : "text-slate-600 hover:text-slate-900"
                      }`}
                    >
                      Inter-State (IGST)
                    </button>
                  </div>
                </div>

                <div className="text-right">
                  <span className="text-[10px] uppercase tracking-wider font-bold text-slate-400 block">
                    Seller: {supplierStateCode}-{supplierStateName}
                  </span>
                  <div className="text-xs font-semibold inline-flex items-center gap-1.5 mt-1">
                    {isIntraState ? (
                      <span className="text-emerald-700 bg-emerald-50 px-2 py-0.5 rounded border border-emerald-200">
                        {`🟢 Intra-State (Within ${supplierStateCode === "09" ? "UP" : supplierStateName}): ${cgstRate}% CGST + ${sgstRate}% SGST`}
                      </span>
                    ) : (
                      <span className="text-blue-700 bg-blue-50 px-2 py-0.5 rounded border border-blue-200">
                        {`🔵 Inter-State: ${igstRate}% IGST`}
                      </span>
                    )}
                  </div>
                </div>
              </div>

              <div>
                <label className="text-[10px] uppercase tracking-wider font-bold text-slate-500 block mb-1.5">
                  GST Rate Selection (Default: Footwear Norm 5%)
                </label>
                <div className="flex flex-wrap items-center gap-2">
                  {[
                    { label: "5% (Default Footwear: 2.5% + 2.5%)", val: "5" },
                    { label: "12% (Higher Value / 6% + 6%)", val: "12" },
                    { label: "18% (Accessories / 9% + 9%)", val: "18" },
                    { label: "0% (Exempt)", val: "0" },
                    { label: "Custom %", val: "custom" },
                  ].map((preset) => (
                    <button
                      key={preset.val}
                      type="button"
                      onClick={() => setGstPreset(preset.val)}
                      className={`px-3 py-1.5 rounded-lg text-xs font-semibold border transition-all ${
                        gstPreset === preset.val
                          ? "bg-[#16A34A] border-[#16A34A] text-white shadow-sm"
                          : "bg-white border-slate-300 text-slate-700 hover:border-slate-400"
                      }`}
                    >
                      {preset.label}
                    </button>
                  ))}

                  {gstPreset === "custom" && (
                    <div className="flex items-center gap-1 bg-white border border-slate-300 rounded-lg px-2 py-1">
                      <input
                        type="number"
                        step="0.5"
                        min="0"
                        max="100"
                        value={customGstRate}
                        onChange={(e) => setCustomGstRate(e.target.value)}
                        className="w-16 text-sm font-mono outline-none text-right"
                      />
                      <span className="text-xs text-slate-500 font-bold">%</span>
                    </div>
                  )}
                </div>
              </div>
            </div>
          </div>

          {/* Section 3: Line Items Table */}
          <div className="space-y-3">
            <div className="flex items-center justify-between border-b border-slate-200 pb-2">
              <div className="text-xs uppercase tracking-wider font-bold text-slate-700 flex items-center gap-2">
                <ReceiptIndianRupee className="w-4 h-4 text-blue-600" /> 3. Line Items & Products
              </div>
              <button
                type="button"
                onClick={addItem}
                className="px-3 py-1 bg-slate-900 hover:bg-slate-800 text-white rounded text-xs font-semibold flex items-center gap-1 transition-colors"
              >
                <Plus className="w-3.5 h-3.5" /> Add Row
              </button>
            </div>

            <div className="overflow-x-auto border border-slate-200 rounded-xl">
              <table className="w-full text-xs text-left">
                <thead className="bg-slate-100 text-slate-600 uppercase font-bold text-[10px] tracking-wider border-b border-slate-200">
                  <tr>
                    <th className="px-3 py-2.5">Style / Article *</th>
                    <th className="px-3 py-2.5">Color</th>
                    <th className="px-3 py-2.5">Size</th>
                    <th className="px-3 py-2.5">HSN</th>
                    <th className="px-3 py-2.5 text-right">Pairs (Qty) *</th>
                    <th className="px-3 py-2.5 text-right">Rate (₹) *</th>
                    <th className="px-3 py-2.5 text-right">Total (₹)</th>
                    <th className="px-2 py-2.5 text-center">Action</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {items.map((it, idx) => {
                    const rowTotal = (Number(it.qty) || 0) * (Number(it.unit_price) || 0);
                    return (
                      <tr key={idx} className="hover:bg-slate-50/50">
                        <td className="p-2">
                          <input
                            type="text"
                            required
                            placeholder="e.g. DERBY-501"
                            value={it.style_code}
                            onChange={(e) => handleItemChange(idx, "style_code", e.target.value)}
                            className="w-full border border-slate-300 rounded px-2 py-1 font-semibold focus:border-purple-600 outline-none"
                          />
                        </td>
                        <td className="p-2">
                          <input
                            type="text"
                            placeholder="Black"
                            value={it.color}
                            onChange={(e) => handleItemChange(idx, "color", e.target.value)}
                            className="w-20 border border-slate-300 rounded px-2 py-1 focus:border-purple-600 outline-none"
                          />
                        </td>
                        <td className="p-2">
                          <input
                            type="text"
                            placeholder="8"
                            value={it.size}
                            onChange={(e) => handleItemChange(idx, "size", e.target.value)}
                            className="w-16 border border-slate-300 rounded px-2 py-1 focus:border-purple-600 outline-none"
                          />
                        </td>
                        <td className="p-2">
                          <input
                            type="text"
                            placeholder="6403"
                            value={it.hsn_code}
                            onChange={(e) => handleItemChange(idx, "hsn_code", e.target.value)}
                            className="w-16 border border-slate-300 rounded px-2 py-1 font-mono text-center focus:border-purple-600 outline-none"
                          />
                        </td>
                        <td className="p-2">
                          <input
                            type="number"
                            min="1"
                            required
                            placeholder="0"
                            value={it.qty}
                            onChange={(e) => handleItemChange(idx, "qty", e.target.value)}
                            className="w-20 border border-slate-300 rounded px-2 py-1 font-mono text-right font-bold focus:border-purple-600 outline-none"
                          />
                        </td>
                        <td className="p-2">
                          <input
                            type="number"
                            step="0.01"
                            min="0"
                            required
                            placeholder="0.00"
                            value={it.unit_price}
                            onChange={(e) => handleItemChange(idx, "unit_price", e.target.value)}
                            className="w-24 border border-slate-300 rounded px-2 py-1 font-mono text-right font-bold focus:border-purple-600 outline-none"
                          />
                        </td>
                        <td className="p-2 text-right font-mono font-bold text-slate-800">
                          {inr(rowTotal)}
                        </td>
                        <td className="p-2 text-center">
                          <button
                            type="button"
                            disabled={items.length <= 1}
                            onClick={() => removeItem(idx)}
                            className="text-slate-400 hover:text-red-600 disabled:opacity-30 transition-colors p-1"
                          >
                            <Trash2 className="w-4 h-4" />
                          </button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </div>

          {/* Section 4: Optional Transport & Dispatch Details */}
          <details className="text-xs bg-slate-50 border border-slate-200 rounded-xl p-3">
            <summary className="font-bold text-slate-700 cursor-pointer uppercase tracking-wider text-[11px] select-none">
              + Optional Dispatch & Vehicle Information
            </summary>
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 pt-3">
              <Field label="Transport Mode">
                <input
                  type="text"
                  placeholder="e.g. Road / By Hand"
                  value={transportMode}
                  onChange={(e) => setTransportMode(e.target.value)}
                  className="w-full border border-slate-300 rounded px-2 py-1.5 text-xs bg-white outline-none"
                />
              </Field>
              <Field label="Vehicle No">
                <input
                  type="text"
                  placeholder="UP-78-AB-1234"
                  value={vehicleNo}
                  onChange={(e) => setVehicleNo(e.target.value)}
                  className="w-full border border-slate-300 rounded px-2 py-1.5 text-xs bg-white uppercase outline-none"
                />
              </Field>
              <Field label="Remarks / Notes">
                <input
                  type="text"
                  placeholder="Notes on invoice"
                  value={notes}
                  onChange={(e) => setNotes(e.target.value)}
                  className="w-full border border-slate-300 rounded px-2 py-1.5 text-xs bg-white outline-none"
                />
              </Field>
            </div>
          </details>

          {/* Section 5: Calculation Summary */}
          <div className="bg-slate-900 text-white p-4 rounded-xl flex flex-col md:flex-row md:items-center justify-between gap-4">
            <div>
              <div className="text-xs text-slate-400 uppercase tracking-wider font-semibold">Total Pairs</div>
              <div className="text-2xl font-bold font-mono text-emerald-400">{totalPairs} Pairs</div>
              <div className="text-xs text-slate-400 mt-1">
                Taxable: <span className="font-mono text-slate-200">{inr(subtotal)}</span>
              </div>
            </div>

            <div className="space-y-1 text-right text-xs">
              {isIntraState ? (
                <>
                  <div className="text-slate-300">
                    CGST ({cgstRate}%): <span className="font-mono text-white">{inr(cgstAmount)}</span>
                  </div>
                  <div className="text-slate-300">
                    SGST ({sgstRate}%): <span className="font-mono text-white">{inr(sgstAmount)}</span>
                  </div>
                </>
              ) : (
                <div className="text-slate-300">
                  IGST ({igstRate}%): <span className="font-mono text-white">{inr(igstAmount)}</span>
                </div>
              )}
              <div className="text-base font-bold text-white pt-1 border-t border-slate-700">
                Grand Total: <span className="font-mono text-xl text-emerald-400">{inr(grandTotal)}</span>
              </div>
            </div>
          </div>

          {/* Modal Footer Actions */}
          <div className="flex items-center justify-end gap-3 pt-3 border-t border-slate-200">
            <BtnSecondary type="button" onClick={onClose} disabled={saving}>
              Cancel
            </BtnSecondary>
            <BtnPrimary
              type="submit"
              disabled={saving}
              className="bg-[#16A34A] border-[#16A34A] hover:bg-[#0F7A36] px-6 py-2.5 flex items-center gap-2 font-bold shadow-md"
            >
              {saving ? "Generating Direct Invoice…" : "Generate & Issue Direct Invoice"}
            </BtnPrimary>
          </div>
        </form>
      </div>
    </div>
  );
}

