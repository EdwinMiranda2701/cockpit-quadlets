/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * What a unit mounts, one row per mount: the Volume=/Mount= entries of the unit file and its drop-ins,
 * plus the anonymous volumes the running container has that no entry asks for (an image's VOLUME).
 */

import { tildify } from './format';
import type { Inventory, Unit } from './types';

export interface MountRow {
    target: string | null; // the path inside the container
    source: string | null; // host path (shortened), volume name or the anonymous volume's short id
    kind: "bind" | "volume" | "anonymous volume" | "image" | "other" | "invalid";
    readOnly: boolean;
    declaredBy: "unit" | "dropin" | "pod" | "image";
    origin: string | null; // the drop-in or the pod that declares it
    unitFile: string | null; // a .volume unit as the source: its file name
}

const sameTarget = (a: string | null, b: string | null) => !!a && !!b && a.replace(/\/+$/, "") === b.replace(/\/+$/, "");
const base = (path: string) => path.replace(/^.*\//, "");

/* Where PodmanArgs= mounts volumes: -v [src:]dst, --volume=..., --mount ...,destination=dst */
const argTargets = (args: string[]) => {
    const tokens = args.join(" ").split(/\s+/);
    const out: string[] = [];
    tokens.forEach((t, i) => {
        const m = /^(-v|--volume|--mount)(?:=(.*))?$/.exec(t);
        const spec = m && (m[2] ?? tokens[i + 1]);
        if (!m || !spec)
            return;
        if (m[1] === "--mount") {
            const dst = /(?:^|,)(?:destination|dst|target)=([^,]+)/.exec(spec);
            if (dst)
                out.push(dst[1]);
        } else {
            const parts = spec.split(":");
            out.push(parts.length > 1 ? parts[1] : parts[0]);
        }
    });
    return out;
};

// Host time zone files are mounted everywhere and say nothing about the service
const NOISE = ["/etc/localtime", "/etc/timezone"];

const KIND: Record<string, MountRow["kind"]> = {
    bind: "bind", named: "volume", "volume-unit": "volume", anonymous: "anonymous volume", image: "image", invalid: "invalid",
};

export const mountRows = (u: Unit, inv: Pick<Inventory, "quadletDir" | "home"> & { units?: Unit[] }): MountRow[] => {
    const stackDir = inv.quadletDir + "/" + (u.stack ? u.stack + "/" : "");
    const short = (path: string) => {
        const isDir = u.files.some(f => f.path === path && f.isDir);
        return (path.startsWith(stackDir) ? path.slice(stackDir.length) : tildify(path, inv.home)) + (isDir && !path.endsWith("/") ? "/" : "");
    };
    const rows: MountRow[] = [];
    for (const m of u.mounts) {
        if (m.kind === "bind" && m.path && NOISE.includes(m.path))
            continue;
        const written = m.start >= 0 && m.end > m.start ? m.raw.slice(m.start, m.end) : null;
        rows.push({
            target: m.target || null,
            source: m.kind === "bind"
                ? (m.path ? short(m.path) : written)
                : m.kind === "volume-unit" ? (m.unit ?? m.name) : m.kind === "anonymous" ? null : m.name ?? written,
            kind: KIND[m.kind] ?? "other",
            readOnly: m.readOnly,
            declaredBy: m.originScope === "unit" ? "unit" : "dropin",
            origin: m.originScope === "unit" ? null : m.origin,
            unitFile: m.kind === "volume-unit" && m.unit ? base(m.unit) : null,
        });
    }
    const fromArgs = argTargets(u.sections.Container?.PodmanArgs ?? []);
    // The containers of a pod get the volumes its .pod file mounts
    const pod = u.pod ? inv.units?.find(p => p.type === "pod" && p.file === base(u.pod!)) : undefined;
    for (const v of u.container?.anonymousVolumes ?? []) {
        const id = v.name.slice(0, 12);
        // A destination-only Volume=/Mount= entry: the same mount, now with the volume podman made for it
        const declared = rows.find(r => r.kind === "anonymous volume" && r.source === null && sameTarget(r.target, v.destination));
        if (declared) {
            declared.source = id;
            continue;
        }
        // The unit file mounts something else there now: this volume goes with the next restart
        if (rows.some(r => sameTarget(r.target, v.destination)))
            continue;
        const inPod = pod?.mounts.some(m => sameTarget(m.target, v.destination));
        rows.push({
            target: v.destination || null,
            source: id,
            kind: "anonymous volume",
            readOnly: false,
            // PodmanArgs=-v /data is the unit file's doing; anything else comes with the image
            declaredBy: inPod ? "pod" : fromArgs.some(t => sameTarget(t, v.destination)) ? "unit" : "image",
            origin: inPod ? pod!.file : null,
            unitFile: null,
        });
    }
    return rows;
};
