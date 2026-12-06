import { useEffect, useMemo, useRef, useState, type PointerEvent as ReactPointerEvent } from "react";
import { Link, useParams } from "react-router-dom";
import { ApiError } from "../../api";
import type { Severity } from "../logs/logsApi";
import {
  captureKey, captureTone, clampOffset, clock, formatOffset, getTimeline, initialView, logKey, logTone,
  mergeRows, ms, skewHeadline, ticks, xOf, type Timeline,
} from "./timeline";
import "./jobResults.css";
import "./timeline.css";

const W = 1000;                       // SVG user units; the chart scales to the page width
const AXIS_Y = 18, CAP_Y = 28, CAP_H = 70, LOG_Y = 116, LOG_H = 40, H = 170;
const STEPS: [string, number][] = [["1 s", 1], ["1 min", 60], ["1 h", 3600]];

// One run's packet capture next to its logs, on one time axis, with the two clocks compared.
export default function TimelinePage() {
  const { jobId = "" } = useParams<{ jobId: string }>();
  const [offset, setOffset] = useState(0);
  const [offsetText, setOffsetText] = useState("0");
  const [minSeverity, setMinSeverity] = useState<Severity | "">("");
  const [data, setData] = useState<Timeline | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadKey, setLoadKey] = useState(0);
  const [view, setView] = useState<[number, number] | null>(null);
  const [drag, setDrag] = useState<[number, number] | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const svgRef = useRef<SVGSVGElement>(null);

  useEffect(() => {
    let live = true;
    setLoading(true);
    getTimeline(jobId, { offsetS: offset, minSeverity })
      .then((t) => { if (!live) return; setData(t); setError(null); setView(initialView(t)); })
      .catch((e) => {
        if (!live) return;
        setData(null);
        setError(e instanceof ApiError && e.status === 404 && e.message !== "Not Found"
          ? e.message : "Couldn't load the timeline for this run. Check the link, or try again.");
      })
      .finally(() => { if (live) setLoading(false); });
    return () => { live = false; };
  }, [jobId, offset, minSeverity, loadKey]);

  const applyOffset = (s: number) => { const v = clampOffset(s); setOffset(v); setOffsetText(String(v)); };
  const rows = useMemo(() => (data ? mergeRows(data) : []), [data]);
  const head = data ? skewHeadline(data) : null;
  const [start, end] = view ?? [0, 0];
  const x = (t: number) => xOf(t, start, end, W);
  const shortView = end - start < 20_000;
  const visible = rows.filter((r) => r.time >= start && r.time <= end);
  const maxPackets = Math.max(1, ...(data?.capture.buckets.map((b) => b.packets) ?? [1]));
  const bucketMs = (data?.capture.bucket_s ?? 1) * 1000;

  function toUnits(e: ReactPointerEvent): number {
    const box = svgRef.current?.getBoundingClientRect();
    return box && box.width ? ((e.clientX - box.left) / box.width) * W : 0;
  }
  function onUp() {
    if (drag && Math.abs(drag[1] - drag[0]) > 6) {
      const [a, b] = [Math.min(...drag), Math.max(...drag)];
      setView([start + (a / W) * (end - start), start + (b / W) * (end - start)]);
    }
    setDrag(null);
  }
  function pick(key: string) {
    setSelected(key);
    document.getElementById(`row-${key}`)?.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }

  return (
    <div className="job-results timeline-page">
      <Link to={`/jobs/${encodeURIComponent(jobId)}/results/tshark`}>Back to the capture result</Link>
      <h1>Capture and logs timeline</h1>
      <p className="muted">Run <code>{jobId.slice(0, 8)}</code> · the packet capture next to this run's logs, lined up by time. Packet contents are never read or stored: only times, addresses and ports.</p>

      {error && (
        <div className="alert error" role="alert">
          <strong>{error}</strong>
          <button type="button" className="btn ghost" onClick={() => setLoadKey((k) => k + 1)}>Try again</button>
        </div>
      )}
      {!error && !data && loading && <p className="muted" role="status">Loading…</p>}

      {data && head && (
        <>
          <div className={`alert ${head.tone === "warn" ? "warn" : head.tone === "ok" ? "ok" : "info"}`} role="status">
            <strong>{head.text}</strong>
            {data.skew?.notes.map((n) => <span key={n} className="timeline-note">{n}</span>)}
          </div>

          <section aria-labelledby="tl-clocks" className="timeline-clocks">
            <h2 id="tl-clocks">Clocks</h2>
            <table className="log-table">
              <tbody>
                <tr><th scope="row">Capture ({data.capture.clock}'s clock)</th>
                  <td>{data.capture.first_packet_raw ? `${new Date(data.capture.first_packet_raw).toLocaleString()} to ${new Date(data.capture.last_packet_raw!).toLocaleString()}` : "No packets"}</td></tr>
                {data.offset_s !== 0 && data.capture.first_packet && (
                  <tr><th scope="row">Capture, shifted {formatOffset(data.offset_s)}</th>
                    <td>{new Date(data.capture.first_packet).toLocaleString()} to {new Date(data.capture.last_packet!).toLocaleString()}</td></tr>
                )}
                <tr><th scope="row">This run's logs (each device's clock)</th>
                  <td>{data.logs.first ? `${new Date(data.logs.first).toLocaleString()} to ${new Date(data.logs.last!).toLocaleString()}` : "No logs stored for this run"}</td></tr>
              </tbody>
            </table>

            <div className="timeline-offset" role="group" aria-label="Shift capture times">
              <label htmlFor="tl-offset">Shift capture times (seconds)</label>
              <input id="tl-offset" type="number" inputMode="numeric" value={offsetText}
                onChange={(e) => setOffsetText(e.target.value)}
                onBlur={() => applyOffset(Number(offsetText))}
                onKeyDown={(e) => { if (e.key === "Enter") applyOffset(Number(offsetText)); }} />
              {STEPS.map(([label, s]) => (
                <span key={label} className="timeline-step">
                  <button type="button" className="btn ghost" aria-label={`Shift back ${label}`} onClick={() => applyOffset(offset - s)}>-{label}</button>
                  <button type="button" className="btn ghost" aria-label={`Shift forward ${label}`} onClick={() => applyOffset(offset + s)}>+{label}</button>
                </span>
              ))}
              {data.skew?.suggested_offset_s != null && data.skew.suggested_offset_s !== offset && (
                <button type="button" className="btn" onClick={() => applyOffset(data.skew!.suggested_offset_s!)}>
                  Apply suggested {formatOffset(data.skew.suggested_offset_s)}
                </button>
              )}
              {offset !== 0 && <button type="button" className="btn ghost" onClick={() => applyOffset(0)}>Reset</button>}
              <span className="muted">Only changes this view; nothing stored is changed.</span>
            </div>
          </section>

          {view && (
            <section aria-labelledby="tl-chart">
              <div className="timeline-toolbar">
                <h2 id="tl-chart">Timeline</h2>
                <label>Logs shown{" "}
                  <select value={minSeverity} onChange={(e) => setMinSeverity(e.target.value as Severity | "")}>
                    <option value="">All levels</option>
                    <option value="WARN">Warnings and errors</option>
                    <option value="ERROR">Errors only</option>
                  </select>
                </label>
                <button type="button" className="btn ghost" onClick={() => setView(initialView(data))}>Reset zoom</button>
              </div>
              <p className="muted">Drag across the chart to zoom in. Select a marker to find it in the list below.</p>
              <svg ref={svgRef} className="timeline-chart" viewBox={`0 0 ${W} ${H}`} role="img"
                aria-label={`Timeline from ${clock(start)} to ${clock(end)}: ${visible.length} events`}
                onPointerDown={(e) => { const u = toUnits(e); setDrag([u, u]); }}
                onPointerMove={(e) => { if (drag) setDrag([drag[0], toUnits(e)]); }}
                onPointerUp={onUp} onPointerLeave={() => setDrag(null)}>
                {ticks(start, end).map((t) => (
                  <g key={t}>
                    <line x1={x(t)} x2={x(t)} y1={AXIS_Y + 2} y2={H} className="tl-grid" />
                    <text x={x(t)} y={AXIS_Y - 4} className="tl-tick" textAnchor="middle">{clock(t, shortView)}</text>
                  </g>
                ))}
                <text x={4} y={CAP_Y + 12} className="tl-lane">Capture</text>
                <text x={4} y={LOG_Y + 12} className="tl-lane">Logs</text>
                <rect x={0} y={CAP_Y} width={W} height={CAP_H} className="tl-band" />
                <rect x={0} y={LOG_Y} width={W} height={LOG_H} className="tl-band" />

                {data.capture.buckets.map((b) => {
                  const t = ms(b.time);
                  if (t + bucketMs < start || t > end) return null;
                  const w = Math.max(1, x(t + bucketMs) - x(t));
                  const h = (b.packets / maxPackets) * (CAP_H - 20);
                  const hd = (b.dds / maxPackets) * (CAP_H - 20);
                  return (
                    <g key={b.time}>
                      <rect x={x(t)} y={CAP_Y + CAP_H - h} width={w} height={h} className="tl-rate" />
                      {hd > 0 && <rect x={x(t)} y={CAP_Y + CAP_H - hd} width={w} height={hd} className="tl-dds" />}
                    </g>
                  );
                })}

                {data.capture.events.map((e, i) => {
                  const key = captureKey(e, i), t0 = ms(e.time), t1 = e.end ? ms(e.end) : t0;
                  if (t1 < start || t0 > end) return null;
                  const tone = captureTone(e.kind);
                  return (
                    <g key={key} className={`tl-mark ${tone}${selected === key ? " selected" : ""}`}
                      onPointerDown={(ev) => ev.stopPropagation()} onClick={() => pick(key)}
                      tabIndex={0} role="button" aria-label={`${clock(t0)} ${e.label}`}
                      onKeyDown={(ev) => { if (ev.key === "Enter") pick(key); }}>
                      <title>{`${clock(t0, true)} ${e.label}${e.conversation ? ` · ${e.conversation}` : e.host ? ` · ${e.host}` : ""}`}</title>
                      {e.end
                        ? <rect x={x(t0)} y={CAP_Y + (e.kind.startsWith("dds") ? 2 : 18)} width={Math.max(3, x(t1) - x(t0))} height={14} />
                        : <rect x={x(t0) - 1.5} y={CAP_Y + 2} width={3} height={CAP_H - 4} />}
                    </g>
                  );
                })}

                {data.logs.items.map((e) => {
                  const key = logKey(e), t = ms(e.timestamp);
                  if (t < start || t > end) return null;
                  return (
                    <g key={key} className={`tl-mark ${logTone(e.severity)}${selected === key ? " selected" : ""}`}
                      onPointerDown={(ev) => ev.stopPropagation()} onClick={() => pick(key)}>
                      <title>{`${clock(t, true)} ${e.severity} ${e.device_id ?? ""}`}</title>
                      <rect x={x(t) - 1.5} y={LOG_Y + 3} width={3} height={LOG_H - 6} />
                    </g>
                  );
                })}

                {drag && <rect x={Math.min(...drag)} y={AXIS_Y} width={Math.abs(drag[1] - drag[0])} height={H - AXIS_Y} className="tl-drag" />}
              </svg>
              <ul className="timeline-legend">
                <li><span className="sw rate" />Packets per {data.capture.bucket_s} s</li>
                <li><span className="sw dds" />DDS / UMF packets</li>
                <li><span className="sw error" />Reset or ERROR</li>
                <li><span className="sw warn" />Retransmits, DDS gap or WARN</li>
                <li><span className="sw info" />Other log</li>
              </ul>
              {data.capture.packets_truncated && <p className="muted">This capture is very large: only its first {data.capture.packets.toLocaleString()} packets are shown.</p>}
              {data.capture.truncated && <p className="muted">The capture had {data.capture.events_total} events; the first {data.capture.events.length} are shown.</p>}
              {data.logs.total > data.logs.shown && <p className="muted">Showing the first {data.logs.shown} of {data.logs.total} log events in this window. Filter by level to see fewer.</p>}
              {data.logs.items.length === 0 && data.logs.first && <p className="muted">No logs from this run fall in the capture's time window{data.skew?.overlap ? "" : ": the clocks may be out of step (see above)"}.</p>}
            </section>
          )}

          {view && (
            <section aria-labelledby="tl-list">
              <h2 id="tl-list">Events in view ({visible.length})</h2>
              {visible.length === 0 ? <p className="muted">Nothing in this part of the timeline.</p> : (
                <table className="log-table timeline-rows">
                  <thead><tr><th scope="col">Time</th><th scope="col">From</th><th scope="col">Where</th><th scope="col">What</th></tr></thead>
                  <tbody>
                    {visible.map((r) => (
                      <tr key={r.key} id={`row-${r.key}`} className={`tl-row ${r.tone}${selected === r.key ? " selected" : ""}`}
                        onClick={() => setSelected(r.key)}>
                        <td>{clock(r.time, true)}</td>
                        <td>{r.side === "capture" ? "Capture" : "Log"}</td>
                        <td>{r.where}</td>
                        <td>{r.what}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </section>
          )}
        </>
      )}
    </div>
  );
}
