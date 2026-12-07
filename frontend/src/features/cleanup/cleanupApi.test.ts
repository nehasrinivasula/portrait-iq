import { describe, expect, it, vi } from "vitest";
import { ACTION_OPTIONS, actionLabel } from "../audit/auditApi";
import {
  allItems, banner, countSelection, describeSelection, hasPendingPods, deleteSnapsThenSignOut, snapWarning, groupTitle, keptCount, outcomeSummary, pendingIds, podIds,
  type CleanupItem, type CleanupStatus,
} from "./cleanupApi";

const item = (over: Partial<CleanupItem>): CleanupItem =>
  ({ id: "pod:a", kind: "pod", label: "a", detail: "", kept: false, active: false, ...over });

const status = (over: Partial<CleanupStatus> = {}): CleanupStatus => ({
  state: "pending", pods_error: null, interrupted_runs: 1, pending_count: 3,
  groups: [
    { job_id: "0123456789abcdef", status: "interrupted", items: [
      item({ id: "pod:p1" }), item({ id: "files:0123456789abcdef", kind: "files", label: "Collected files" }),
    ] },
    { job_id: "adhoc", status: null, items: [
      item({ id: "pod:kept", kept: true }), item({ id: "pod:live", active: true }), item({ id: "pod:p2" }),
    ] },
  ],
  ...over,
});

describe("choosing items", () => {
  it("lists every item across runs", () => expect(allItems(status())).toHaveLength(5));
  it("removes all deployments: every removable pod, never one in use, files left alone", () => {
    expect(podIds(status())).toEqual(["pod:p1", "pod:kept", "pod:p2"]);
  });
  it("keeps for later only what is still undecided and not in use", () => {
    expect(pendingIds(status())).toEqual(["pod:p1", "files:0123456789abcdef", "pod:p2"]);
  });
  it("counts kept items", () => expect(keptCount(status())).toBe(1));
});

describe("banner", () => {
  it("shows the final clean state", () => {
    expect(banner(status({ state: "clean", groups: [], pending_count: 0 }))).toMatchObject({ kind: "ok", title: "Environment clean" });
  });
  it("says preserved items were left on purpose", () => {
    const b = banner(status({ state: "preserved", pending_count: 0 }));
    expect(b.kind).toBe("info");
    expect(b.body).toMatch(/1 item kept for later/);
  });
  it("warns when a run is in progress, when leftovers need a choice and when the cluster was not checked", () => {
    expect(banner(status({ state: "busy" })).title).toMatch(/still running/);
    expect(banner(status()).body).toBe("3 items are still on the system.");
    expect(banner(status({ pending_count: 1 })).body).toBe("1 item is still on the system.");
    expect(banner(status({ state: "unchecked", pods_error: "No Kubernetes access." })).body).toMatch(/No Kubernetes access\. Leftover files were checked/);
  });
});

describe("confirming a removal", () => {
  it("counts pods and file sets in the chosen ids", () => {
    expect(countSelection(status(), ["pod:p1", "pod:p2", "files:0123456789abcdef", "pod:not-listed"])).toEqual({ pods: 2, files: 1 });
  });
  it("says what will be removed", () => {
    expect(describeSelection({ pods: 3, files: 1 })).toBe("3 tool pods and the collected files of 1 run");
    expect(describeSelection({ pods: 1, files: 0 })).toBe("1 tool pod");
    expect(describeSelection({ pods: 0, files: 2 })).toBe("the collected files of 2 runs");
    expect(describeSelection({ pods: 0, files: 0 })).toBe("nothing");
  });
  it("shows the keep-for-later note only when an undecided pod is listed", () => {
    expect(hasPendingPods(status())).toBe(true);
    const filesOnly = status({ groups: [{ job_id: "j", status: "interrupted", items: [item({ id: "files:j", kind: "files" })] }] });
    expect(hasPendingPods(filesOnly)).toBe(false);
  });
});

describe("labels", () => {
  it("titles each run by its short id and status", () => {
    expect(groupTitle(status().groups[0])).toBe("Run 01234567, interrupted");
    expect(groupTitle(status().groups[1])).toBe("Started outside a run");
  });
  it("summarises what a choice did", () => {
    expect(outcomeSummary([
      { id: "a", result: "removed", reason: null }, { id: "b", result: "removed", reason: null },
      { id: "c", result: "kept", reason: null }, { id: "d", result: "failed", reason: "x" },
    ])).toBe("Removed 2, Kept 1 for later, 1 could not be removed.");
    expect(outcomeSummary([])).toBe("Nothing changed.");
  });
  it("the audit page can show and filter the new actions by name", () => {
    expect(actionLabel("cleanup_choice")).toBe("Cleanup choice");
    expect(actionLabel("cleanup_item")).toBe("Cleanup item");
    expect(ACTION_OPTIONS).toContainEqual(["cleanup_choice", "Cleanup choice"]);
  });
});

describe("sign-out with CMS snaps this app built", () => {
  it("warns with the count and says the snaps would stay on the customer system", () => {
    expect(snapWarning(1).title).toBe("1 CMS log snap built by this app is still on the CMS");
    expect(snapWarning(3).title).toBe("3 CMS log snaps built by this app are still on the CMS");
    expect(snapWarning(2).body).toContain("stay on the customer system");
    expect(snapWarning(2).body).toContain("remembers their file names");
  });

  it("deletes the snaps, then signs out", async () => {
    const order: string[] = [];
    const r = await deleteSnapsThenSignOut(
      async () => { order.push("delete"); return { deleted: ["a.zip", "b.zip"], failed: [], problem: null }; },
      () => order.push("signout"));
    expect(order).toEqual(["delete", "signout"]);
    expect(r).toEqual({ signedOut: true, left: [], message: null });
  });

  it("does not sign out when a delete fails, and says which are left", async () => {
    const signOut = vi.fn();
    const r = await deleteSnapsThenSignOut(
      async () => ({ deleted: ["a.zip"], failed: ["b.zip"], problem: "The CMS snap could not be deleted." }), signOut);
    expect(signOut).not.toHaveBeenCalled();
    expect(r.signedOut).toBe(false);
    expect(r.left).toEqual(["b.zip"]);
    expect(r.message).toBe("Deleted 1; 1 could not be deleted. The CMS snap could not be deleted.");
  });

  it("does not sign out when the server cannot be reached (the error reaches the dialog)", async () => {
    const signOut = vi.fn();
    await expect(deleteSnapsThenSignOut(async () => { throw new Error("down"); }, signOut)).rejects.toThrow("down");
    expect(signOut).not.toHaveBeenCalled();
  });
});

describe("error wording", () => {
  it("says the same thing everywhere when the server cannot be reached, and what to do", async () => {
    const { UNREACHABLE, ApiError, errorText } = await import("../../api");
    expect(new ApiError(0, UNREACHABLE, "network").message).toBe(UNREACHABLE);
    expect(errorText(new ApiError(0, UNREACHABLE, "network"))).toContain("try again");
    expect(UNREACHABLE).toContain("wait a minute");
  });

  it("shows the server's own words when it answered, and a next step otherwise", async () => {
    const { ApiError, errorText } = await import("../../api");
    expect(errorText(new ApiError(404, "That run isn't here any more."))).toBe("That run isn't here any more.");
    expect(errorText(new Error("boom"))).toBe("Something went wrong. Try again.");
    expect(errorText(null, "Couldn't save. Try again.")).toBe("Couldn't save. Try again.");
  });
});
