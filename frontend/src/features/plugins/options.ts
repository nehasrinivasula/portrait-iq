// Pure helpers for the Run page: validation (D-9) and building the
// plugin_options payload. Limits mirror backend/app/collectors/*.py.

export { validateTargetIp } from "../../validation";

/** tshark's capture length limits (tshark.py: 5 to 900 s). */
export interface DurationLimits { min: number; max: number }
export const TSHARK_DURATION: DurationLimits = { min: 5, max: 900 };
export const DURATION_PRESETS = [
  { s: 30, label: "30 sec" },
  { s: 60, label: "1 min" },
  { s: 300, label: "5 min" },
  { s: 900, label: "15 min" },
] as const;
export const TSHARK_DEFAULT_S = 60;

/** Core dumps can hold patient data: each run needs a reason (core_dumps.py, audited). */
export const CORE_DUMPS_REASON_MAX = 500;

/** Named capture filters the backend expands (docs/plugins-api.md). */
export const TSHARK_PRESETS = [
  { id: "rti_all", label: "All UMF RTI traffic", hint: "Domains 7, 12 and 13" },
  { id: "rti_logging", label: "RTI logging", hint: "Domain 7" },
  { id: "rti_source_pod", label: "RTI source pod", hint: "Domain 12" },
  { id: "rti_view_pod", label: "RTI view pod", hint: "Domain 13" },
] as const;
export type TsharkPresetId = (typeof TSHARK_PRESETS)[number]["id"];

/** RTI import mode (SCRUM-123): the two GUI exports the operator uploads. Both go
 * in one box and the server works out which is which (POST /api/uploads/rti). */
export const RTI_ARTIFACTS = [
  { id: "admin_console", accept: ".xml", label: "Admin Console export (.xml)",
    how: "RTI Admin Console ▸ File ▸ Export Discovery Data" },
  { id: "monitor", accept: ".ser", label: "RTI Monitor session (.ser)",
    how: "RTI Monitor ▸ File ▸ Save" },
] as const;
export type RtiArtifactId = (typeof RTI_ARTIFACTS)[number]["id"];

export interface TsharkChoice {
  mode: "run" | "import";
  durationS: string;
  uploadId: string | null;
  /** quick = a named preset, manual = a port the engineer types. */
  filterKind: "quick" | "manual";
  preset: TsharkPresetId;
  port: string;
  proto: "any" | "tcp" | "udp";
  interfaceName: string;
}
export interface RtiChoice {
  /** The RTI tool is import-only: ingest the uploaded RTI GUI exports (.xml and
   * .ser). Maps each export to its upload id; the server detected which is which. */
  files: Partial<Record<RtiArtifactId, string>>;
}
export interface Choices {
  tshark: TsharkChoice;
  rti: RtiChoice;
  netshoot: { ports: string; dnsNames: string; extraTargets: string };
  core_dumps: { reason: string };
}

export const defaultChoices = (): Choices => ({
  tshark: {
    mode: "run", durationS: String(TSHARK_DEFAULT_S), uploadId: null,
    filterKind: "quick", preset: "rti_all", port: "", proto: "any", interfaceName: "any",
  },
  rti: { files: {} },
  netshoot: { ports: "22, 443, 6443", dnsNames: "kubernetes.default.svc.cluster.local, axone-log-export-tcp.pm.svc.cluster.local", extraTargets: "" },
  core_dumps: { reason: "" },
});

const splitList = (value: string) => value.split(",").map((item) => item.trim()).filter(Boolean);
const HOST = /^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\.?$/;
const validHost = (name: string) => {
  if (HOST.test(name)) return true;
  try { return new URL(`http://[${name}]/`).hostname.startsWith("["); }
  catch { return false; }
};

const wholeSeconds = (v: string, lim: DurationLimits): string | null => {
  const n = Number(v);
  return v.trim() !== "" && Number.isInteger(n) && n >= lim.min && n <= lim.max
    ? null
    : `Enter a whole number of seconds from ${lim.min} to ${lim.max}.`;
};

const validPort = (v: string): boolean => {
  const n = Number(v);
  return v.trim() !== "" && Number.isInteger(n) && n >= 1 && n <= 65535;
};

/** One message per field problem, keyed by field id, for the selected tools only. */
export function validateChoices(selected: Set<string>, c: Choices): Record<string, string> {
  const errs: Record<string, string> = {};
  if (selected.has("tshark")) {
    if (c.tshark.mode === "run") {
      const e = wholeSeconds(c.tshark.durationS, TSHARK_DURATION);
      if (e) errs["tshark.duration"] = e;
      if (!/^[A-Za-z0-9][A-Za-z0-9._:-]{0,31}$/.test(c.tshark.interfaceName))
        errs["tshark.interface"] = "Enter an interface name such as any or eth0.";
      if (c.tshark.filterKind === "manual" && !validPort(c.tshark.port))
        errs["tshark.port"] = "Enter a port number from 1 to 65535.";
    } else if (!c.tshark.uploadId) {
      errs["tshark.upload"] = "Choose a .pcap or .pcapng capture to import.";
    }
  }
  if (selected.has("rti")) {
    const missing = RTI_ARTIFACTS.filter((a) => !c.rti.files[a.id]);
    if (missing.length === RTI_ARTIFACTS.length) errs["rti.upload"] = "Upload the Admin Console .xml and the RTI Monitor .ser.";
    else if (missing.length) errs["rti.upload"] = `Still needed: the ${missing[0].label}.`;
  }
  if (selected.has("core_dumps")) {
    const reason = c.core_dumps.reason.trim();
    if (!reason) errs["core_dumps.reason"] = "Say why the core dumps are needed (it goes in the audit log).";
    else if (reason.length > CORE_DUMPS_REASON_MAX)
      errs["core_dumps.reason"] = `Keep the reason under ${CORE_DUMPS_REASON_MAX} characters.`;
  }
  if (selected.has("netshoot")) {
    const ports = splitList(c.netshoot.ports);
    if (ports.length > 20 || ports.some((port) => !validPort(port)))
      errs["netshoot.ports"] = "Use up to 20 comma-separated ports from 1 to 65535.";
    for (const [key, value] of [["dnsNames", c.netshoot.dnsNames], ["extraTargets", c.netshoot.extraTargets]]) {
      const names = splitList(value);
      if (names.length > 20 || names.some((name) => !validHost(name)))
        errs[`netshoot.${key}`] = "Use up to 20 comma-separated host names or IP addresses.";
    }
  }
  return errs;
}

/** Headers-only stays on (the backend default); the UI never offers full payload. */
export function buildOptions(selected: Set<string>, c: Choices): Record<string, Record<string, unknown>> {
  const out: Record<string, Record<string, unknown>> = {};
  if (selected.has("tshark")) {
    const t = c.tshark;
    if (t.mode === "import") out.tshark = { mode: "import", upload_id: t.uploadId };
    else {
      const filter =
        t.filterKind === "quick"
          ? { filter_preset: t.preset }
          : { capture_filter: `${t.proto === "any" ? "" : `${t.proto} `}port ${Number(t.port)}` };
      out.tshark = { mode: "run", duration_s: Number(t.durationS), interface: t.interfaceName, ...filter };
    }
  }
  if (selected.has("rti")) out.rti = { mode: "import", files: { ...c.rti.files } };
  if (selected.has("core_dumps")) out.core_dumps = { reason: c.core_dumps.reason.trim() };
  if (selected.has("netshoot")) out.netshoot = {
    ports: splitList(c.netshoot.ports).map(Number), dns_names: splitList(c.netshoot.dnsNames),
    extra_targets: splitList(c.netshoot.extraTargets),
  };
  return out;
}
