/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * The plan of an image update and the request update.py executes: what will happen (pulls, pin edits,
 * restart order from Requires=, how each service is watched). Nothing here talks to the host
 * (file reads are passed in), so test/unit builds real requests with it and feeds them to update.py.
 */

import type { Change } from './edit';
import { hardDeps, restartCascade } from './graph';
import { activeInstances, isActive, isTemplate, runningServices } from './health';
import { isShortImage, normalizeImage, withTag } from './imageref';
import { batchChecks, destinationConsumers, kubeUpdateNote, pinTarget, SECTION_FOR } from './planlogic';
import type { Destination } from './planlogic';
import type { Inventory, Unit } from './types';
import { UnitText } from './unitedit';
import { localImageId, shortImage } from './updates';
import type { UpdateEntry } from './updates';

export type HealthMode = "notify" | "cmd" | "none";

export interface PlannedImage {
    entry: UpdateEntry;
    ref: string; // fully qualified name the units run
    spelling: string; // Image= as the units write it
    pull: string; // what gets pulled, spelled as the units do (short names go to podman as written); a pin: the new tag
    pin: boolean;
    newImageValue: string | null; // pin: the new Image= value
    running: Unit[]; // units of this image that run now
    blocked: string | null; // why it can't be applied from here
}

export interface UpdatePlan {
    images: PlannedImage[];
    destinations: Destination[]; // every tag the pulls move, with every unit that runs it
    blockers: string[]; // why the batch can't run as a whole
    notes: string[]; // worth knowing, never blocking: a container that doesn't run its tag's current image
    kube: string | null; // .kube units exist: their pods aren't restarted
    affected: Unit[]; // running units that restart, in start order
    cascadeOnly: Unit[]; // restart only because they require an updated unit
    chains: Unit[][]; // for display: a unit and what restarts with it
    health: Map<Unit, HealthMode>;
}

const usesImage = (u: Unit, ref: string) => !!u.image && !/\.(image|build)$/.test(u.image) && normalizeImage(u.image) === ref;

export function healthMode(u: Unit): HealthMode {
    if (u.sections.Container?.Notify?.includes("healthy"))
        return "notify";
    return u.healthCmd ? "cmd" : "none";
}

export function blockedReason(e: UpdateEntry, inv: Inventory): string | null {
    if (e.held)
        return "Held by Pull=never";
    if (!e.image.local)
        return "The image isn't pulled on this host";
    if (e.image.status === "pin-update" && !e.image.availableTag)
        return "No newer tag known";
    if (/@/.test(e.image.ref))
        return "Pinned by digest: there is no tag to pull";
    if (e.image.status === "pin-update")
        for (const u of e.units) {
            const t = pinTarget(u);
            if ("refuse" in t)
                return t.refuse;
        }
    // The pull moves a tag for every unit that uses it, however it is spelled (short name or docker.io/...).
    // A pin pulls its new tag, which another unit may already run.
    const pulled = normalizeImage(e.image.status === "pin-update" ? withTag(e.image.name, e.image.availableTag!) : e.image.name);
    const heldSharer = inv.units.find(u => u.pull === "never" && usesImage(u, pulled));
    if (heldSharer)
        return e.image.status === "pin-update"
            ? `${heldSharer.name} is held at ${shortImage(pulled)}; pulling that tag would move its image`
            : `${heldSharer.name} uses the same image and is held; pulling would move it too`;
    return null;
}

/* One entry per image: the report has one per spelling (postgres:16 and docker.io/library/postgres:16 are
 * the same tag), and update.py must see each tag once */
export function mergeEntries(entries: UpdateEntry[]): UpdateEntry[] {
    const out: UpdateEntry[] = [];
    for (const e of entries) {
        const same = out.findIndex(o => normalizeImage(o.image.name) === normalizeImage(e.image.name));
        if (same < 0)
            out.push(e);
        else
            out[same] = { ...out[same], units: [...new Set([...out[same].units, ...e.units])], held: out[same].held && e.held };
    }
    return out;
}

export function planImage(e: UpdateEntry, inv: Inventory): PlannedImage {
    const isPin = e.image.status === "pin-update";
    const ref = normalizeImage(e.image.name);
    // Only qualify short-name units we can safely rewrite (drop-in/multiline Image= falls back to pull-only on floating updates)
    const canQualifyUnit = (u: Unit) => !!u.image && isShortImage(u.image) && (isPin || !("refuse" in pinTarget(u)));
    const qualify = e.units.some(canQualifyUnit);
    const pin = isPin || qualify;
    const rels = new Set(e.units.map(u => u.rel));
    const pull = isPin
        ? withTag(qualify ? ref : e.image.ref, e.image.availableTag ?? "")
        : (qualify ? ref : e.image.ref);
    // Every unit that runs a tag the pull moves restarts and is checked: for a floating tag, every unit
    // that runs it (also one added since the last update check); for a pin, its own units and every unit
    // that already runs the new tag (its tag moves too).
    const dest = normalizeImage(pull);
    const consumers = new Set(destinationConsumers(dest, inv).map(c => c.unit));
    if (!isPin)
        destinationConsumers(ref, inv).forEach(c => consumers.add(c.unit));
    return {
        entry: e,
        ref,
        spelling: e.image.ref,
        pull,
        pin,
        newImageValue: pin ? pull : null,
        // F3: each one's expected image afterwards comes from its own Image= (update.py), never from this entry
        running: inv.units.filter(u => (rels.has(u.rel) || consumers.has(u.path) || (!isPin && usesImage(u, ref))) && isActive(u)),
        blocked: blockedReason(e, inv),
    };
}

/* The batch's destinations: each tag a pull moves (a floating tag, a pin's new tag), with its consumers */
export function batchDestinations(images: PlannedImage[], inv: Inventory): Destination[] {
    const out = new Map<string, Destination>();
    const add = (tag: string, pull: string) => {
        if (!out.has(tag))
            out.set(tag, { tag, pull, consumers: destinationConsumers(tag, inv) });
    };
    for (const im of images) {
        add(normalizeImage(im.pull), im.pull);
        if (!im.pin)
            add(im.ref, im.spelling);
    }
    return [...out.values()];
}

export function planUpdate(images: PlannedImage[], inv: Inventory): UpdatePlan {
    const destinations = batchDestinations(images, inv);
    const localIds = new Map(images.map(im => [im.ref, localImageId(im.entry.image, inv)]));
    const { blockers, notes } = images.length ? batchChecks(destinations, inv, localIds) : { blockers: [], notes: [] };
    const updated = new Set(images.flatMap(i => i.running));
    const all = new Set<Unit>(updated);
    for (const im of images)
        for (const u of im.running)
            for (const c of [u, ...restartCascade(inv, u)])
                if (c === u || isActive(c))
                    all.add(c);
    // Start order across stacks: a unit after every affected unit it requires
    const byService = new Map([...all].map(u => [u.service, u]));
    const level = new Map<Unit, number>();
    const levelOf = (u: Unit, seen = new Set<Unit>()): number => {
        if (level.has(u))
            return level.get(u)!;
        if (seen.has(u))
            return 0;
        seen.add(u);
        const deps = hardDeps(u).map(s => byService.get(s))
                .filter((d): d is Unit => !!d);
        const l = deps.length ? 1 + Math.max(...deps.map(d => levelOf(d, seen))) : 0;
        level.set(u, l);
        return l;
    };
    const affected = [...all].sort((a, b) => levelOf(a) - levelOf(b) || a.name.localeCompare(b.name));
    const placed = new Set<Unit>();
    const chains: Unit[][] = [];
    for (const u of affected) {
        if (placed.has(u))
            continue;
        const chain = [u, ...restartCascade(inv, u).filter(c => all.has(c) && !placed.has(c))
                .sort((a, b) => levelOf(a) - levelOf(b))];
        chain.forEach(c => placed.add(c));
        chains.push(chain);
    }
    return {
        images,
        destinations,
        blockers,
        notes,
        kube: kubeUpdateNote(inv),
        affected,
        cascadeOnly: affected.filter(u => !updated.has(u)),
        chains,
        health: new Map(affected.map(u => [u, healthMode(u)])),
    };
}

/* Exact pins and short-name qualifications: the unit file's winning Image= rewritten line-wise, applied by
 * update.py through edit.py's apply after the pulls and before the restart; edit.py checks the generator's
 * result (op pin) */
export async function pinChange(images: PlannedImage[], readFile: (path: string) => Promise<string | null>): Promise<Change | null> {
    const files: Change["files"] = [];
    const units: string[] = [];
    const values: Record<string, string> = {};
    for (const im of images.filter(i => i.pin && i.newImageValue)) {
        const isPin = im.entry.image.status === "pin-update";
        for (const u of im.entry.units) {
            if (!isPin && (!u.image || !isShortImage(u.image) || "refuse" in pinTarget(u)))
                continue;
            const t = pinTarget(u);
            if ("refuse" in t)
                throw new Error(t.refuse);
            const done = files.find(f => f.path === t.file);
            const original = done ? done.original! : await readFile(t.file);
            if (original === null)
                throw new Error(`${t.file} does not exist`);
            const text = new UnitText(done ? done.content! : original);
            let value: string | null = null;
            const entries = text.find(SECTION_FOR[u.type], "Image");
            const e = entries[entries.length - 1];
            if (e && (e.value === im.spelling || normalizeImage(e.value) === im.ref)) {
                value = isPin
                    ? withTag(isShortImage(e.value) ? im.ref : e.value, im.entry.image.availableTag!)
                    : im.ref;
                text.setValue(e, value);
            }
            if (!value)
                throw new Error(`${t.file} changed since the update check; check again`);
            if (done)
                done.content = text.toString();
            else
                files.push({ path: t.file, original, content: text.toString() });
            units.push(u.path);
            values[u.path] = value;
        }
    }
    return files.length ? { label: "pin-update", files, op: { kind: "pin", units, images: values } } : null;
}

export interface UpdateOptions { watchSeconds: number; pinChange: Change | null }

/* The request update.py executes, exactly as the review planned it; a template's services are its active
 * instances (F9). */
export function updateRequest(plan: UpdatePlan, opts: UpdateOptions) {
    // Exactly the Image= change that was reviewed and validated: its "original" texts make apply refuse if a
    // file changed since. Never re-read the files here.
    if (plan.images.some(i => i.pin) !== !!opts.pinChange)
        throw new Error("The Image= change of the pinned units wasn't reviewed");
    if (plan.blockers.length)
        throw new Error(plan.blockers.join("; "));
    const services = (units: Unit[]) => [...new Set(units.flatMap(runningServices))];
    return {
        images: plan.images.map(im => ({
            ref: im.ref,
            spelling: im.spelling,
            pull: im.pull,
            pin: im.pin,
            services: services(im.running),
            files: im.pin ? im.entry.units.map(u => u.path) : [],
        })),
        tags: plan.destinations.map(d => ({
            tag: d.tag,
            pull: d.pull,
            consumers: d.consumers.map(c => ({ unit: c.unit, service: c.service })),
        })),
        pinChange: opts.pinChange,
        restart: services(plan.affected),
        watch: plan.affected.flatMap(u => isTemplate(u)
            ? activeInstances(u).map(i => ({ service: i.service, container: i.container }))
            : [{ service: u.service, container: u.container?.name ?? u.containerName ?? `systemd-${u.name}` }]),
        watchSeconds: opts.watchSeconds,
        healthTimeout: 300,
        concurrency: 2,
    };
}
