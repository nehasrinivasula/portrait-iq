import * as Label from "@radix-ui/react-label";
import * as RadioGroup from "@radix-ui/react-radio-group";
import DurationField from "./DurationField";
import RtiExportGuide from "./RtiExportGuide";
import {
  CORE_DUMPS_REASON_MAX, RTI_ARTIFACTS, TSHARK_DURATION, TSHARK_PRESETS,
  type Choices, type RtiArtifactId, type TsharkChoice,
} from "./options";

interface Props {
  uid: string;
  choices: Choices;
  onChoices: (c: Choices) => void;
  errors: Record<string, string>;
  upload: { name: string | null; busy: boolean; error: string | null; onFile: (f: File | undefined) => void };
}

// Settings for the tools that have any. Each tool keeps its own limits.
export function TsharkOptions({ uid, choices, onChoices, errors, upload }: Props) {
  const t = choices.tshark;
  const set = (patch: Partial<TsharkChoice>) => onChoices({ ...choices, tshark: { ...t, ...patch } });

  return (
    <div className="plugin-options">
      <RadioGroup.Root className="segmented" aria-label="tshark mode" value={t.mode}
        onValueChange={(v) => set({ mode: v as TsharkChoice["mode"] })}>
        <RadioGroup.Item value="run" className="seg"><span>Capture live</span></RadioGroup.Item>
        <RadioGroup.Item value="import" className="seg"><span>Import a capture file</span></RadioGroup.Item>
      </RadioGroup.Root>

      {t.mode === "run" ? (
        <>
          <DurationField id={`${uid}-t-dur`} label="Capture length" value={t.durationS} onChange={(v) => set({ durationS: v })} limits={TSHARK_DURATION}
            error={errors["tshark.duration"]} hint="Packet headers only; no message contents are kept." />
          <div className="field">
            <Label.Root htmlFor={`${uid}-t-interface`}>Capture interface</Label.Root>
            <input id={`${uid}-t-interface`} value={t.interfaceName} aria-invalid={!!errors["tshark.interface"]}
              onChange={(e) => set({ interfaceName: e.target.value })} />
            {errors["tshark.interface"] && <div className="error-text" role="alert">{errors["tshark.interface"]}</div>}
          </div>

          <div className="field">
            <span className="filter-label" id={`${uid}-t-filter`}>What to capture</span>
            <RadioGroup.Root className="segmented" aria-labelledby={`${uid}-t-filter`} value={t.filterKind}
              onValueChange={(v) => set({ filterKind: v as TsharkChoice["filterKind"] })}>
              <RadioGroup.Item value="quick" className="seg"><span>Quick</span></RadioGroup.Item>
              <RadioGroup.Item value="manual" className="seg"><span>Manual port</span></RadioGroup.Item>
            </RadioGroup.Root>
          </div>

          {t.filterKind === "quick" ? (
            <RadioGroup.Root className="option-list" aria-label="Quick capture filter" value={t.preset}
              onValueChange={(v) => set({ preset: v as TsharkChoice["preset"] })}>
              {TSHARK_PRESETS.map((p) => (
                <RadioGroup.Item key={p.id} value={p.id} className="seg option">
                  <span>{p.label}</span> <span className="opt-hint">{p.hint}</span>
                </RadioGroup.Item>
              ))}
            </RadioGroup.Root>
          ) : (
            <div className="field">
              <Label.Root htmlFor={`${uid}-t-port`}>Port number</Label.Root>
              <div className="inline-field">
                <input id={`${uid}-t-port`} inputMode="numeric" value={t.port} aria-invalid={!!errors["tshark.port"]}
                  aria-describedby={errors["tshark.port"] ? `${uid}-t-port-err` : undefined}
                  onChange={(e) => set({ port: e.target.value })} style={{ maxWidth: 140 }} />
                <RadioGroup.Root className="segmented" aria-label="Protocol" value={t.proto}
                  onValueChange={(v) => set({ proto: v as TsharkChoice["proto"] })}>
                  <RadioGroup.Item value="any" className="seg"><span>TCP or UDP</span></RadioGroup.Item>
                  <RadioGroup.Item value="tcp" className="seg"><span>TCP</span></RadioGroup.Item>
                  <RadioGroup.Item value="udp" className="seg"><span>UDP</span></RadioGroup.Item>
                </RadioGroup.Root>
              </div>
              {errors["tshark.port"] && <div className="error-text" id={`${uid}-t-port-err`} role="alert">{errors["tshark.port"]}</div>}
            </div>
          )}
        </>
      ) : (
        <div className="field">
          <Label.Root htmlFor={`${uid}-t-file`}>Capture file (.pcap or .pcapng)</Label.Root>
          <input id={`${uid}-t-file`} type="file" accept=".pcap,.pcapng" aria-invalid={!!(upload.error ?? errors["tshark.upload"])}
            onChange={(e) => upload.onFile(e.target.files?.[0])} />
          {upload.error || errors["tshark.upload"]
            ? <div className="error-text" role="alert">{upload.error ?? errors["tshark.upload"]}</div>
            : <div className="hint">{upload.busy ? "Uploading…" : upload.name ? `Uploaded: ${upload.name}` : "Up to 500 MB."}</div>}
        </div>
      )}
    </div>
  );
}

/** What the RTI upload box shows: the file name behind each detected export, and what was refused. */
export interface RtiUploadState {
  names: Partial<Record<RtiArtifactId, string>>;
  busy: boolean;
  errors: string[];
}

export function RtiOptions({ uid, choices, errors, upload, onFiles, onRemove }: Omit<Props, "upload" | "onChoices"> & {
  upload: RtiUploadState;
  onFiles: (files: File[]) => void;
  onRemove: (artifact: RtiArtifactId) => void;
}) {
  const files = choices.rti.files;
  const problem = upload.errors.length ? upload.errors : errors["rti.upload"] ? [errors["rti.upload"]] : [];

  return (
    <div className="plugin-options">
      <RtiExportGuide />

      <div className="field">
        <div className="file-pick-row">
        <span className="filter-label">Upload RTI files</span>
        <div className="file-pick">
          <input id={`${uid}-r-file`} className="file-hidden" type="file" multiple accept=".xml,.ser"
            aria-invalid={problem.length > 0}
            onChange={(e) => { onFiles(Array.from(e.target.files ?? [])); e.target.value = ""; }} />
          <label htmlFor={`${uid}-r-file`} className="btn ghost">Choose files</label>
        </div>
        </div>
        <div className="hint">
          Choose the Admin Console .xml and the RTI Monitor .ser together, or one at a time. We check which is which.
          {upload.busy && " Checking…"}
        </div>

        <ul className="rti-files" aria-label="Uploaded RTI files">
          {RTI_ARTIFACTS.map((a) => (
            <li key={a.id} className={files[a.id] ? "got" : "need"}>
              <span className="rti-file-mark" aria-hidden="true">{files[a.id] ? "✓" : "○"}</span>
              <span className="rti-file-text">
                <strong>{a.label}</strong>
                <span className="muted">{files[a.id] ? upload.names[a.id] ?? "Uploaded" : a.how}</span>
              </span>
              {files[a.id] && (
                <button type="button" className="link-btn" onClick={() => onRemove(a.id)}
                        aria-label={`Remove the ${a.label}`}>Remove</button>
              )}
            </li>
          ))}
        </ul>

        {problem.length > 0 && (
          <div className="error-text" role="alert">
            {problem.map((m) => <p key={m}>{m}</p>)}
          </div>
        )}
      </div>
    </div>
  );
}

/** No settings: the export is always the whole database. */
export function PrometheusTsdbOptions() {
  return (
    <div className="plugin-options">
      <div className="hint">Always copies the whole database, which can be large. The export is not masked.</div>
    </div>
  );
}

export function CoreDumpsOptions({ uid, choices, onChoices, errors }: Omit<Props, "upload">) {
  const error = errors["core_dumps.reason"];
  return (
    <div className="plugin-options">
      <div className="field">
        <Label.Root htmlFor={`${uid}-c-reason`}>Reason</Label.Root>
        <input id={`${uid}-c-reason`} value={choices.core_dumps.reason} maxLength={CORE_DUMPS_REASON_MAX}
          placeholder="e.g. Ticket 1234: view pod restarted after a crash"
          onChange={(e) => onChoices({ ...choices, core_dumps: { reason: e.target.value } })}
          aria-invalid={!!error} aria-describedby={`${uid}-c-hint`} />
        {error && <div className="error-text" role="alert">{error}</div>}
        <div className="hint" id={`${uid}-c-hint`}>
          Core dumps are process memory and can contain patient data. The reason goes in the audit log.
          Binary dumps can't be masked, so only an unmasked export includes them.
        </div>
      </div>
    </div>
  );
}
