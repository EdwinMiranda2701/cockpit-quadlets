/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * Decisions behind the plans that don't need Cockpit, so node --test can check them (test/unit):
 *  - holdTarget / unholdTarget / pinTarget: the unit file line hold, unhold and pin edit, or why they refuse
 *  - stopSet: everything systemd stops along with some services (live dependencies)
 *  - destinationConsumers / batchChecks: an update run's destinations, the units that consume them, and what
 *    blocks the run or is only worth a note
 *  - kubeBlock / kubeUpdateNote: what is refused while .kube units exist (their YAML is never read), and
 *    what updates can't do for them
 * Only types are imported; the inventory comes from helper.py, which resolves drop-ins the way podman does.
 */

import type { Inventory, KeyOrigin, Unit } from './types';

export const SECTION_FOR: Record<string, string> = {
    container: "Container",
    pod: "Pod",
    network: "Network",
    volume: "Volume",
    kube: "Kube",
    image: "Image",
    build: "Build",
    artifact: "Artifact",
};

const ACTIVE = ["active", "activating", "reloading", "refreshing"];
export const unitActive = (u: Unit) => ACTIVE.includes(u.systemd?.ActiveState ?? "");

/* Units whose own reading of the configuration can't be trusted for automated changes: a shadowed copy
 * (podman runs another file of that name), podman reads them differently (cross-check), or an applicable
 * drop-in can't be read (podman skips it; we can't know what it would have said) */
export function untrusted(u: Unit): string | null {
    if (u.state === "shadowed")
        return `${u.file} isn't used: ${u.shadowedBy ?? "a file with the same name"} comes first in podman's search order`;
    if (u.crossCheck === "mismatch")
        return `podman reads ${u.path.replace(/^.*\//, "")} differently than this page does`;
    if (u.dropinErrors.length)
        return `${u.dropinErrors[0].path} can't be read (${u.dropinErrors[0].message})`;
    return null;
}

/* ---------- Kube units ---------- */

/* The plugin never reads a .kube unit's YAML, so where it could matter it refuses: removing volumes and
 * images. Same text as quadlet.py kube_refusal. */
export const KUBE_BLOCKED = ["removing volumes and images"] as const;

export function kubeBlock(inv: Inventory, thing: string): string | null {
    const files = inv.kubeUnits ?? [];
    if (!files.length)
        return null;
    const shown = files.map(f => f.startsWith(inv.quadletDir + "/") ? f.slice(inv.quadletDir.length + 1) : f);
    return `Kube units are present (${shown.join(", ")}). Their YAML isn't inspected, so ${thing} can't be proven safe.`;
}

/* Image updates go ahead, but can't know which pods run the pulled images. Same text as update.py
 * kube_update_note. */
export function kubeUpdateNote(inv: Inventory): string | null {
    const files = inv.kubeUnits ?? [];
    if (!files.length)
        return null;
    const shown = files.map(f => f.startsWith(inv.quadletDir + "/") ? f.slice(inv.quadletDir.length + 1) : f);
    return `Kube units are present (${shown.join(", ")}). Their YAML isn't inspected, so a pod using one of these images isn't restarted; restart it yourself.`;
}

/* ---------- stop sets (H7) ---------- */

/* Everything that stops when these services stop: systemd's live dependencies (RequiredBy, RequisiteOf,
 * BoundBy, ConsistsOf, PropagatesStopTo) plus the generator's Requires=/BindsTo=/PartOf= for units not
 * loaded yet. Only active ones are returned, the given services first. */
export function stopSet(inv: Inventory, services: string[]): { stop: string[]; external: string[] } {
    const byService = new Map(inv.units.map(u => [u.service, u]));
    const generatorEdges = (s: string) => {
        const u = byService.get(s);
        if (!u)
            return [];
        return inv.units.filter(o => o.deps && o !== u &&
            [...o.deps.requires, ...o.deps.bindsTo, ...o.deps.partOf].includes(u.service)).map(o => o.service);
    };
    const seen = new Set(services);
    const queue = [...services];
    while (queue.length) {
        const s = queue.shift()!;
        for (const d of [...inv.stopEdges[s] ?? [], ...generatorEdges(s)])
            if (!seen.has(d)) {
                seen.add(d);
                queue.push(d);
            }
    }
    const active = (s: string) => {
        const u = byService.get(s);
        return u ? unitActive(u) : ACTIVE.includes(inv.externalUnits[s] ?? "");
    };
    const stop = [...seen].filter(active);
    return {
        stop: [...services.filter(s => stop.includes(s)), ...stop.filter(s => !services.includes(s)).sort()],
        external: stop.filter(s => !byService.has(s)).sort(),
    };
}

/* ---------- hold / unhold / pin (H4, T3) ---------- */

/* Hold, unhold and pin only ever edit the unit file itself. When the setting they change (Pull=, Image=)
 * comes from a drop-in, any drop-in (own, prefix, type or template), they refuse: the drop-in is changed by
 * hand. edit.py refuses the same (op_scope_problems) and checks the result in the generator's output. */

export type HoldTarget =
    | { kind: "edit"; file: string; from: string } // set the winning Pull= line of the unit file to never
    | { kind: "insert"; file: string } // no Pull= anywhere: add one to the unit file
    | { kind: "refuse"; reason: string };

const lastOf = (o: KeyOrigin[]) => o.length ? o[o.length - 1] : null;
// Drop-ins are merged after the unit file: if any of them sets the key, the effective value is a drop-in's
const fromDropin = (o: KeyOrigin[]) => [...o].reverse().find(x => x.scope !== "unit") ?? null;

function unitFileOnly(u: Unit, key: "Pull" | "Image"): string | null {
    const bad = untrusted(u);
    if (bad)
        return bad;
    const d = fromDropin(u.origins[key]);
    if (d)
        return `${key}= of ${u.file} is set in the drop-in ${d.origin}; this page only edits the unit file, so change it there by hand`;
    if (!u.writable)
        return `${u.file} can't be written by this page`;
    return null;
}

export function holdTarget(u: Unit): HoldTarget {
    const bad = unitFileOnly(u, "Pull");
    if (bad)
        return { kind: "refuse", reason: bad };
    const win = lastOf(u.origins.Pull);
    if (!win)
        return { kind: "insert", file: u.path };
    if (win.continued)
        return { kind: "refuse", reason: `Pull= in ${u.file} is continued over several lines` };
    return { kind: "edit", file: u.path, from: win.value };
}

/* Remove Pull=never from the unit file. Refused when a drop-in sets Pull= at all (it would decide). */
export function unholdTarget(u: Unit): { file: string } | { refuse: string } {
    const bad = unitFileOnly(u, "Pull");
    return bad ? { refuse: bad } : { file: u.path };
}

/* The unit file's Image= line a pin rewrites */
export function pinTarget(u: Unit): { file: string; value: string } | { refuse: string } {
    const bad = unitFileOnly(u, "Image");
    if (bad)
        return { refuse: bad };
    const win = lastOf(u.origins.Image);
    if (!win)
        return { refuse: `${u.file} has no Image=` };
    if (win.continued)
        return { refuse: `Image= in ${u.file} is continued over several lines; change it by hand` };
    return { file: u.path, value: win.value };
}

/* ---------- updates ---------- */

/* Fully qualified the way short-name resolution usually ends up (docker.io), as refs.py normalize_image */
export function normalizeRef(name: string): string {
    let n = name.split("@")[0];
    const first = n.split("/")[0];
    if (!n.includes("/") || !(first.includes(".") || first.includes(":") || first === "localhost"))
        n = "docker.io/" + n;
    if (n.startsWith("docker.io/") && n.split("/").length === 2)
        n = "docker.io/library/" + n.slice("docker.io/".length);
    if (!n.slice(n.lastIndexOf("/") + 1).includes(":"))
        n += ":latest";
    return n;
}

export interface Consumer { unit: string; service: string; active: boolean }
export interface Destination { tag: string; pull: string; consumers: Consumer[] }

/* What a unit runs, normalized: its effective Image=, also through a .image/.build unit */
export function unitImage(u: Unit, inv: Inventory): string | null {
    if (!u.image)
        return null;
    if (/\.(image|build)$/.test(u.image)) {
        const via = inv.units.find(o => o.file === u.image && (o.type === "image" || o.type === "build"));
        return via?.image ? normalizeRef(via.image) : null;
    }
    return normalizeRef(u.image);
}

/* Every unit that runs a destination tag: enabled units whose effective image is it. A pull moves the tag for
 * all of them, so they are all part of the batch; update.py computes the same from the generator's output
 * and refuses when the request misses one. (.kube units aren't read, see kubeUpdateNote.) */
export function destinationConsumers(tag: string, inv: Inventory): Consumer[] {
    const out: Consumer[] = [];
    for (const u of inv.units) {
        if (u.state !== "enabled" || !["container", "pod", "volume"].includes(u.type))
            continue;
        if (unitImage(u, inv) === tag)
            out.push({ unit: u.path, service: u.service, active: unitActive(u) });
    }
    return out;
}

/* Before asking the host: why an update batch can't run (a held consumer, a consumer podman reads differently),
 * and notes that don't block it (a running container that doesn't run its tag's current image) */
export function batchChecks(dests: Destination[], inv: Inventory, localIds: Map<string, string | null>): { blockers: string[]; notes: string[] } {
    const out: string[] = [];
    const notes: string[] = [];
    for (const d of dests)
        for (const c of d.consumers) {
            const u = inv.units.find(u => u.path === c.unit);
            if (!u)
                continue;
            if (u.pull === "never")
                out.push(`${u.name} runs ${d.tag} and is held (Pull=never)`);
            const bad = untrusted(u);
            if (bad)
                out.push(`${u.name}: ${bad}`);
            const local = localIds.get(d.tag);
            if (c.active && local && u.container?.imageId && !local.startsWith(u.container.imageId) && !u.container.imageId.startsWith(local))
                notes.push(`${u.name} runs ${u.container.imageId.slice(0, 12)}, not ${d.tag}'s current image (${local.slice(0, 12)}): it was pulled but not restarted, or it already runs a newer image than its tag. The restart switches it to what the tag points to after the pull.`);
        }
    return { blockers: [...new Set(out)], notes: [...new Set(notes)] };
}
