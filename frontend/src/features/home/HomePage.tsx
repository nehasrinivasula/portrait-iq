import { useEffect, useId, useState, type FormEvent, type ReactNode } from "react";
import * as RadioGroup from "@radix-ui/react-radio-group";
import { Link } from "react-router-dom";
import "../devices/devices.css";
import { ApiError } from "../../api";
import { validateTargetIp } from "../../validation";
import { checkConnection, type ConnectivityResult } from "../connect/connectionApi";
import { discover, KIND_LABELS, listDevices, SEARCH_LENGTHS, sortDevices, type Device } from "../devices/devicesApi";
import { downloadPackage, listExports, type Package } from "../export/exportApi";
import { STATE, what } from "../export/ExportHistory";
import { useJobs } from "../jobs/JobsContext";
import { IMPORTED, listLogSets, type LogSet } from "../logs/logsApi";
import { logSetTitle } from "../logs/SourcePicker";
import { listPlugins, type Plugin } from "../plugins/api";
import { parseServerTime, runHeadline } from "../plugins/progress";

// Landing page. The system first (an address to check, and the devices the last
// search found), then recent activity, then the tools. Every item links into the
// page that owns it; nothing here starts a run.

const RECENT = 5;
const when = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
const time = (s: string | null) => {
  const t = parseServerTime(s);
  return t === null ? "" : when.format(new Date(t));
};

// Discovery starts a short-lived pod on the live system, so search on our own
// at most once per app load, and only when no earlier search left any devices.
let autoSearched = false;

/** Load once on mount; null while loading, "error" if it failed. */
function useLoad<T>(load: () => Promise<T>): T | null | "error" {
  const [value, setValue] = useState<T | null | "error">(null);
  useEffect(() => {
    let live = true;
    load().then((v) => live && setValue(v)).catch(() => live && setValue("error"));
    return () => { live = false; };
  }, []); // eslint-disable-line react-hooks/exhaustive-deps
  return value;
}

/** Only roles with proof get a label: RTI traffic (hub, viewer), the node itself, or one the engineer set. */
const deviceLabel = (d: Device) => (d.kind === "server" ? "This system" : d.kind === "unknown" ? null : KIND_LABELS[d.kind]);

function Devices({ selectedIp, onPick, capture }: {
  selectedIp: string; onPick: (ip: string) => void;
  /** Live capture is on, so a longer search watches traffic longer. Off: the ARP table only, so length changes nothing. */
  capture: boolean;
}) {
  const uid = useId();
  const [devices, setDevices] = useState<Device[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [length, setLength] = useState<number>(SEARCH_LENGTHS[0].s);
  const [sweep, setSweep] = useState(false);

  async function search() {
    setBusy(true); setError(null);
    try { setDevices(sortDevices((await discover(capture ? length : SEARCH_LENGTHS[0].s, sweep)).devices)); }
    catch (e) { setError(e instanceof ApiError && e.status !== 0 ? e.message : "Can't reach the server."); }
    finally { setBusy(false); }
  }

  useEffect(() => {
    listDevices()
      .then((d) => {
        const saved = sortDevices(d.filter((x) => x.reachable));
        setDevices(saved);
        if (!saved.length && !autoSearched) { autoSearched = true; void search(); }
      })
      .catch(() => setDevices([]));
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  return (
    <div className="home-devices">
      <div className="home-devices-head">
        <h3>Devices</h3>
        <button type="button" className="btn ghost" onClick={() => void search()} disabled={busy} aria-busy={busy}>
          {busy ? "Searching…" : "Search again"}
        </button>
      </div>
      <details className="finder-options">
        <summary>Search options</summary>
        <div className="finder-options-body">
          {capture && (
            <RadioGroup.Root className="segmented" aria-labelledby={`${uid}-len`} value={String(length)}
              onValueChange={(v) => setLength(Number(v))} disabled={busy}>
              <span className="visually-hidden" id={`${uid}-len`}>Search length</span>
              {SEARCH_LENGTHS.map((l) => (
                <RadioGroup.Item key={l.s} value={String(l.s)} className="seg"><span>{l.label}</span></RadioGroup.Item>
              ))}
            </RadioGroup.Root>
          )}
          <label className="sweep-option">
            <input type="checkbox" checked={sweep} disabled={busy} onChange={(e) => setSweep(e.target.checked)} />
            <span>
              Also check every address on the network
              <span className="muted"> Sends one small packet to each address. Use only where the site allows network scanning.</span>
            </span>
          </label>
        </div>
      </details>
      {error && <div className="alert error" role="alert">{error}</div>}
      {devices === null || (busy && !devices.length)
        ? <p className="muted" role="status">{busy ? "Searching the system's network…" : "Loading…"}</p>
        : !devices.length
          ? <p className="muted">No devices found.</p>
          : (
            <ul className="device-chips" aria-label="Devices found">
              {devices.map((d) => {
                const label = deviceLabel(d);
                return (
                  <li key={d.id}>
                    <button type="button" className="device-chip" aria-pressed={d.ip_address === selectedIp.trim()}
                      onClick={() => onPick(d.ip_address)}>
                      <span className="mono">{d.ip_address}</span>
                      {label && <span className="device-chip-label">{label}</span>}
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
    </div>
  );
}

function SystemSection({ capture }: { capture: boolean }) {
  const uid = useId();
  const { targetIp, setTargetIp } = useJobs();
  const [check, setCheck] = useState<ConnectivityResult | null>(null);
  const [checkError, setCheckError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const ipError = targetIp.trim() ? validateTargetIp(targetIp) : null;

  const pick = (ip: string) => { setTargetIp(ip); setCheck(null); setCheckError(null); };

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (!targetIp.trim() || ipError) return;
    setBusy(true); setCheck(null); setCheckError(null);
    try { setCheck(await checkConnection(targetIp.trim())); }
    catch { setCheckError("The reachability check did not complete."); }
    finally { setBusy(false); }
  }

  return (
    <section className="card home-system" aria-labelledby={`${uid}-h`}>
      <h2 id={`${uid}-h`}>System</h2>
      <form className="home-target" onSubmit={submit} noValidate>
        <div className="field">
          <label htmlFor={`${uid}-ip`}>IP address</label>
          <input id={`${uid}-ip`} inputMode="decimal" autoComplete="off" placeholder="192.168.0.3" value={targetIp}
            aria-invalid={!!ipError} aria-describedby={ipError ? `${uid}-err` : undefined}
            onChange={(e) => pick(e.target.value)} />
          {ipError && <div id={`${uid}-err`} className="error-text">{ipError}</div>}
        </div>
        <button className="btn" type="submit" disabled={busy || !targetIp.trim() || !!ipError} aria-busy={busy}>
          {busy ? "Checking…" : "Check reachability"}
        </button>
      </form>

      {checkError && <div className="alert error" role="alert">{checkError}</div>}
      {check && (
        <ul className="home-ports" aria-live="polite">
          {check.results.map((r) => {
            const ok = r.status === "reachable";
            return (
              <li key={r.port} className={ok ? "ok" : "fail"}>
                <strong>Port {r.port} {ok ? "open" : "closed"}</strong>
                <span>{r.message}</span>
              </li>
            );
          })}
        </ul>
      )}

      <Devices selectedIp={targetIp} onPick={pick} capture={capture} />
    </section>
  );
}

function Panel({ title, link, children }: { title: string; link?: { to: string; label: string }; children: ReactNode }) {
  return (
    <section className="card home-panel" aria-label={title}>
      <div className="home-panel-head">
        <h2>{title}</h2>
        {link && <Link to={link.to}>{link.label}</Link>}
      </div>
      {children}
    </section>
  );
}

function Loaded<T>({ value, empty, children }: { value: T[] | null | "error"; empty: string; children: (v: T[]) => ReactNode }) {
  if (value === "error") return <p className="text-error" role="alert">Couldn't load this.</p>;
  if (value === null) return <p className="muted" role="status">Loading…</p>;
  if (value.length === 0) return <p className="muted">{empty}</p>;
  return <>{children(value)}</>;
}

/** One row of a recent list: a title and a detail line that cut off with "…" instead of squeezing, plus an optional action. */
function Item({ title, to, meta, metaClass, action }: {
  title: string; to?: string; meta: string; metaClass?: string; action?: ReactNode;
}) {
  return (
    <li className="home-item">
      <div className="home-item-main">
        {to ? <Link to={to} className="home-item-title" title={title}>{title}</Link>
          : <span className="home-item-title" title={title}>{title}</span>}
        <span className={`home-item-meta ${metaClass ?? ""}`} title={meta}>{meta}</span>
      </div>
      {action}
    </li>
  );
}

export default function HomePage() {
  const plugins = useLoad(listPlugins);
  const sets = useLoad(listLogSets);
  const exports = useLoad(listExports);
  const [downloading, setDownloading] = useState<string | null>(null);

  const ok = <T,>(v: T | null | "error") => (v === null || v === "error" ? null : v);
  const status = (v: unknown) => (v === "error" ? "error" : null);
  const runs = ok(sets)?.filter((s) => s.job_id !== IMPORTED) ?? status(sets);
  const sources = ok(sets)?.filter((s) => s.events > 0) ?? status(sets);
  const packages = ok(exports)?.exports ?? status(exports);
  const tools = ok(plugins)?.plugins.filter((p) => p.name !== "hub_import") ?? status(plugins);

  async function download(p: Package) {
    setDownloading(p.export_id);
    try { await downloadPackage(p.export_id, p.file_name ?? "export.zip"); } finally { setDownloading(null); }
  }

  return (
    <>
      <h1>Home</h1>
      {/* The server notes tshark only when live capture is off (orchestrator/routes.py list_plugins). */}
      <SystemSection capture={!ok(plugins)?.plugins.find((p) => p.name === "tshark")?.note} />

      <div className="home-grid">
        <Panel title="Recent runs" link={{ to: "/run", label: "Run diagnostics" }}>
          <Loaded value={runs} empty="No runs yet.">
            {(list: LogSet[]) => (
              <ul className="home-list">
                {list.slice(0, RECENT).map((r) => {
                  const [kind, label] = runHeadline(r.status ?? "");
                  return (
                    <Item key={r.job_id} title={logSetTitle(r, r.job_id)} to={`/jobs/${encodeURIComponent(r.job_id)}/results`}
                      meta={[r.tools.join(", "), r.status ? label : ""].filter(Boolean).join(" · ")}
                      metaClass={kind === "error" ? "text-error" : undefined} />
                  );
                })}
              </ul>
            )}
          </Loaded>
        </Panel>

        <Panel title="Recent exports" link={{ to: "/export", label: "Exports" }}>
          <Loaded value={packages} empty="No exports yet.">
            {(list: Package[]) => (
              <ul className="home-list">
                {list.slice(0, RECENT).map((p) => (
                  <Item key={p.export_id} title={what(p)}
                    meta={[time(p.started_at), p.downloadable ? "" : STATE[p.state] ?? p.state].filter(Boolean).join(" · ")}
                    action={p.downloadable && (
                      <button type="button" className="btn ghost" disabled={downloading === p.export_id}
                        aria-label={`Download ${what(p)}`} onClick={() => void download(p)}>
                        {downloading === p.export_id ? "Downloading…" : "Download"}
                      </button>
                    )} />
                ))}
              </ul>
            )}
          </Loaded>
        </Panel>

        <Panel title="Log sources" link={{ to: "/logs", label: "Logs" }}>
          <Loaded value={sources} empty="No logs yet.">
            {(list: LogSet[]) => (
              <ul className="home-list">
                {list.slice(0, RECENT).map((s) => (
                  <Item key={s.job_id} title={logSetTitle(s, s.job_id)} to={`/logs?job=${encodeURIComponent(s.job_id)}`}
                    meta={`${s.events.toLocaleString()} entries`} />
                ))}
              </ul>
            )}
          </Loaded>
        </Panel>
      </div>

      <Panel title="Tools" link={{ to: "/run", label: "Run diagnostics" }}>
        <Loaded value={tools} empty="No tools are installed on this server.">
          {(list: Plugin[]) => (
            <ul className="tool-tiles">
              {list.map((p) => {
                const body = (
                  <>
                    <strong>{p.display_name}</strong>
                    <span className="muted">{p.description}</span>
                    {p.note && <span className="tool-tile-note">{p.note}</span>}
                  </>
                );
                return (
                  <li key={p.name}>
                    {p.enabled
                      ? <Link className="tool-tile" to={`/run?tool=${encodeURIComponent(p.name)}`}>{body}</Link>
                      : <div className="tool-tile off" aria-disabled="true">{body}</div>}
                  </li>
                );
              })}
            </ul>
          )}
        </Loaded>
      </Panel>
    </>
  );
}
