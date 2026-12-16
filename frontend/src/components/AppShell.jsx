import { useState, useEffect, useRef, useCallback } from "react";
import { NavLink, Outlet, useNavigate, useLocation } from "react-router-dom";
import { useAuth } from "@/lib/auth";
import { http } from "@/lib/api";
import {
  LayoutDashboard, Boxes, Layers, Calculator, FileText, Hammer,
  Users, LogOut, Factory, AlertOctagon, BarChart3, HardHat,
  Warehouse, IndianRupee, Settings as SettingsIcon, ReceiptIndianRupee,
  BookOpen, Truck, ArrowLeftRight, ShoppingBag, Package,
  ClipboardList, PackageOpen, ChevronLeft, MoreHorizontal, X,
  Check, Bell, TrendingUp, Landmark, MailCheck, Sparkles, FileSpreadsheet,
} from "lucide-react";
import AlertBanner from "@/components/AlertBanner";


/* ─────────────────────────────────────────────────────────────────────────────
   NAV GROUPS — single source of truth
   ───────────────────────────────────────────────────────────────────────────── */
const NAV_GROUPS = [
  {
    key: "core",
    title: "Core Operations",
    workspaces: ["b2b", "online", "management"],
    items: [
      { to: "/",                    label: "Dashboard",            icon: LayoutDashboard, end: true },
      { to: "/daily-tasks",         label: "Daily Tasks & Lists",  icon: ClipboardList,   modules: ["daily_tasks"] },
      { to: "/samples",             label: "Sample Development",   icon: Sparkles,        modules: ["production", "orders_sales"] },
      { to: "/styles",              label: "Styles Master",        icon: Layers,          modules: ["production", "orders_sales"] },
      { to: "/plm",                 label: "Digital Style Folder", icon: BookOpen,        modules: ["production"] },
      { to: "/patterns",            label: "Pattern Manager",      icon: Layers,          modules: ["production"] },
      { to: "/tooling",             label: "Tooling & Sole Moulds",icon: Hammer,          modules: ["production"] },
      { to: "/materials",           label: "Materials",            icon: Boxes,           modules: ["inventory", "procurement"] },
      { to: "/inventory",           label: "Raw Material Inventory",icon: Warehouse,       modules: ["inventory"] },
      { to: "/components",          label: "Component Inventory",  icon: Package,         modules: ["inventory", "production"] },
      { to: "/workers",             label: "Workers",              icon: HardHat,         modules: ["workers"] },
      { to: "/payroll",             label: "Payroll",              icon: IndianRupee,     modules: ["workers", "settings_admin"] },
      { to: "/expenses",            label: "Expenses & P&L",       icon: IndianRupee,     modules: ["reports", "settings_admin"] },
      { to: "/bank-reconciliation", label: "Bank Reconciliation",  icon: Landmark,        modules: ["reports", "settings_admin"] },
      { to: "/listing-formats",     label: "Listing Formats",      icon: FileText,        modules: ["settings_admin"], roles: ["admin"] },
      { to: "/order-import-formats",label: "Order Import Formats", icon: FileText,        modules: ["settings_admin"], roles: ["admin"] },
      { to: "/settings",            label: "Settings",             icon: SettingsIcon,    modules: ["settings_admin"] },
      { to: "/users",               label: "Users",                icon: Users,           modules: ["settings_admin"], roles: ["admin"] },
    ],
  },
  {
    key: "b2b",
    title: "B2B Manufacturing",
    workspaces: ["b2b", "management"],
    items: [
      { to: "/pos",        label: "POs",          icon: FileText,    modules: ["orders_sales"] },
      { to: "/production", label: "Production",   icon: Hammer,      modules: ["production"] },
      { to: "/vendors",    label: "Vendors",      icon: Truck,       modules: ["procurement"] },
      { to: "/vendor-pos", label: "Vendor POs",   icon: FileText,    modules: ["procurement"] },
      { to: "/invoices",   label: "Invoices",     icon: ReceiptIndianRupee, modules: ["orders_sales"] },
      { to: "/gmail-inbox", label: "Gmail Automation", icon: MailCheck, modules: ["orders_sales", "reports", "settings_admin"] },
      { to: "/investors",  label: "Investors & Funding", icon: Landmark, modules: ["reports", "settings_admin"] },
      { to: "/clients",    label: "Clients",      icon: BookOpen,    modules: ["orders_sales"] },
      { to: "/costing",           label: "Costing",           icon: Calculator,  modules: ["orders_sales", "production"] },
      { to: "/b2b-profitability", label: "B2B Profitability", icon: TrendingUp,  modules: ["reports"] },
      { to: "/defects",           label: "Defects",           icon: AlertOctagon,modules: ["production"] },
      { to: "/reports",    label: "Reports",      icon: BarChart3,   modules: ["reports"] },
      { to: "/analytics",  label: "Analytics & Intelligence", icon: TrendingUp, modules: ["reports"] },
    ],
  },
  {
    key: "online",
    title: "Online Commerce",
    workspaces: ["online", "management"],
    items: [
      { to: "/online-pipeline",      label: "Online Style Pipeline", icon: Layers,       modules: ["online", "production"] },
      { to: "/catalogue-generator",  label: "Catalogue Auto-Filler", icon: FileSpreadsheet, modules: ["online", "production", "orders_sales"] },
      { to: "/sku-map",              label: "SKU Mapping",           icon: ArrowLeftRight,modules: ["online"] },
      { to: "/ready-stock",          label: "Ready Stock",           icon: Boxes,         modules: ["online", "inventory"] },
      { to: "/online-orders",        label: "Online Orders",         icon: ShoppingBag,   modules: ["online"] },
      { to: "/online-profitability", label: "Profitability",         icon: BarChart3,     modules: ["reports"] },
      { to: "/warehouse",            label: "Warehouse",             icon: Warehouse,     modules: ["online", "inventory"] },
      { to: "/picklists",            label: "Picklists",             icon: ClipboardList, modules: ["online", "inventory"] },
      { to: "/mobile/picklist",      label: "Mobile Picker Flow",    icon: ClipboardList, modules: ["online", "inventory"] },
      { to: "/warehouse/reports",    label: "Warehouse Reports",     icon: BarChart3,     modules: ["online", "reports"] },
      { to: "/pending-list",         label: "Pending Product List",  icon: PackageOpen,   modules: ["online", "inventory"] },
    ],
  },
];

/* Route → page title map for mobile top bar */
const PAGE_TITLES = {
  "/":                     "Dashboard",
  "/daily-tasks":          "Daily Tasks & Shopping Lists",
  "/samples":              "Sample Development & Tracking",
  "/styles":               "Styles",
  "/materials":            "Materials",
  "/inventory":            "Raw Material Inventory",
  "/components":           "Component Inventory",
  "/workers":              "Workers",
  "/payroll":              "Payroll",
  "/listing-formats":      "Listing Formats",
  "/order-import-formats": "Order Import Formats",
  "/settings":             "Settings",
  "/users":                "Users",
  "/pos":                  "Purchase Orders",
  "/production":           "Production",
  "/vendors":              "Vendors",
  "/vendor-pos":           "Vendor POs",
  "/invoices":             "Invoices",
  "/gmail-inbox":          "Gmail Automation (GRN & Payments)",
  "/investors":            "Investors & PO Funding",
  "/expenses":             "Expenses & P&L",
  "/bank-reconciliation":  "Bank Reconciliation",
  "/clients":              "Clients",
  "/costing":              "Costing",
  "/b2b-profitability":    "B2B Profitability",
  "/defects":              "Defects",
  "/reports":              "Reports",
  "/online-pipeline":      "Online Style Pipeline",
  "/catalogue-generator":  "Portal Catalogue Auto-Filler",
  "/sku-map":              "SKU Mapping",
  "/ready-stock":          "Ready Stock",
  "/online-orders":        "Online Orders",
  "/online-profitability": "Profitability",
  "/warehouse":            "Warehouse",
  "/picklists":            "Picklists",
  "/warehouse/reports":    "Warehouse Reports",
  "/pending-list":         "Pending Product List",
};

/* Bottom tabs per workspace — first 4 items; 5th is always "More" */
const WORKSPACE_TABS = {
  b2b: [
    { to: "/",           label: "Dashboard",  icon: LayoutDashboard, end: true },
    { to: "/production", label: "Production", icon: Hammer },
    { to: "/pos",        label: "POs",        icon: FileText },
    { to: "/invoices",   label: "Invoices",   icon: ReceiptIndianRupee },
  ],
  online: [
    { to: "/",              label: "Dashboard",     icon: LayoutDashboard, end: true },
    { to: "/online-orders", label: "Orders",        icon: ShoppingBag },
    { to: "/warehouse",     label: "Warehouse",     icon: Warehouse },
    { to: "/picklists",     label: "Picklists",     icon: ClipboardList },
  ],
  management: [
    { to: "/",        label: "Dashboard", icon: LayoutDashboard, end: true },
    { to: "/reports", label: "Reports",   icon: BarChart3 },
    { to: "/invoices",label: "Invoices",  icon: ReceiptIndianRupee },
    { to: "/styles",  label: "Styles",    icon: Layers },
  ],
};

const WORKSPACE_LABELS = {
  b2b:        "B2B Manufacturing",
  online:     "Online Commerce",
  management: "Management Dashboard",
};

/* ─────────────────────────────────────────────────────────────────────────────
   HELPERS
/* ─────────────────────────────────────────────────────────────────────────────
   WORKSPACE STATE HOOK
   ───────────────────────────────────────────────────────────────────────────── */
const VALID_WORKSPACES = ["b2b", "online", "management"];
const DEFAULT_WORKSPACE = "management";

function sanitizeWorkspace(val) {
  return VALID_WORKSPACES.includes(val) ? val : DEFAULT_WORKSPACE;
}

export function useWorkspace() {
  const [workspace, setWorkspace] = useState(() => {
    const raw = localStorage.getItem("workspace");
    const sanitized = sanitizeWorkspace(raw);
    if (raw && raw !== sanitized) {
      localStorage.setItem("workspace", sanitized);
    }
    return sanitized;
  });

  useEffect(() => {
    const handler = () => {
      const raw = localStorage.getItem("workspace");
      const sanitized = sanitizeWorkspace(raw);
      if (raw && raw !== sanitized) {
        localStorage.setItem("workspace", sanitized);
      }
      setWorkspace(sanitized);
    };
    window.addEventListener("workspaceChanged", handler);
    return () => window.removeEventListener("workspaceChanged", handler);
  }, []);

  return [workspace, setWorkspace];
}



function isNavItemVisible(n, user) {
  const userRole = typeof user === "object" ? user?.role : user;
  if (!userRole || userRole === "admin") return true;
  if (n.roles && n.roles.includes("admin") && n.roles.length === 1) return false;
  const userModules = typeof user === "object" && Array.isArray(user?.modules) ? user.modules : null;
  const reqModules = n.modules || (n.module ? [n.module] : null);
  if (reqModules && userModules) {
    return reqModules.some((m) => userModules.includes(m));
  }
  return !n.roles || n.roles.includes(userRole);
}

function visibleGroups(workspace, user) {
  const userRole = typeof user === "object" ? user?.role : user;
  const userModules = typeof user === "object" && Array.isArray(user?.modules) ? user.modules : null;

  return NAV_GROUPS.map((g) => {
    if (!g.workspaces.includes(workspace)) return null;
    if (g.module && userRole !== "admin" && userModules) {
      if (!userModules.includes(g.module)) return null;
    }

    const items = g.items.filter((n) => isNavItemVisible(n, user));
    return items.length ? { ...g, items } : null;
  }).filter(Boolean);
}

/* ─────────────────────────────────────────────────────────────────────────────
   SIDEBAR CONTENT (shared between mobile drawer + desktop sidebar)
   ───────────────────────────────────────────────────────────────────────────── */
function SidebarContent({ workspace, onSwitch, onClose, user, onLogout }) {
  const groups = visibleGroups(workspace, user);

  return (
    <>
      {/* Logo + close (mobile only) */}
      <div className="px-5 py-5 border-b border-slate-800 flex items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          <div className="w-10 h-10 bg-[#C27842] text-white grid place-items-center font-black">
            <Factory className="w-5 h-5" />
          </div>
          <div>
            <div className="font-black text-white tracking-tight">SSK FOOTCARE</div>
            <div className="text-[10px] uppercase tracking-[0.2em] text-slate-500">ERP v1.0</div>
          </div>
        </div>
        {onClose && (
          <button
            className="lg:hidden text-slate-400 hover:text-white p-1 -mr-1"
            onClick={onClose}
            aria-label="Close sidebar"
          >
            <X className="w-5 h-5" />
          </button>
        )}
      </div>

      {/* Workspace Switcher */}
      <div
        className="px-5 py-3 bg-slate-950/65 border-b border-slate-800 flex flex-col gap-1.5"
        data-testid="workspace-switcher-panel"
      >
        <span className="text-[9px] uppercase font-bold text-slate-500 tracking-wider">
          Active Workspace
        </span>
        <select
          value={workspace}
          onChange={(e) => onSwitch(e.target.value)}
          className="bg-slate-800 text-white text-xs font-semibold px-2 py-1.5 border border-slate-700 focus:outline-none w-full cursor-pointer hover:border-slate-500 transition-colors"
          data-testid="workspace-select-dropdown"
        >
          <option value="b2b">B2B Manufacturing</option>
          <option value="online">Online Commerce</option>
          <option value="management">Management Dashboard</option>
        </select>
      </div>

      {/* Nav links */}
      <nav className="flex-1 py-3 overflow-y-auto space-y-4">
        {groups.map((group) => (
          <div key={group.key} className="space-y-1">
            <div className="px-5 py-1 text-[9px] uppercase tracking-wider font-black text-slate-500">
              {group.title}
            </div>
            {group.items.map((n) => (
              <NavLink
                key={n.to}
                to={n.to}
                end={n.end}
                onClick={onClose}
                data-testid={`nav-${n.label.toLowerCase().replace(/\s+/g, "-")}`}
                className={({ isActive }) =>
                  `flex items-center gap-3 px-5 py-2 text-xs border-l-4 transition-colors ${
                    isActive
                      ? "bg-slate-800 text-white border-[#C27842]"
                      : "border-transparent text-slate-400 hover:bg-slate-800 hover:text-white hover:border-[#C27842]/50"
                  }`
                }
              >
                <n.icon className="w-3.5 h-3.5" />
                <span className="font-semibold">{n.label}</span>
              </NavLink>
            ))}
          </div>
        ))}
      </nav>

      {/* User footer */}
      <div className="border-t border-slate-800 p-4">
        <div className="flex items-center gap-3 mb-3">
          <div className="w-9 h-9 bg-[#C27842] text-white grid place-items-center font-bold">
            {user?.name?.[0]?.toUpperCase() || "U"}
          </div>
          <div className="flex-1 min-w-0">
            <div className="text-sm font-semibold text-white truncate">{user?.name}</div>
            <div className="text-[10px] uppercase tracking-wider text-slate-500">{user?.role}</div>
          </div>
        </div>
        <button
          onClick={onLogout}
          data-testid="logout-btn"
          className="w-full flex items-center justify-center gap-2 text-xs uppercase tracking-wider font-bold py-2 border border-slate-700 hover:border-[#C27842] hover:text-white transition-colors"
        >
          <LogOut className="w-3.5 h-3.5" /> Sign out
        </button>
      </div>
    </>
  );
}

/* ─────────────────────────────────────────────────────────────────────────────
   MOBILE: MORE DRAWER (slide-up panel with all nav groups)
   ───────────────────────────────────────────────────────────────────────────── */
function MoreDrawer({ open, onClose, workspace, user }) {
  const drawerRef = useRef(null);
  const groups = visibleGroups(workspace, user);

  // Lock body scroll while open
  useEffect(() => {
    if (open) {
      document.body.style.overflow = "hidden";
    } else {
      document.body.style.overflow = "";
    }
    return () => { document.body.style.overflow = ""; };
  }, [open]);

  // Close on Escape
  useEffect(() => {
    if (!open) return;
    const handleKey = (e) => { if (e.key === "Escape") onClose(); };
    window.addEventListener("keydown", handleKey);
    return () => window.removeEventListener("keydown", handleKey);
  }, [open, onClose]);

  return (
    <div
      className={`fixed inset-0 z-50 lg:hidden transition-all duration-300 ${
        open ? "visible" : "invisible pointer-events-none"
      }`}
      role="dialog"
      aria-modal="true"
      aria-label="More navigation"
    >
      {/* Scrim */}
      <div
        className={`absolute inset-0 bg-slate-900/60 backdrop-blur-sm transition-opacity duration-300 ${
          open ? "opacity-100" : "opacity-0"
        }`}
        onClick={onClose}
      />

      {/* Drawer panel */}
      <div
        ref={drawerRef}
        className={`absolute bottom-0 left-0 right-0 bg-[#0F172A] text-slate-300 rounded-t-2xl overflow-hidden flex flex-col transition-transform duration-300 ease-out ${
          open ? "translate-y-0" : "translate-y-full"
        }`}
        style={{ maxHeight: "75vh" }}
      >
        {/* Handle + header */}
        <div className="flex items-center justify-between px-5 pt-4 pb-3 border-b border-slate-800 flex-shrink-0">
          <div className="flex items-center gap-2">
            <div className="w-1 h-4 bg-[#C27842] rounded" />
            <span className="text-sm font-black text-white tracking-tight">All Sections</span>
          </div>
          <button
            onClick={onClose}
            className="text-slate-400 hover:text-white p-2 -mr-2 transition-colors"
            aria-label="Close"
            style={{ minHeight: 44, minWidth: 44, display: "flex", alignItems: "center", justifyContent: "center" }}
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* Drag indicator */}
        <div className="absolute top-2 left-1/2 -translate-x-1/2 w-10 h-1 bg-slate-700 rounded-full" />

        {/* Scrollable groups */}
        <div className="overflow-y-auto flex-1 py-3 space-y-4 pb-safe">
          {groups.map((group) => (
            <div key={group.key} className="space-y-0.5">
              <div className="px-5 py-1.5 text-[9px] uppercase tracking-[0.2em] font-black text-slate-500">
                {group.title}
              </div>
              {group.items.map((n) => (
                <NavLink
                  key={n.to}
                  to={n.to}
                  end={n.end}
                  onClick={onClose}
                  data-testid={`mobile-nav-${n.label.toLowerCase().replace(/\s+/g, "-")}`}
                  className={({ isActive }) =>
                    `flex items-center gap-4 px-5 transition-colors ${
                      isActive
                        ? "bg-slate-800 text-white border-l-4 border-[#C27842]"
                        : "border-l-4 border-transparent text-slate-400 hover:bg-slate-800/60 hover:text-white"
                    }`
                  }
                  style={{ minHeight: 48 }}
                >
                  <n.icon className="w-4 h-4 flex-shrink-0" />
                  <span className="text-sm font-semibold">{n.label}</span>
                </NavLink>
              ))}
            </div>
          ))}
          {/* Bottom safe area padding */}
          <div style={{ height: "env(safe-area-inset-bottom, 0px)" }} />
        </div>
      </div>
    </div>
  );
}

/* ─────────────────────────────────────────────────────────────────────────────
   MOBILE: USER MENU POPOVER (top-right of top bar)
   ───────────────────────────────────────────────────────────────────────────── */
function UserMenuPopover({ user, workspace, onSwitch, onLogout, open, onToggle }) {
  const ref = useRef(null);
  const navigate = useNavigate();


  useEffect(() => {
    if (!open) return;
    const handler = (e) => {
      if (ref.current && !ref.current.contains(e.target)) onToggle();
    };
    document.addEventListener("mousedown", handler);
    document.addEventListener("touchstart", handler);
    return () => {
      document.removeEventListener("mousedown", handler);
      document.removeEventListener("touchstart", handler);
    };
  }, [open, onToggle]);

  const workspaceOptions = [
    { key: "b2b",        label: "B2B Manufacturing" },
    { key: "online",     label: "Online Commerce" },
    { key: "management", label: "Management Dashboard" },
  ];

  return (
    <div className="relative" ref={ref}>
      {/* Avatar button */}
      <button
        onClick={onToggle}
        data-testid="user-menu-btn"
        aria-label="User menu"
        className="w-9 h-9 bg-[#C27842] text-white grid place-items-center font-bold text-sm rounded-sm focus:outline-none focus-visible:ring-2 focus-visible:ring-[#C27842] active:scale-95 transition-transform"
      >
        {user?.name?.[0]?.toUpperCase() || "U"}
      </button>

      {/* Dropdown */}
      <div
        className={`absolute right-0 top-full mt-2 w-72 bg-[#0F172A] border border-slate-700 rounded-lg shadow-2xl z-50 overflow-hidden transition-all duration-200 origin-top-right ${
          open ? "opacity-100 scale-100 pointer-events-auto" : "opacity-0 scale-95 pointer-events-none"
        }`}
      >
        {/* User info */}
        <div className="px-4 py-3 border-b border-slate-800">
          <div className="flex items-center gap-3">
            <div className="w-10 h-10 bg-[#C27842] text-white grid place-items-center font-bold flex-shrink-0">
              {user?.name?.[0]?.toUpperCase() || "U"}
            </div>
            <div className="min-w-0">
              <div className="text-sm font-semibold text-white truncate">{user?.name}</div>
              <div className="text-[10px] uppercase tracking-wider text-slate-500">{user?.role}</div>
            </div>
          </div>
        </div>

        {/* Workspace selector */}
        <div className="px-4 py-3 border-b border-slate-800">
          <div className="text-[9px] uppercase font-bold text-slate-500 tracking-wider mb-2">
            Active Workspace
          </div>
          <div className="space-y-1">
            {workspaceOptions.map((opt) => (
              <button
                key={opt.key}
                onClick={() => { onSwitch(opt.key); onToggle(); }}
                data-testid={`ws-switch-${opt.key}`}
                className={`w-full flex items-center justify-between px-3 transition-colors rounded ${
                  workspace === opt.key
                    ? "bg-slate-800 text-white"
                    : "text-slate-400 hover:bg-slate-800/60 hover:text-white"
                }`}
                style={{ minHeight: 44 }}
              >
                <span className="text-sm font-semibold">{opt.label}</span>
                {workspace === opt.key && (
                  <Check className="w-4 h-4 text-[#C27842] flex-shrink-0" />
                )}
              </button>
            ))}
          </div>
        </div>

        {/* Karigar App Link */}
        <div className="px-3 pt-2">
          <button
            onClick={() => { onToggle(); navigate("/karigar-login"); }}
            data-testid="open-karigar-app-btn"
            className="w-full flex items-center gap-3 px-3 text-[#C27842] hover:text-amber-400 transition-colors rounded hover:bg-slate-800/60"
            style={{ minHeight: 44 }}
          >
            <HardHat className="w-4 h-4 flex-shrink-0" />
            <span className="text-sm font-semibold">Karigar Portal (Phone + PIN)</span>
          </button>
        </div>

        {/* Logout */}
        <div className="p-3">
          <button
            onClick={onLogout}
            data-testid="logout-btn-mobile"
            className="w-full flex items-center gap-3 px-3 text-slate-400 hover:text-red-400 transition-colors rounded hover:bg-slate-800/60"
            style={{ minHeight: 44 }}
          >
            <LogOut className="w-4 h-4 flex-shrink-0" />
            <span className="text-sm font-semibold">Sign out</span>
          </button>
        </div>
      </div>
    </div>
  );

}

/* ─────────────────────────────────────────────────────────────────────────────
   MOBILE: BOTTOM TAB BAR
   ───────────────────────────────────────────────────────────────────────────── */
function BottomTabBar({ workspace, onMoreOpen, user }) {
  const tabs = (WORKSPACE_TABS[workspace] || WORKSPACE_TABS.management).filter(
    (t) => {
      if (!user) return true;
      const allItems = NAV_GROUPS.flatMap((g) => g.items);
      const navItem = allItems.find((n) => n.to === t.to);
      return !navItem || isNavItemVisible(navItem, user);
    }
  );

  return (
    <nav
      className="fixed bottom-0 left-0 right-0 z-40 lg:hidden bg-[#0F172A] border-t border-slate-800 flex items-stretch no-print"
      data-testid="mobile-bottom-tab-bar"
      style={{ paddingBottom: "env(safe-area-inset-bottom, 0px)" }}
    >
      {tabs.map((tab) => (
        <NavLink
          key={tab.to}
          to={tab.to}
          end={tab.end}
          data-testid={`tab-${tab.label.toLowerCase().replace(/\s+/g, "-")}`}
          className={({ isActive }) =>
            `flex-1 flex flex-col items-center justify-center gap-0.5 transition-colors ${
              isActive ? "text-[#C27842]" : "text-slate-500 hover:text-slate-300"
            }`
          }
          style={{ minHeight: 60 }}
        >
          {({ isActive }) => (
            <>
              <tab.icon
                className={`w-5 h-5 transition-transform ${isActive ? "scale-110" : ""}`}
              />
              <span
                className={`text-[10px] font-semibold tracking-tight ${
                  isActive ? "text-[#C27842]" : ""
                }`}
              >
                {tab.label}
              </span>
            </>
          )}
        </NavLink>
      ))}

      {/* More tab */}
      <button
        onClick={onMoreOpen}
        data-testid="tab-more"
        className="flex-1 flex flex-col items-center justify-center gap-0.5 text-slate-500 hover:text-slate-300 transition-colors"
        style={{ minHeight: 60 }}
        aria-label="More navigation options"
      >
        <MoreHorizontal className="w-5 h-5" />
        <span className="text-[10px] font-semibold tracking-tight">More</span>
      </button>
    </nav>
  );
}

/* ─────────────────────────────────────────────────────────────────────────────
   NOTIFICATION BELL (pickup-ready alerts for admin/manager/production)
   ─────────────────────────────────────────────────────────────────────────── */
const NOTIF_POLL_MS = 60_000;
const NOTIF_ROLES = ["admin", "manager", "production"];

const STAGE_LABELS_NOTIF = {
  procurement: "Procurement", cutting: "Cutting", folding: "Folding",
  attachment: "Attachment", stitching: "Stitching", lasting: "Lasting",
  sole_pasting: "Sole Pasting", finishing: "Finishing", qc_pack: "QC & Pack",
};

function playNotificationChime() {
  try {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    const ctx = new AudioCtx();
    const now = ctx.currentTime;
    [587.33, 880].forEach((freq, idx) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(freq, now + idx * 0.12);
      gain.gain.setValueAtTime(0.14, now + idx * 0.12);
      gain.gain.exponentialRampToValueAtTime(0.001, now + idx * 0.12 + 0.25);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + idx * 0.12);
      osc.stop(now + idx * 0.12 + 0.26);
    });
  } catch { /* ignore autoplay restrictions */ }
}

function NotificationBell({ userRole }) {
  const [notifs, setNotifs] = useState([]);
  const [open, setOpen] = useState(false);
  const [loading, setLoading] = useState(false);
  const [toastNotif, setToastNotif] = useState(null);
  const ref = useRef(null);
  const seenIdsRef = useRef(new Set());
  const initializedRef = useRef(false);
  const navigate = useNavigate();

  const canSee = Boolean(userRole);

  const fetchNotifs = useCallback(async () => {
    if (!canSee) return;
    try {
      if (["admin", "manager", "production", "sales"].includes(userRole)) {
        http.get("/pos/deadline-alerts").catch(() => {});
      }
      const { data } = await http.get("/notifications?unread_only=true");
      const list = data || [];
      if (!initializedRef.current) {
        list.forEach((n) => seenIdsRef.current.add(n.id));
        initializedRef.current = true;
      } else {
        const fresh = list.filter((n) => !seenIdsRef.current.has(n.id));
        if (fresh.length > 0) {
          fresh.forEach((n) => seenIdsRef.current.add(n.id));
          playNotificationChime();
          const latest = fresh[0];
          setToastNotif(latest);
          setTimeout(() => setToastNotif(null), 5000);
          if (typeof Notification !== "undefined" && Notification.permission === "granted") {
            const isMsgType = ["daily_task", "po_deadline", "po_extension_alert"].includes(latest.type);
            const title = isMsgType ? (latest.title || "ERP Alert") : "Pickup Alert";
            const body = isMsgType ? (latest.message || "") : `${latest.style_code} ready`;
            new Notification(title, { body });
          }
        }
      }
      setNotifs(list);
    } catch { /* silently ignore */ }
  }, [canSee, userRole]);

  useEffect(() => {
    fetchNotifs();
    let iv = setInterval(fetchNotifs, NOTIF_POLL_MS);

    const onVisibilityChange = () => {
      if (document.visibilityState === "visible") {
        fetchNotifs();
        clearInterval(iv);
        iv = setInterval(fetchNotifs, NOTIF_POLL_MS);
      } else {
        clearInterval(iv);
      }
    };

    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => {
      clearInterval(iv);
      document.removeEventListener("visibilitychange", onVisibilityChange);
    };
  }, [fetchNotifs]);


  // Close panel on outside click
  useEffect(() => {
    if (!open) return;
    const handler = (e) => { if (ref.current && !ref.current.contains(e.target)) setOpen(false); };
    document.addEventListener("mousedown", handler);
    document.addEventListener("touchstart", handler);
    return () => { document.removeEventListener("mousedown", handler); document.removeEventListener("touchstart", handler); };
  }, [open]);

  const markRead = async (id) => {
    setLoading(true);
    try {
      await http.patch(`/notifications/${id}/read`, {});
      setNotifs((prev) => prev.filter((n) => n.id !== id));
    } catch { /* ignore */ } finally { setLoading(false); }
  };

  const handleClickNotif = (n) => {
    markRead(n.id);
    setOpen(false);
    setToastNotif(null);
    if (n.type === "po_deadline" || n.type === "po_extension_alert") {
      navigate(n.link || "/pos?filter=alerts");
    } else if (n.type === "daily_task") {
      navigate(n.link || "/daily-tasks");
    } else {
      navigate("/production");
    }
  };

  if (!canSee) return null;

  const unreadCount = notifs.length;

  return (
    <div className="relative" ref={ref}>
      {/* Bell button */}
      <button
        onClick={() => {
          setOpen((v) => !v);
          fetchNotifs();
          if (typeof Notification !== "undefined" && Notification.permission === "default") {
            Notification.requestPermission().catch(() => {});
          }
        }}
        aria-label={`Notifications${unreadCount > 0 ? ` (${unreadCount} unread)` : ""}`}
        data-testid="notification-bell"
        className="relative p-2 text-slate-400 hover:text-white transition-colors rounded active:bg-slate-800"
        style={{ minHeight: 44, minWidth: 44, display: "flex", alignItems: "center", justifyContent: "center" }}
      >
        <Bell className="w-5 h-5" />
        {unreadCount > 0 && (
          <span
            className="absolute top-1 right-1 min-w-[17px] h-[17px] bg-red-500 text-white text-[10px] font-bold rounded-full flex items-center justify-center px-0.5"
            data-testid="notification-badge"
          >
            {unreadCount > 99 ? "99+" : unreadCount}
          </span>
        )}
      </button>

      {/* Drop-down panel */}
      <div
        className={`absolute right-0 top-full mt-2 w-80 bg-[#0F172A] border border-slate-700 rounded-xl shadow-2xl z-50 overflow-hidden transition-all duration-200 origin-top-right ${
          open ? "opacity-100 scale-100 pointer-events-auto" : "opacity-0 scale-95 pointer-events-none"
        }`}
        data-testid="notification-panel"
      >
        {/* Header */}
        <div className="flex items-center justify-between px-4 py-3 border-b border-slate-800">
          <span className="text-sm font-black text-white tracking-tight">Notifications</span>
          {unreadCount > 0 && (
            <span className="text-[10px] font-bold bg-red-500/15 text-red-400 border border-red-500/25 rounded-full px-2 py-0.5">
              {unreadCount} unread
            </span>
          )}
        </div>

        {/* List */}
        <div className="max-h-80 overflow-y-auto">
          {notifs.length === 0 ? (
            <div className="px-4 py-6 text-center text-slate-500 text-sm">No pending pickup alerts</div>
          ) : (
            notifs.map((n) => (
              <button
                key={n.id}
                onClick={() => handleClickNotif(n)}
                data-testid={`notif-item-${n.id}`}
                className="w-full text-left px-4 py-3 hover:bg-slate-800/60 border-b border-slate-800/60 transition-colors last:border-0"
              >
                <div className="flex items-start gap-3">
                  <div className={`w-2 h-2 rounded-full mt-1.5 flex-shrink-0 ${
                    n.type === "po_extension_alert" || (n.type === "po_deadline" && (n.title || "").includes("EXPIRED"))
                      ? "bg-rose-500 animate-pulse"
                      : n.type === "po_deadline"
                      ? "bg-amber-400"
                      : n.type === "daily_task"
                      ? "bg-[#C27842]"
                      : "bg-amber-400"
                  }`} />
                  <div className="min-w-0 flex-1">
                    {(n.type === "daily_task" || n.type === "po_deadline" || n.type === "po_extension_alert") ? (
                      <>
                        <div className="text-sm font-bold text-white truncate">{n.title || "Notification"}</div>
                        <div className="text-xs text-slate-300 mt-0.5 line-clamp-2">{n.message}</div>
                        <div className="text-[10px] text-slate-500 mt-0.5">
                          {n.created_at ? new Date(n.created_at).toLocaleString("en-IN", { hour: "2-digit", minute: "2-digit", day: "numeric", month: "short" }) : ""}
                        </div>
                      </>
                    ) : (
                      <>
                        <div className="text-sm font-bold text-white truncate">
                          {n.style_code} — {STAGE_LABELS_NOTIF[n.stage] || n.stage}
                        </div>
                        <div className="text-xs text-slate-400 mt-0.5">
                          {n.worker_name} · {n.completed_qty} pairs ready
                        </div>
                        <div className="text-[10px] text-slate-600 mt-0.5">
                          {n.at ? new Date(n.at).toLocaleString("en-IN", { hour: "2-digit", minute: "2-digit", day: "numeric", month: "short" }) : ""}
                        </div>
                      </>
                    )}
                  </div>
                </div>
              </button>
            ))
          )}
        </div>

        {notifs.length > 0 && (
          <div className="px-4 py-2 border-t border-slate-800 text-center">
            <span className="text-[10px] text-slate-500">Click an alert to open</span>
          </div>
        )}
      </div>

      {/* Live Toast Alert */}
      {toastNotif && (
        <div
          onClick={() => handleClickNotif(toastNotif)}
          className="fixed bottom-5 right-5 z-50 max-w-xs bg-[#0F172A] text-white border border-[#C27842] rounded-xl px-4 py-3 shadow-2xl cursor-pointer animate-bounce"
        >
          <div className="text-xs font-bold text-[#C27842]">
            🔔 {["daily_task", "po_deadline", "po_extension_alert"].includes(toastNotif.type) ? (toastNotif.title || "ERP Alert") : "Pickup Ready"}
          </div>
          <div className="text-xs text-slate-200 mt-0.5 line-clamp-2">
            {["daily_task", "po_deadline", "po_extension_alert"].includes(toastNotif.type) ? toastNotif.message : `${toastNotif.style_code} ready`}
          </div>
        </div>
      )}
    </div>
  );
}

/* ─────────────────────────────────────────────────────────────────────────────
   MOBILE: TOP BAR
   ───────────────────────────────────────────────────────────────────────────── */
function MobileTopBar({ user, workspace, onSwitch, onLogout }) {
  const location = useLocation();
  const navigate = useNavigate();
  const [userMenuOpen, setUserMenuOpen] = useState(false);

  const pageTitle = PAGE_TITLES[location.pathname] || "SSK Footcare";
  const isRoot = location.pathname === "/";

  const toggleUserMenu = useCallback(
    () => setUserMenuOpen((v) => !v),
    []
  );

  return (
    <header
      className="lg:hidden sticky top-0 z-40 bg-[#0F172A] border-b border-slate-800 no-print"
      data-testid="mobile-top-bar"
      style={{ minHeight: 56 }}
    >
      <div className="flex items-center justify-between px-3 h-14">
        {/* Left: back or logo */}
        <div className="flex items-center gap-1" style={{ minWidth: 44 }}>
          {!isRoot ? (
            <button
              onClick={() => navigate(-1)}
              aria-label="Go back"
              data-testid="back-btn"
              className="p-2 -ml-2 text-slate-400 hover:text-white transition-colors rounded active:bg-slate-800"
              style={{ minHeight: 44, minWidth: 44, display: "flex", alignItems: "center", justifyContent: "center" }}
            >
              <ChevronLeft className="w-6 h-6" />
            </button>
          ) : (
            <div className="w-8 h-8 bg-[#C27842] text-white grid place-items-center font-black ml-1">
              <Factory className="w-4 h-4" />
            </div>
          )}
        </div>

        {/* Center: page title */}
        <div className="flex-1 text-center px-2">
          <span className="text-sm font-black text-white tracking-tight truncate block">
            {isRoot ? "SSK FOOTCARE" : pageTitle}
          </span>
          {isRoot && (
            <span className="text-[9px] uppercase tracking-[0.2em] text-slate-500 block">
              {WORKSPACE_LABELS[workspace] || "ERP"}
            </span>
          )}
        </div>

        {/* Right: notification bell + user menu */}
        <div style={{ minWidth: 44 }} className="flex items-center justify-end gap-1">
          <NotificationBell userRole={user?.role} />
          <UserMenuPopover
            user={user}
            workspace={workspace}
            onSwitch={onSwitch}
            onLogout={onLogout}
            open={userMenuOpen}
            onToggle={toggleUserMenu}
          />
        </div>
      </div>
    </header>
  );
}

/* ─────────────────────────────────────────────────────────────────────────────
   DESKTOP: SIDEBAR (overlay drawer on mobile, static on desktop)
   ───────────────────────────────────────────────────────────────────────────── */

/* ─────────────────────────────────────────────────────────────────────────────
   ROOT COMPONENT
   ───────────────────────────────────────────────────────────────────────────── */
function PoDeadlineAlarmBar({ userRole }) {
  const [summary, setSummary] = useState(null);
  const [dismissed, setDismissed] = useState(false);
  const navigate = useNavigate();

  const canSee = ["admin", "manager", "production", "sales"].includes(userRole);

  useEffect(() => {
    if (!canSee) return;
    let mounted = true;
    const load = async () => {
      try {
        const { data } = await http.get("/pos/deadline-alerts");
        if (mounted && data?.counts) setSummary(data);
      } catch { /* ignore */ }
    };
    load();
    const iv = setInterval(load, 120_000);
    return () => { mounted = false; clearInterval(iv); };
  }, [canSee]);

  if (!canSee || dismissed || !summary || !summary.counts || summary.counts.total === 0) return null;

  const c = summary.counts;
  const isCritical = c.expired > 0 || c.critical_today > 0 || c.extension_action_required > 0;
  const parts = [];
  if (c.expired > 0) parts.push(`${c.expired} Expired/Overdue`);
  if (c.critical_today > 0) parts.push(`${c.critical_today} Due Today`);
  if (c.extension_action_required > 0) parts.push(`${c.extension_action_required} Need Client Extension`);
  if (c.urgent_3d > 0) parts.push(`${c.urgent_3d} Due ≤3d`);
  if (c.warning_7d > 0) parts.push(`${c.warning_7d} Due ≤7d`);

  return (
    <div
      data-testid="po-deadline-alarm-bar"
      className={`w-full border-b px-4 py-2 print:hidden no-print ${
        isCritical
          ? "bg-rose-950 text-rose-100 border-rose-700"
          : "bg-amber-950 text-amber-100 border-amber-700"
      }`}
    >
      <div className="max-w-7xl mx-auto flex flex-wrap items-center justify-between gap-2 text-xs">
        <div className="flex items-center gap-2">
          <AlertOctagon className={`w-4 h-4 shrink-0 ${isCritical ? "text-rose-400 animate-pulse" : "text-amber-400"}`} />
          <span className="font-bold uppercase tracking-wider">
            {isCritical ? "PO EXPIRY / DELIVERY ALARM:" : "PO 7-DAY DEADLINE WATCH:"}
          </span>
          <span className="font-mono">{parts.join(" · ")}</span>
        </div>
        <div className="flex items-center gap-2">
          <button
            onClick={() => navigate("/pos?filter=alerts")}
            className="px-2.5 py-1 rounded bg-white/15 hover:bg-white/25 font-bold uppercase tracking-wider text-[11px] transition-colors"
            data-testid="alarm-view-pos-btn"
          >
            Review &amp; Extend POs →
          </button>
          <button
            onClick={() => setDismissed(true)}
            className="p-1 rounded hover:bg-white/15 text-white/70 hover:text-white"
            title="Dismiss alarm"
          >
            <X className="w-3.5 h-3.5" />
          </button>
        </div>
      </div>
    </div>
  );
}


export default function AppShell() {
  const { user, logout } = useAuth();
  const navigate = useNavigate();
  const [workspace, setWorkspaceState] = useWorkspace();
  const [moreOpen, setMoreOpen] = useState(false);

  const switchWorkspace = useCallback((ws) => {
    localStorage.setItem("workspace", ws);
    window.dispatchEvent(new Event("workspaceChanged"));
    setWorkspaceState(ws);
    navigate("/");
  }, [navigate, setWorkspaceState]);

  const doLogout = useCallback(async () => {
    await logout();
    localStorage.removeItem("workspace");
    navigate("/login");
  }, [logout, navigate]);

  const location = useLocation();
  useEffect(() => {
    // Unconditionally clear any trapped body scroll locks on route change
    document.body.style.overflow = "";
  }, [location.pathname]);

  const openMore = useCallback(() => setMoreOpen(true), []);
  const closeMore = useCallback(() => setMoreOpen(false), []);

  return (
    <div className="min-h-screen flex flex-col lg:flex-row bg-[#F7F7F5] print:bg-white print:min-h-0 print:h-auto print:block print:p-0 print:m-0">

      {/* ── MOBILE TOP BAR ─────────────────────────────────────────── */}
      <MobileTopBar
        user={user}
        workspace={workspace}
        onSwitch={switchWorkspace}
        onLogout={doLogout}
      />

      {/* ── DESKTOP STATIC SIDEBAR ─────────────────────────────────── */}
      <aside
        className="hidden lg:flex w-64 bg-[#0F172A] text-slate-300 flex-col fixed left-0 top-0 bottom-0 z-20 h-screen"
        data-testid="sidebar"
      >
        <SidebarContent
          workspace={workspace}
          onSwitch={switchWorkspace}
          onClose={null}
          user={user}
          onLogout={doLogout}
        />
      </aside>

      {/* ── MAIN CONTENT ───────────────────────────────────────────── */}
      <main
        className="flex-1 min-w-0 lg:pl-64 mobile-main-content print:p-0 print:m-0 print:pl-0 print:w-full print:bg-white print:min-h-0 print:h-auto"
        data-testid="main-content"
      >
        <AlertBanner />
        <PoDeadlineAlarmBar userRole={user?.role} />
        <Outlet key={workspace} context={{ workspace }} />
      </main>


      {/* ── MOBILE: MORE DRAWER ────────────────────────────────────── */}
      <MoreDrawer
        open={moreOpen}
        onClose={closeMore}
        workspace={workspace}
        user={user}
      />

      {/* ── MOBILE: BOTTOM TAB BAR ─────────────────────────────────── */}
      <BottomTabBar
        workspace={workspace}
        onMoreOpen={openMore}
        user={user}
      />
    </div>
  );
}
