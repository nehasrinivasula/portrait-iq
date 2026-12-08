import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { apiFetch, setUnauthorizedHandler, tokenStore, type SignOutReason } from "../api";
import { endServerSession } from "../features/cleanup/cleanupApi";

// 5 idle minutes, matching backend SESSION_IDLE_TIMEOUT_SECONDS.
const IDLE_MS = 5 * 60_000;
const WARN_MS = 60_000;

export const IDLE_LABEL = IDLE_MS % 60_000 === 0 ? `${IDLE_MS / 60_000} minutes` : `${IDLE_MS / 1000} seconds`;

type User = { username: string; name: string };

interface AuthState {
  user: User | null;
  ready: boolean;
  login: (username: string, password: string) => Promise<void>;
  logout: (reason?: "idle" | SignOutReason) => void;
  /** The engineer chose to sign out: end the session on the server too, then clear it here. */
  signOut: (leftoversUndecided?: number) => Promise<void>;
  notice: string | null;
  /** Seconds until idle sign-out; null until the final minute. */
  idleSecondsLeft: number | null;
}

const Ctx = createContext<AuthState | null>(null);
export const useAuth = () => {
  const v = useContext(Ctx);
  if (!v) throw new Error("useAuth outside AuthProvider");
  return v;
};

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<User | null>(null);
  const [ready, setReady] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [idleSecondsLeft, setIdleSecondsLeft] = useState<number | null>(null);
  const lastActivity = useRef(Date.now());

  // Demo branch: no login screen. Get a token for the demo user without a password.
  const demoLogin = useCallback(async () => {
    const res = await apiFetch<{ access_token: string }>("/api/auth/demo", { method: "POST" });
    tokenStore.set(res.access_token);
    setUser(await apiFetch<User>("/api/auth/me"));
  }, []);

  const logout = useCallback((reason?: "idle" | SignOutReason) => {
    tokenStore.clear();
    setUser(null);
    demoLogin().catch(() => {}); // demo: any sign-out (manual, idle, expired) signs straight back in
    setNotice(
      reason === "idle"
        ? `You were signed out after ${IDLE_LABEL} of inactivity.`
        : reason === "expired"
          ? "Your session expired. Please sign in again."
          : reason === "locked"
            ? "Your session was locked after inactivity. Sign in again to unlock."
            : null,
    );
  }, []);

  const signOut = useCallback(async (leftoversUndecided = 0) => {
    await endServerSession(leftoversUndecided);
    logout();
  }, [logout]);

  useEffect(() => {
    setUnauthorizedHandler(logout);
    return () => setUnauthorizedHandler(null);
  }, [logout]);

  // Restore a session after refresh. A session the server locked answers 423,
  // which signs out through the handler above with the "locked" notice.
  useEffect(() => {
    (tokenStore.get() ? apiFetch<User>("/api/auth/me").then(setUser) : Promise.reject())
      .catch(() => { tokenStore.clear(); return demoLogin(); })
      .catch(() => {}) // demo sign-in unavailable: fall back to the login page
      .finally(() => setReady(true));
  }, [demoLogin]);

  // Sign out after IDLE_MS without input; show a countdown for the final WARN_MS.
  useEffect(() => {
    if (!user) return;
    lastActivity.current = Date.now();
    const events = ["mousemove", "keydown", "click", "touchstart"] as const;
    const touch = () => {
      lastActivity.current = Date.now();
    };
    events.forEach((e) => window.addEventListener(e, touch));
    let checking = false;
    const tick = window.setInterval(() => {
      const left = IDLE_MS - (Date.now() - lastActivity.current);
      if (left > 0) return setIdleSecondsLeft(left <= WARN_MS ? Math.ceil(left / 1000) : null);
      if (checking) return;
      // The server decides: while a run is going it keeps the session open (200); otherwise
      // it answers 423, which signs out through the unauthorized handler.
      checking = true;
      apiFetch("/api/auth/me")
        .then(() => { lastActivity.current = Date.now(); setIdleSecondsLeft(null); })
        .catch(() => logout("idle"))
        .finally(() => { checking = false; });
    }, 500);
    return () => {
      window.clearInterval(tick);
      events.forEach((e) => window.removeEventListener(e, touch));
      setIdleSecondsLeft(null);
    };
  }, [user, logout]);

  const login = useCallback(async (username: string, password: string) => {
    const res = await apiFetch<{ access_token: string }>("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ username, password }),
    });
    tokenStore.set(res.access_token);
    const me = await apiFetch<User>("/api/auth/me");
    setNotice(null);
    setUser(me);
  }, []);

  return <Ctx.Provider value={{ user, ready, login, logout, signOut, notice, idleSecondsLeft }}>{children}</Ctx.Provider>;
}
