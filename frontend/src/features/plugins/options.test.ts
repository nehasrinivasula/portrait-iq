import { describe, expect, it } from "vitest";
import { buildOptions, defaultChoices, validateChoices, validateTargetIp } from "./options";

describe("validateTargetIp", () => {
  it("accepts IPv4 and rejects the rest", () => {
    expect(validateTargetIp("192.168.0.3")).toBeNull();
    expect(validateTargetIp("")).toMatch(/Enter the IP/);
    expect(validateTargetIp("192.168.0.300")).toMatch(/valid IPv4/);
    expect(validateTargetIp("host.local")).toMatch(/valid IPv4/);
  });
});

describe("validateChoices / buildOptions", () => {
  it("only validates and sends options for selected tools", () => {
    const c = defaultChoices();
    c.rti.durationS = "1";
    expect(validateChoices(new Set(["netshoot"]), c)).toEqual({});
    expect(buildOptions(new Set(["netshoot"]), c)).toEqual({ netshoot: {
      ports: [22, 443, 6443],
      dns_names: ["kubernetes.default.svc.cluster.local", "axone-log-export-tcp.pm.svc.cluster.local"],
      extra_targets: [],
    } });
  });

  it("requires an uploaded capture for tshark import", () => {
    const c = defaultChoices();
    c.tshark.mode = "import";
    expect(validateChoices(new Set(["tshark"]), c)["tshark.upload"]).toBeDefined();
    c.tshark.uploadId = "abc";
    expect(validateChoices(new Set(["tshark"]), c)).toEqual({});
    expect(buildOptions(new Set(["tshark"]), c)).toEqual({ tshark: { mode: "import", upload_id: "abc" } });
  });

  it("bounds capture durations", () => {
    const c = defaultChoices();
    c.tshark.durationS = "901";
    expect(validateChoices(new Set(["tshark"]), c)["tshark.duration"]).toBeDefined();
    c.tshark.durationS = "900";   // tshark takes up to 15 minutes
    expect(validateChoices(new Set(["tshark"]), c)["tshark.duration"]).toBeUndefined();
    for (const bad of ["9", "301", "900"]) {   // RTI only 10 to 300 s (rti.py)
      c.rti.durationS = bad;
      expect(validateChoices(new Set(["rti"]), c)["rti.duration"]).toBeDefined();
    }
    c.rti.durationS = "30";
    c.tshark.durationS = "60";
    expect(buildOptions(new Set(["tshark", "rti"]), c)).toEqual({
      tshark: { mode: "run", duration_s: 60, interface: "any", filter_preset: "rti_all" },
      rti: { domain: 12, duration_s: 30 },
    });
  });

  it("requires an uploaded export for RTI import and sends artifact + upload_id", () => {
    const c = defaultChoices();
    c.rti.mode = "import";
    expect(validateChoices(new Set(["rti"]), c)["rti.upload"]).toMatch(/\.xml/);   // admin_console default
    c.rti.artifact = "monitor";
    expect(validateChoices(new Set(["rti"]), c)["rti.upload"]).toMatch(/\.ser/);
    c.rti.durationS = "1";   // ignored in import mode, so no duration error
    c.rti.uploadId = "deadbeef";
    expect(validateChoices(new Set(["rti"]), c)).toEqual({});
    expect(buildOptions(new Set(["rti"]), c)).toEqual({
      rti: { mode: "import", artifact: "monitor", upload_id: "deadbeef" },
    });
  });

  it("rejects interface and host values the backend will reject", () => {
    const c = defaultChoices();
    c.tshark.interfaceName = "-eth0";
    c.netshoot.dnsNames = "_invalid.example";
    c.netshoot.extraTargets = "-invalid.example";
    const errors = validateChoices(new Set(["tshark", "netshoot"]), c);
    expect(errors["tshark.interface"]).toBeDefined();
    expect(errors["netshoot.dnsNames"]).toBeDefined();
    expect(errors["netshoot.extraTargets"]).toBeDefined();
    c.tshark.interfaceName = "eth0.1";
    c.netshoot.dnsNames = "valid.example";
    c.netshoot.extraTargets = "2001:db8::1";
    expect(validateChoices(new Set(["tshark", "netshoot"]), c)).toEqual({});
  });

  it("sends exactly one live filter: a quick preset or a typed port", () => {
    const c = defaultChoices();
    c.tshark.preset = "rti_view_pod";
    expect(buildOptions(new Set(["tshark"]), c).tshark).toEqual({ mode: "run", duration_s: 60, interface: "any", filter_preset: "rti_view_pod" });

    c.tshark.filterKind = "manual";
    expect(validateChoices(new Set(["tshark"]), c)["tshark.port"]).toBeDefined();
    for (const bad of ["0", "65536", "80.5", "abc"]) {
      c.tshark.port = bad;
      expect(validateChoices(new Set(["tshark"]), c)["tshark.port"]).toBeDefined();
    }
    c.tshark.port = "7400";
    expect(validateChoices(new Set(["tshark"]), c)).toEqual({});
    expect(buildOptions(new Set(["tshark"]), c).tshark).toEqual({ mode: "run", duration_s: 60, interface: "any", capture_filter: "port 7400" });
    c.tshark.proto = "udp";
    expect(buildOptions(new Set(["tshark"]), c).tshark).toMatchObject({ capture_filter: "udp port 7400" });
  });
});

describe("RTI export guide (SCRUM-123)", () => {
  it("walks through both exports from the RTI tools on the laptop", async () => {
    const { RTI_GUIDE_STEPS } = await import("./RtiExportGuide");
    const text = RTI_GUIDE_STEPS.flatMap((s) => s.items).join("\n");
    expect(text).toMatch(/File ▸ Export Discovery Data/);
    expect(text).toMatch(/obfuscation option unchecked/);
    expect(text).toMatch(/File ▸ Save/);
    for (const d of [7, 12, 13]) expect(text).toContain(String(d));
    expect(text).toMatch(/\.xml/);
    expect(text).toMatch(/\.ser/);
    expect(text).not.toMatch(/docker|start-rti-tools|\/home\/developer/i);   // no container setup
  });

  it("generates a ready-made QoS config with domains + WAN ports pre-filled", async () => {
    const { buildQosXml } = await import("./RtiExportGuide");
    const xml = buildQosXml("10.0.0.9");
    // Every domain wired to the right WAN NodePort and profile.
    expect(xml).toContain("udpv4_wan://10.0.0.9:32007");   // domain 7
    expect(xml).toContain("udpv4_wan://10.0.0.9:32013");   // domain 12
    expect(xml).toContain("udpv4_wan://10.0.0.9:32015");   // domain 13
    expect(xml).toContain("umfwan_server_logger_qos");
    expect(xml).toContain("umfwan_server_sourcepod_qos");
    expect(xml).toContain("umfwan_server_viewpod_qos");
    expect(xml).not.toContain("ROUTER_HOST");              // host was supplied
    // Blank host leaves a clearly-marked placeholder instead.
    expect(buildQosXml("")).toContain("udpv4_wan://ROUTER_HOST:32013");
  });
});
