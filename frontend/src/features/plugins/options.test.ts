import { afterEach, describe, expect, it, vi } from "vitest";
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
    expect(validateChoices(new Set(["netshoot"]), c)).toEqual({});
    expect(buildOptions(new Set(["netshoot"]), c)).toEqual({ netshoot: {
      ports: [22, 443, 6443],
      dns_names: ["kubernetes.default.svc.cluster.local", "axone-log-export-tcp.pm.svc.cluster.local"],
      extra_targets: [],
    } });
  });

  it("sends no options for the Prometheus TSDB export (always the whole database)", () => {
    const c = defaultChoices();
    expect(buildOptions(new Set(["prometheus_tsdb"]), c).prometheus_tsdb).toBeUndefined();
  });

  it("sends no options for core dumps", () => {
    const c = defaultChoices();
    const sel = new Set(["core_dumps"]);
    expect(validateChoices(sel, c)).toEqual({});
    expect(buildOptions(sel, c).core_dumps).toBeUndefined();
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
    c.tshark.durationS = "60";
    expect(buildOptions(new Set(["tshark"]), c)).toEqual({
      tshark: { mode: "run", duration_s: 60, interface: "any", filter_preset: "rti_all" },
    });
  });

  it("requires both RTI exports and sends them as files", () => {
    const c = defaultChoices();
    expect(validateChoices(new Set(["rti"]), c)["rti.upload"]).toMatch(/Admin Console \.xml/);
    c.rti.files.admin_console = "aaaa";
    expect(validateChoices(new Set(["rti"]), c)["rti.upload"]).toMatch(/Monitor session \(\.ser\)/);
    c.rti.files.monitor = "deadbeef";
    expect(validateChoices(new Set(["rti"]), c)).toEqual({});
    expect(buildOptions(new Set(["rti"]), c)).toEqual({
      rti: { mode: "import", files: { admin_console: "aaaa", monitor: "deadbeef" } },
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
    expect(text).toMatch(/asks about obfuscation, select No/);
    expect(text).toMatch(/File ▸ Save/);
    for (const d of [7, 12, 13]) expect(text).toContain(String(d));
    expect(text).toMatch(/\.xml/);
    expect(text).toMatch(/\.ser/);
    expect(text).not.toMatch(/docker run|start-rti-tools/i);   // no container setup here
    // The dialogs browse the container's disk, so files go to the shared folder, not a laptop path.
    expect(text).toContain("/home/developer/rti-out/discovery-data.xml");
    expect(text).toContain("/home/developer/rti-out/monitor-session.ser");
    expect(text).not.toMatch(/on your Desktop/);   // the dialogs browse the container's disk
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

describe("RTI guide Monitor launch", () => {
  it("gives Monitor a desktop icon, since the tools image only ships one for Admin Console", async () => {
    const { RTI_GUIDE_STEPS, RTI_SETUP_STEPS } = await import("./RtiExportGuide");
    const icon = "launch_admin.desktop > /home/developer/Desktop/launch_monitor.desktop";
    const monitor = RTI_GUIDE_STEPS.find((s) => /Monitor/.test(s.title))!.items.join("\n");
    expect(monitor).toMatch(/Double-click RTI Monitor/);
    expect(monitor).toContain(icon);            // the fallback for tools started without it
    expect(monitor).not.toMatch(/in the tools' desktop/);
    const setup = RTI_SETUP_STEPS.flatMap((s) => s.items).join("\n");
    expect(setup).toContain(icon);              // part of the first-time setup
    expect(setup).not.toMatch(/does not, and you start it/);
  });
});

describe("RTI guide shared folder", () => {
  it("starts the container with the folder the export steps save into", async () => {
    const { RTI_SETUP_STEPS } = await import("./RtiExportGuide");
    const run = RTI_SETUP_STEPS.flatMap((s) => s.items).find((i) => i.includes("docker run"))!;
    expect(run).toContain("-v ~/rti-out:/home/developer/rti-out");
    expect(run).toMatch(/Apple Silicon/);
  });
});

describe("RTI guide config hint", () => {
  it("only tells people to pick the setup path when they are not already on it", async () => {
    const { RTI_GUIDE_STEPS, guideText } = await import("./RtiExportGuide");
    const items = RTI_GUIDE_STEPS.flatMap((s) => s.items).filter((i) => /RTI config/.test(i));
    expect(items.length).toBe(2);
    for (const i of items) {
      expect(guideText(i, false)).toMatch(/I don't have the RTI tools yet/);
      expect(guideText(i, true)).not.toMatch(/I don't have the RTI tools yet/);
      expect(guideText(i, true)).toMatch(/step 2 above/);
    }
  });
});

describe("RTI tools image link", () => {
  afterEach(() => vi.unstubAllGlobals());
  const reply = (status: number, body: unknown, type = "application/json") =>
    new Response(JSON.stringify(body), { status, headers: { "content-type": type } });

  it("uses the ticket link when the server issues one", async () => {
    const { resolveImageUrl } = await import("./RtiExportGuide");
    const calls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      calls.push(`${init?.method ?? "GET"} ${url}`);
      return url.startsWith("/api/") ? reply(200, { url: "/downloads/rti-tools.tar?t=abc" })
                                     : new Response(null, { status: 200, headers: { "content-type": "application/x-tar" } });
    }));
    expect(await resolveImageUrl()).toBe("/downloads/rti-tools.tar?t=abc");
    expect(calls).toEqual(["POST /api/downloads/rti-tools/ticket", "HEAD /downloads/rti-tools.tar?t=abc"]);
  });

  it("falls back to the plain URL where there is no ticket endpoint", async () => {
    const { resolveImageUrl } = await import("./RtiExportGuide");
    vi.stubGlobal("fetch", vi.fn(async (url: string) =>
      url.startsWith("/api/") ? reply(404, { detail: "Not Found" })
                              : new Response(null, { status: 200, headers: { "content-type": "application/x-tar" } })));
    expect(await resolveImageUrl()).toBe("/downloads/rti-tools.tar");
  });

  it("reports the image as missing when the server answers with a page or a 404", async () => {
    const { resolveImageUrl } = await import("./RtiExportGuide");
    for (const head of [new Response("<html>", { status: 200, headers: { "content-type": "text/html" } }),
                        new Response(null, { status: 404 })]) {
      vi.stubGlobal("fetch", vi.fn(async (url: string) =>
        url.startsWith("/api/") ? reply(200, { url: "/downloads/rti-tools.tar?t=abc" }) : head.clone()));
      expect(await resolveImageUrl()).toBeNull();
    }
  });
});

describe("RTI tools image, prepared on demand", () => {
  afterEach(() => vi.unstubAllGlobals());
  const status = (state: string) => ({ enabled: true, state, message: "m", keep_minutes: 120 });
  const answer = (body: unknown, code = 200) =>
    new Response(JSON.stringify(body), { status: code, headers: { "content-type": "application/json" } });

  it("asks the server for the status, then to prepare, then to remove", async () => {
    const { getImageStatus, prepareImage, removeImage } = await import("./RtiExportGuide");
    const calls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      calls.push(`${init?.method ?? "GET"} ${url}`);
      return answer(status("preparing"));
    }));
    await getImageStatus(); await prepareImage(); await removeImage();
    expect(calls).toEqual([
      "GET /api/downloads/rti-tools/status",
      "POST /api/downloads/rti-tools/prepare",
      "DELETE /api/downloads/rti-tools",
    ]);
  });

  it("keeps checking only while the server is preparing", async () => {
    const { isPreparing } = await import("./RtiExportGuide");
    const s = (state: string) => status(state) as never;
    expect(isPreparing(s("preparing"))).toBe(true);
    for (const done of ["ready", "failed", "none", "expired", "off"]) expect(isPreparing(s(done))).toBe(false);
    expect(isPreparing(null)).toBe(false);
  });

  it("also keeps checking while the image is ready, so the page notices it went away after the download", async () => {
    const { shouldPoll } = await import("./RtiExportGuide");
    const s = (state: string) => status(state) as never;
    expect(shouldPoll(s("ready"))).toBe(true);
    expect(shouldPoll(s("preparing"))).toBe(true);
    for (const idle of ["none", "failed", "expired", "off"]) expect(shouldPoll(s(idle))).toBe(false);
  });
});
