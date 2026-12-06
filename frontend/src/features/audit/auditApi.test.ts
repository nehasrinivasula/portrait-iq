import { describe, expect, it } from "vitest";
import { ACTION_OPTIONS, actionLabel, actionStage, auditParams, describeEntry, emptyAuditFilter, latestOffset, parseDetail, withRange } from "./auditApi";

describe("auditParams", () => {
  const now = new Date("2026-11-03T12:00:00.000Z");
  it("sends only paging when no filter is set", () => {
    expect(auditParams(emptyAuditFilter(), 50, 0).toString()).toBe("limit=50&offset=0");
  });
  it("trims the action", () => {
    const p = auditParams({ action: " job_start ", range: "any", since: null }, 50, 100);
    expect(p.get("action")).toBe("job_start");
    expect(p.get("offset")).toBe("100");
  });
  it("turns the range into an exact UTC start time, once", () => {
    const hour = withRange({ ...emptyAuditFilter(), range: "hour" }, now);
    expect(hour.since).toBe("2026-11-03T11:00:00.000Z");
    expect(withRange({ ...emptyAuditFilter(), range: "day" }, now).since).toBe("2026-11-02T12:00:00.000Z");
    expect(withRange(emptyAuditFilter(), now).since).toBe(null);
    // paging later keeps the same start time, however long it takes
    expect(auditParams(hour, 50, 50).get("since")).toBe("2026-11-03T11:00:00.000Z");
  });
});

describe("latestOffset", () => {
  it("is the start of the last page", () => {
    expect(latestOffset(0, 50)).toBe(0);
    expect(latestOffset(50, 50)).toBe(0);
    expect(latestOffset(51, 50)).toBe(50);
    expect(latestOffset(100, 50)).toBe(50);
    expect(latestOffset(101, 50)).toBe(100);
  });
});

describe("labels", () => {
  it("names tracked actions, puts each in its audit.json section, and keeps unknown ones readable", () => {
    expect(actionLabel("job_start")).toBe("Tools deployed");
    expect(actionStage("tool_result")).toBe("Results");
    expect(actionStage("discover")).toBe("Setup");
    expect(actionLabel("some_new_action")).toBe("some new action");
    expect(actionStage("some_new_action")).toBe("");
  });
});

describe("ACTION_OPTIONS", () => {
  // backend/tests/test_audit_actions_filterable.py checks this list equals the server's TRACKED set.
  it("offers the tracked actions by readable name, in label order, and not sign-in or page views", () => {
    expect(ACTION_OPTIONS).toContainEqual(["tool_result", "Tool result"]);
    const codes = ACTION_OPTIONS.map(([code]) => code);
    ["login", "logout", "session_lock", "devices_view", "audit_view"].forEach((c) => expect(codes).not.toContain(c));
    const labels = ACTION_OPTIONS.map(([, l]) => l);
    expect(labels).toEqual([...labels].sort((a, b) => a.localeCompare(b)));
  });
});

describe("readable details", () => {
  it("reads key=value text, values with spaces and lists included, and JSON", () => {
    expect(parseDetail("job=abc tools=['netshoot', 'rti'] option_keys={} x=1")).toEqual(
      { job: "abc", tools: "['netshoot', 'rti']", option_keys: "{}", x: "1" });
    expect(parseDetail('{"mode": "live", "ip": "192.168.0.3", "event": "completed"}')).toEqual(
      { mode: "live", ip: "192.168.0.3", event: "completed" });
  });
  it("turns what the server writes into a sentence", () => {
    const cases: [string, string, string][] = [
      ["job_start", "job=0123456789ab tools=['netshoot', 'tshark'] option_keys={} overridden_fields=['cpu_limit_pct'] audited={}",
        "Started run 01234567 with netshoot, tshark; changed settings: cpu limit pct"],
      ["job_step", "job=0123456789ab step=deploy_tools", "Run 01234567: deploy tools"],
      ["job_status", "job=0123456789ab status=done", "Run 01234567 is done"],
      ["tool_result", "job=0123456789ab tool=rti outcome=error", "rti failed"],
      ["connect", '{"mode": "live", "ip": "192.168.0.3", "event": "completed", "result": "ok"}',
        "Connected to 192.168.0.3 (ok), live mode"],
      ["discover", "system=192.168.0.3 found=3 kinds=['hub', 'viewer'] traffic=True", "Found 3 devices on 192.168.0.3 (hub, viewer)"],
      ["upload", "upload=u1 kind=pcap bytes=2048", "Uploaded a pcap file (2.0 KB)"],
      ["cleanup_item", "context=logout action=remove item=pod:piq-tshark-aaaa result=removed", "Removed tool pod piq-tshark-aaaa"],
      ["package_create", "job=unassigned export=exp-1 masked=True", "Started an export of imported logs, masked"],
      ["package_download", "job=0123456789ab file=portrait-iq-01234567.zip sha256=ff", "Downloaded portrait-iq-01234567.zip"],
    ];
    for (const [action, detail, sentence] of cases) expect(describeEntry(action, detail)).toBe(sentence);
  });
  it("keeps the stored text for unknown actions and empty details", () => {
    expect(describeEntry("something_new", "a=1")).toBe("a=1");
    expect(describeEntry("job_start", "")).toBe("");
  });
});
