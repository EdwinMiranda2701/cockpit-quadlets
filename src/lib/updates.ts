/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * Turns the update report (one entry per image reference) into what the pages show (per image and
 * hold state), joined with the live inventory.
 */

import { normalizeImage } from './imageref';
import type { ImageUpdate, Inventory, TagKind, Unit, UpdatesReport, VersionInfo } from './types';

export interface UpdateEntry {
    image: ImageUpdate;
    units: Unit[];
    held: boolean; // every unit in this entry has Pull=never
}

export interface Classified {
    ready: UpdateEntry[];
    held: UpdateEntry[];
    majors: UpdateEntry[];
    upToDate: UpdateEntry[];
    refreshing: UpdateEntry[]; // local image moved since the report; waiting for a fresh check
    notChecked: UpdateEntry[];
    restartPending: { unit: Unit; image: ImageUpdate }[];
}

const PENDING = new Set(["update", "rebuild", "changed", "pin-update"]);
// After a check, re-check automatically when the cached report is older than this
export const STALE_MS = 24 * 3600 * 1000;

export const isHeld = (u: Unit) => u.pull === "never";

/* The local image a ref points to now. The report's own record of it dates from the last check; images
 * pulled, tagged or removed since (by hand, e.g. the command that goes back to the previous image) only show
 * in the live inventory, which looks it up the same way. */
export function localImageId(image: ImageUpdate, inv: Inventory): string | null {
    const live = inv.imageIds;
    if (live && Object.prototype.hasOwnProperty.call(live, image.ref))
        return live[image.ref];
    return image.local?.imageId ?? null;
}

/* Refs whose local image differs from what the report saw, or that the report has never checked (a quadlet
 * added since): the report is out of date for them. Sorted, so it can serve as a key. */
export function staleRefs(report: UpdatesReport | null, inv: Inventory): string[] {
    const live = inv.imageIds;
    if (!report || !live)
        return [];
    const seen = new Map(report.images.map(i => [i.ref, i.local?.imageId ?? null]));
    return Object.keys(live)
            .filter(ref => !seen.has(ref) || seen.get(ref) !== live[ref])
            .sort();
}

export function classify(report: UpdatesReport, inv: Inventory): Classified {
    const byRel = new Map(inv.units.map(u => [u.rel, u]));
    const out: Classified = { ready: [], held: [], majors: [], upToDate: [], refreshing: [], notChecked: [], restartPending: [] };
    for (const image of report.images) {
        const imageRef = normalizeImage(image.name);
        const units = image.units.map(r => byRel.get(r))
                .filter((u): u is Unit => !!u && (!u.image || u.image === image.ref || normalizeImage(u.image) === imageRef));
        if (!units.length)
            continue; // quadlet removed or switched to another image (e.g. pin update) since the check
        const localId = localImageId(image, inv);
        // The tag's local image already changed since this report was written (e.g. just pulled): pending status is stale
        const stalePending = !!localId && !!image.local?.imageId && localId !== image.local.imageId;
        const groups = [
            { held: false, units: units.filter(u => !isHeld(u)) },
            { held: true, units: units.filter(isHeld) },
        ].filter(g => g.units.length);
        for (const g of groups) {
            const entry = { image, ...g };
            // Without a local image there is nothing running to update (e.g. a unit that never generated)
            if (image.status === "error" || image.status === "skipped" || !image.local)
                out.notChecked.push(entry);
            else if (stalePending)
                out.refreshing.push(entry);
            else if (PENDING.has(image.status))
                (g.held ? out.held : out.ready).push(entry);
            else
                out.upToDate.push(entry);
        }
        if (image.newerMajors.length && image.local && image.status !== "error" && image.status !== "skipped")
            out.majors.push({ image, units, held: units.every(isHeld) });
        // The container runs an older image than the one the tag points to locally: pulled, not restarted
        for (const u of units)
            if (localId && u.container?.imageId && u.container.imageId !== localId &&
                (!u.container.state || u.container.state === "running"))
                out.restartPending.push({ unit: u, image });
    }
    const byName = (a: UpdateEntry, b: UpdateEntry) => a.units[0].rel.localeCompare(b.units[0].rel);
    out.ready.sort(byName);
    out.held.sort(byName);
    out.majors.sort(byName);
    out.upToDate.sort(byName);
    return out;
}

export function versionSourceText(v: VersionInfo | null | undefined): string | null {
    if (!v)
        return null;
    switch (v.source) {
    case "oci-label": return "from OCI label";
    case "env": return `from env ${v.detail}`;
    case "vendor-label": return `from label ${v.detail}`;
    case "digest-tag": return "no label · matched digest to tag";
    }
    return null;
}

/* The same, as a sentence about the version the page shows */
export function versionSourceDetail(v: VersionInfo | null | undefined, tagKind?: TagKind): string | null {
    if (!v)
        return null;
    switch (v.source) {
    case "oci-label": return "Read from the image's org.opencontainers.image.version label.";
    case "env": return `Read from ${v.detail ?? "an environment variable"} in the image's environment.`;
    case "vendor-label": return `Read from the image's ${v.detail ?? "vendor"} label.`;
    case "digest-tag": {
        const why = v.rejectedLabel
            ? `The image's version label says ${v.rejectedLabel}, which is not this image's version`
            : "The image has no version label";
        // an exact tag is taken as written; a floating one is matched to the tag with the same digest
        return tagKind === "exact"
            ? `${why}, so this is the tag the unit file names.`
            : `${why}, so this is the registry tag that has the same digest as the image.`;
    }
    }
    return null;
}

// Links come from image labels (and from reports cached before updates.py checked them): only web links
export const webLink = (url: string | null | undefined): url is string => !!url && /^https?:\/\/\S/.test(url);

export const releaseLink = (image: ImageUpdate): { href: string; label: string } | null =>
    webLink(image.links.releases)
        ? { href: image.links.releases, label: "Release notes" }
        : webLink(image.links.source)
            ? { href: image.links.source, label: "Source" }
            : null;

export const shortImage = (name: string) => name.replace(/^docker\.io\/(library\/)?/, "");
