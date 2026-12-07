import { useEffect, useRef, useState } from "react";
import { NavLink, Outlet, useLocation } from "react-router-dom";
import { useAuth } from "../auth/AuthContext";
import CleanupDialog from "../features/cleanup/CleanupDialog";
import { getCleanup } from "../features/cleanup/cleanupApi";

// The target system is set on Home; the audit log is an admin record, so it sits next to the user.
const links = [
  { to: "/", label: "Home", end: true },
  { to: "/run", label: "Run diagnostics" },
  { to: "/logs", label: "Logs" },
  { to: "/export", label: "Exports" },
  { to: "/grafana", label: "Grafana Viewer" },
];

export default function AppLayout() {
  const { user, signOut } = useAuth();
  const { pathname } = useLocation();
  useEffect(() => { window.scrollTo(0, 0); }, [pathname]);   // a new page opens at its top, not at the old page's scroll
  const [ending, setEnding] = useState(false);       // the sign-out cleanup prompt
  const [recovery, setRecovery] = useState(false);   // leftovers found when the app opened
  const [menuOpen, setMenuOpen] = useState(false);   // the narrow-screen nav menu
  const menuRef = useRef<HTMLDivElement>(null);
  useEffect(() => { setMenuOpen(false); }, [pathname]);
  // Escape or a click outside closes the menu.
  useEffect(() => {
    if (!menuOpen) return;
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") setMenuOpen(false); };
    const onDown = (e: PointerEvent) => { if (!menuRef.current?.contains(e.target as Node)) setMenuOpen(false); };
    document.addEventListener("keydown", onKey);
    document.addEventListener("pointerdown", onDown);
    return () => { document.removeEventListener("keydown", onKey); document.removeEventListener("pointerdown", onDown); };
  }, [menuOpen]);

  // Once after sign-in or a refresh: if a crash or restart left tool pods or
  // files that nobody has chosen about, ask what to do with them.
  useEffect(() => {
    let live = true;
    getCleanup().then((s) => { if (live && s.state === "pending") setRecovery(true); }).catch(() => undefined);
    return () => { live = false; };
  }, []);

  return (
    <>
      <header className="app-header">
        {/* Narrow screens: the tabs fold into a menu behind this button (CSS shows one or the other). */}
        <div className="nav-menu" ref={menuRef}>
          <button type="button" className="nav-toggle" aria-label="Menu" aria-expanded={menuOpen}
            aria-controls="nav-menu-list" onClick={() => setMenuOpen((o) => !o)}>
            <span className="nav-toggle-bars" aria-hidden="true" />
          </button>
          {menuOpen && (
            <nav id="nav-menu-list" className="nav-menu-list" aria-label="Main">
              {links.map((l) => <NavLink key={l.to} to={l.to} end={l.end}>{l.label}</NavLink>)}
            </nav>
          )}
        </div>
        <strong>Portrait IQ</strong>
        <nav className="app-nav" aria-label="Main">
          {links.map((l) => <NavLink key={l.to} to={l.to} end={l.end}>{l.label}</NavLink>)}
        </nav>
        <span>
          <NavLink to="/audit" className="header-link">Audit log</NavLink>
          <span className="header-user">{user?.name}</span> <button className="btn ghost" onClick={() => setEnding(true)}>Sign out</button>
        </span>
      </header>
      <main className={`page${pathname.startsWith("/logs") ? " wide" : ""}`}><Outlet /></main>
      {recovery && !ending && <CleanupDialog context="restart" onClose={() => setRecovery(false)} />}
      {ending && <CleanupDialog context="logout" onClose={() => setEnding(false)} onSignOut={(undecided) => void signOut(undecided)} />}
    </>
  );
}
