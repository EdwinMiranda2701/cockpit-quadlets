/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * View model: the inventory regrouped the way the pages show it. A stack is a directory under the quadlet
 * dir; its services are the units that run something (container, pod, kube), and networks, volumes and
 * images are resources the services use.
 */

import { healthOf } from './backend';
import { checkGroups, countChecks, countSuggestions } from './checks';
import type { CheckGroup } from './checks';
import { hardDeps } from './graph';
import { KUBE_BLOCKED } from './planlogic';
import type { Health, ImageUpdate, Inventory, OtherFile, Unit, UpdatesReport } from './types';
import { classify } from './updates';
import type { Classified } from './updates';

export const SERVICE_TYPES = ["container", "pod", "kube"];
export const isService = (u: Unit) => SERVICE_TYPES.includes(u.type);

/* ---------- routes ---------- */

const TOP = "~top"; // route key for units directly in the quadlet dir
export const stackKey = (stack: string) => stack || TOP;
export const stackFromKey = (key: string) => key === TOP ? "" : key;
export const stackLabel = (stack: string) => stack || "Top level";
export const stackHref = (stack: string) => ["stack", stackKey(stack)];
export const unitHref = (u: Unit) => ["stack", stackKey(u.stack), u.file];

/* A PublishPort= value the way pages show it: "8080 → 80/tcp", with any host address left out */
export const portText = (p: string) => p.replace(/^(?:[\d.]+:|\[[^\]]+\]:)?(\d+):/, "$1 → ");

/* ---------- stacks ---------- */

export type StackStatus = "running" | "partial" | "starting" | "failed" | "not-generated" | "stopped" | "disabled" | "empty";

export interface UnitUpdate { image: ImageUpdate; held: boolean; pending: boolean; stale?: boolean }

export interface Stack {
    name: string;
    units: Unit[];
    services: Unit[];
    resources: Unit[];
    disabled: OtherFile[]; // *.disabled and /dev/null-masked unit files
    files: OtherFile[]; // loose env/config/backup files in the stack dir
    dataDirs: string[]; // relative to the stack dir
    status: StackStatus;
    running: number;
    checks: CheckGroup[]; // grouped as the stack page lists them
    warnings: number; // check groups that are warnings or errors (what the stack page's Checks badge says)
    suggestions: number; // check groups that are only suggestions (info)
    updates: Unit[]; // units with a pending, not held update
    restartPending: Unit[]; // running units whose tag already points to a newer local image
}

const relTo = (inv: Inventory, p: string) => p.startsWith(inv.quadletDir + "/") ? p.slice(inv.quadletDir.length + 1) : p;
const stackOf = (rel: string) => rel.includes("/") ? rel.split("/")[0] : "";

function stackStatus(services: Unit[], units: Unit[], disabled: number): [StackStatus, number] {
    const health = services.map(healthOf);
    const running = health.filter(h => h === "running").length;
    if (units.some(u => healthOf(u) === "not-generated"))
        return ["not-generated", running];
    if (health.includes("failed"))
        return ["failed", running];
    if (health.includes("starting"))
        return ["starting", running];
    if (!services.length)
        return [units.length ? "running" : disabled ? "disabled" : "empty", running];
    if (running === services.length)
        return ["running", running];
    return [running ? "partial" : "stopped", running];
}

export function updateIndex(report: UpdatesReport | null, inv: Inventory): [Map<string, UnitUpdate>, Classified | null] {
    const map = new Map<string, UnitUpdate>();
    if (!report)
        return [map, null];
    const c = classify(report, inv);
    for (const [list, pending, stale] of [
        [c.ready, true, false],
        [c.held, true, false],
        [c.upToDate, false, false],
        [c.refreshing, false, true],
        [c.notChecked, false, false],
    ] as const)
        for (const e of list)
            for (const u of e.units)
                map.set(u.rel, { image: e.image, held: e.held, pending, ...stale && { stale: true } });
    return [map, c];
}

// Stacks that run nothing go last; the top-level pseudo stack after the named ones
const rankOf = (s: { name: string; status: StackStatus }) =>
    (s.status === "disabled" || s.status === "empty" ? 2 : 0) + (s.name === "" ? 1 : 0);

export function buildStacks(inv: Inventory, updates: Map<string, UnitUpdate>, restartPending?: Set<string>): Stack[] {
    const names = new Set(inv.units.map(u => u.stack));
    for (const o of inv.otherFiles)
        if (o.kind === "disabled" || o.kind === "masked")
            names.add(stackOf(relTo(inv, o.path)));
    return [...names].map(name => {
        const units = inv.units.filter(u => u.stack === name);
        const services = units.filter(isService);
        const others = inv.otherFiles.filter(o => stackOf(relTo(inv, o.path)) === name);
        const disabled = others.filter(o => o.kind === "disabled" || o.kind === "masked");
        const [status, running] = stackStatus(services, units, disabled.length);
        const checks = checkGroups(units);
        return {
            name,
            units,
            services,
            resources: units.filter(u => !isService(u)),
            disabled,
            files: others.filter(o => !disabled.includes(o)),
            dataDirs: inv.dataDirs.map(d => relTo(inv, d)).filter(d => stackOf(d) === name && name)
                    .map(d => d.slice(name.length + 1)),
            status,
            running,
            checks,
            warnings: countChecks(checks),
            suggestions: countSuggestions(checks),
            updates: units.filter(u => { const up = updates.get(u.rel); return up?.pending && !up.held }),
            restartPending: restartPending ? services.filter(u => restartPending.has(u.rel)) : [],
        };
    }).sort((a, b) => rankOf(a) - rankOf(b) || a.name.localeCompare(b.name));
}

/* How deep each unit sits in start order: 0 needs none of the others, 1 needs a 0, and so on. Only
 * dependencies among the given units count. */
export function startLevels(units: Unit[]): Map<Unit, number> {
    const byService = new Map(units.map(u => [u.service, u]));
    const level = new Map<Unit, number>();
    const visiting = new Set<Unit>();
    const levelOf = (u: Unit): number => {
        if (level.has(u))
            return level.get(u)!;
        if (visiting.has(u))
            return 0;
        visiting.add(u);
        const deps = hardDeps(u).map(s => byService.get(s))
                .filter((d): d is Unit => !!d);
        const l = deps.length ? 1 + Math.max(...deps.map(levelOf)) : 0;
        visiting.delete(u);
        level.set(u, l);
        return l;
    };
    units.forEach(levelOf);
    return level;
}

/* Units in start order: a unit comes after everything it requires (within the same stack). */
export function startOrder(units: Unit[]): Unit[] {
    const level = startLevels(units);
    return [...units].sort((a, b) => level.get(a)! - level.get(b)! ||
        Number(isService(a)) - Number(isService(b)) || a.name.localeCompare(b.name));
}

/* ---------- how the stack list groups its rows ---------- */

export type StackGroup = "down" | "running" | "stopped";

// down: something failed or isn't generated; stopped: nothing runs (stopped by hand, disabled or empty)
export const stackGroup = (s: Stack): StackGroup =>
    s.status === "failed" || s.status === "not-generated"
        ? "down"
        : s.status === "stopped" || s.status === "disabled" || s.status === "empty" ? "stopped" : "running";

/* ---------- host notices: what belongs to no single stack ---------- */

export interface HostNotice {
    key: string;
    severity: "danger" | "warning" | "info";
    title: string;
    detail: string | null;
    units: Unit[]; // listed as links
    reload?: boolean; // offers "Review and reload"
    kind?: "unreadable-dir"; // a data directory owned by another uid that the scan skipped
    path?: string; // for unreadable-dir: the directory, shortened to ~
}

// helper.py words a skipped directory as "<dir> (owned by uid N) can't be read"
const UNREADABLE_DIR = /^(.+) \(owned by uid \d+\) can't be read$/;

export function hostNotices(inv: Inventory): HostNotice[] {
    const items: HostNotice[] = [];
    if (inv.generator.failure)
        items.push({ key: "generator", severity: "danger", title: "The quadlet generator could not be run", detail: inv.generator.failure, units: [] });
    if (inv.provisional)
        items.push({
            key: "provisional",
            severity: "warning",
            title: "The systemd user manager's environment couldn't be read",
            detail: "Quadlet directories are shown as Cockpit's session sees them; changes are disabled until it can be read.",
            units: [],
        });
    const live = inv.live;
    const pendingCount = live.pendingUnloads.length + live.pendingSwitches.length + live.pendingExternal.length;
    if (pendingCount)
        items.push({
            key: "live",
            severity: live.pendingUnloads.length || live.pendingSwitches.length ? "warning" : "info",
            title: "Changed outside Cockpit, not yet loaded",
            detail: [
                ...live.pendingUnloads.map(p => `${p.service} ${p.consequence} (${p.source}: ${p.cause})`),
                ...live.pendingSwitches.map(p => `${p.service} ${p.consequence}`),
                ...live.pendingExternal.length ? [`${live.pendingExternal.map(p => p.service).join(", ")}: changed files the next reload loads`] : [],
            ].join(" · "),
            units: [],
            reload: true,
        });
    else if (live.error)
        items.push({ key: "live", severity: "warning", title: "The systemd user manager's loaded state is unknown", detail: live.error, units: [] });
    const kubeFiles = inv.kubeUnits ?? [];
    if (kubeFiles.length)
        items.push({
            key: "kube",
            severity: "info",
            title: `Kube ${kubeFiles.length === 1 ? "unit" : "units"} present: ${kubeFiles.map(f => f.startsWith(inv.quadletDir + "/") ? f.slice(inv.quadletDir.length + 1) : f).join(", ")}`,
            detail: `Their YAML isn't inspected, so these are disabled while any .kube unit exists: ${KUBE_BLOCKED.join(", ")}. Image updates don't restart their pods. Everything else (editing, start/stop, disable, secrets) works.`,
            units: [],
        });
    for (const n of inv.scanNotes) {
        const dir = UNREADABLE_DIR.exec(n)?.[1];
        items.push({
            key: "note:" + n,
            severity: "info",
            title: n,
            detail: null,
            units: [],
            ...dir && { kind: "unreadable-dir" as const, path: dir.startsWith(inv.home + "/") ? "~" + dir.slice(inv.home.length) : dir },
        });
    }
    for (const d of inv.dropins.filter(d => d.parseError))
        items.push({
            key: "dropin:" + d.path,
            severity: "warning",
            title: `Drop-in ${d.path.replace(inv.quadletDir + "/", "")} can't be read`,
            detail: `${d.parseError}. Podman skips it; automated changes to ${d.appliesTo.length ? d.appliesTo.map(p => p.replace(/^.*\//, "")).join(", ") : "the units it would apply to"} are disabled.`,
            units: [],
        });
    const mismatch = inv.units.filter(u => u.crossCheck === "mismatch");
    if (mismatch.length)
        items.push({
            key: "mismatch",
            severity: "warning",
            title: "Podman reads these units differently than this page does",
            detail: "Automated changes (hold, pin, updates) are disabled for them; editing the file still works.",
            units: mismatch,
        });
    const rank = { danger: 0, warning: 1, info: 2 };
    return items.sort((a, b) => rank[a.severity] - rank[b.severity]);
}

export const healthColor = (h: Health): "green" | "red" | "orange" | "grey" | "blue" => ({
    running: "green" as const,
    exited: "grey" as const,
    starting: "orange" as const,
    failed: "red" as const,
    stopped: "grey" as const,
    "not-generated": "red" as const,
    masked: "orange" as const,
    unknown: "grey" as const,
}[h]);
