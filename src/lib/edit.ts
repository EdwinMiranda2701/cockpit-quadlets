/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * Changes to the host's files, as one reviewable unit: computed here (line-wise, see unitedit.ts),
 * validated and applied by edit.py. See edit.py for the order of operations and what is undone on failure.
 */

import editSource from './edit.py';
import { spawnScript } from './pyrun';
import quadletSource from './quadlet.py';
import refsSource from './refs.py';

export interface FileChange {
    path: string;
    original: string | null; // null: a new file
    content: string | null; // null: remove (a backup keeps it)
}

export interface Change {
    label: string; // backup label, [a-z0-9-]
    files: FileChange[];
    renames?: { from: string; to: string }[]; // only x.container <-> x.container.disabled (disable, enable)
    chmods?: { path: string; mode: string; oldMode?: string | undefined }[];
    unlinks?: string[];
    secrets?: { name: string; value: string; from?: string }[]; // from: what it replaces, for the review
    stop?: string[];
    restart?: string[];
    start?: string[];
    // results the change must have, checked against the generator's output (edit.py adds the ones of op)
    expect?: { unit: string; key: string; value?: string; notValue?: string }[];
    op?: { kind: "hold" | "unhold" | "pin"; units: string[]; images?: Record<string, string> };
    fingerprint?: string; // from validation: apply refuses when the quadlet files changed since
    ack?: { unloads: string[]; switches: string[] }; // what a reload does beyond the change, acknowledged
}

export interface Problem { file: string | null; message: string }

export interface Pending {
    service: string;
    consequence: string;
    active?: boolean; source?: string; cause?: string; // unloads
    from?: string; to?: string; // switches
}

export interface Validation {
    ok: boolean;
    errors: Problem[]; // problems this change introduces: block applying
    existing: Problem[]; // problems the tree already has (with what they cost)
    notes: string[]; // directories podman reports but can't use either (another UID's app data, a broken link)
    fixed: Problem[]; // generator errors the change removes
    warnings: string[];
    notGenerated: string[]; // touched unit files the generator turns into nothing
    services: Record<string, string>; // touched unit path (also through a drop-in it writes) -> its service
    generated: string[]; // every service the tree generates after the change
    restored: { service: string; source: string; active: boolean }[]; // generated again thanks to the change
    viaDropins: string[]; // services whose generated unit changes through a drop-in the change writes
    // the live manager: what the reload does beyond before -> after
    pendingUnloads: Pending[]; // loaded services neither tree generates (broken or removed outside Cockpit)
    pendingSwitches: Pending[]; // services that will run from another file
    pendingExternal: { service: string; source: string }[]; // changes made outside Cockpit, loaded along
    fingerprint: string;
}

export interface ApplyResult {
    backups: string[];
    written: string[];
    restarted: string[];
    started: string[];
    restartError: { message: string; detail: string | null } | null;
}

export class EditError extends Error {
    detail: string | null;
    constructor(message: string, detail: string | null) {
        super(message);
        this.detail = detail;
    }
}

export type Line = { progress?: string; result?: unknown; error?: string; detail?: string | null; [k: string]: unknown };

/* Run a helper that reads one JSON request on stdin and prints JSON lines (see edit.py) */
export function runHelper<T>(script: string | string[], req: object, onLine?: (line: Line) => void): Promise<T> {
    let buffer = "";
    let final: Line | null = null;
    const handle = (line: string) => {
        if (!line.trim())
            return;
        const msg = JSON.parse(line) as Line;
        if (msg.result !== undefined || msg.error !== undefined)
            final = msg;
        else
            onLine?.(msg);
    };
    const proc = spawnScript(typeof script === "string" ? [script] : script, JSON.stringify(req));
    proc.stream(data => {
        buffer += data;
        const lines = buffer.split("\n");
        buffer = lines.pop() ?? "";
        lines.forEach(handle);
    });
    // A real Promise: cockpit's spawn promise doesn't turn an exception thrown in its then() callback into a
    // rejection, so a helper's {"error"} line would surface as an uncaught page error and the caller would
    // wait forever
    return new Promise<T>((resolve, reject) => {
        proc.then(() => {
            try {
                handle(buffer);
                const msg = final as Line | null;
                if (!msg)
                    throw new EditError("The editor helper printed nothing", null);
                if (msg.error !== undefined)
                    throw new EditError(msg.error, msg.detail ?? null);
                resolve(msg.result as T);
            } catch (e) {
                reject(e);
            }
        }, reject);
    });
}

// edit.py runs with quadlet.py and refs.py in front of it (scan, quadlet_references, normalize_image)
export const editProgram = [quadletSource, refsSource, editSource];
export const validateChange = (change: Change) => runHelper<Validation>(editProgram, { op: "validate", change });
export const applyChange = (change: Change, onProgress?: (text: string) => void) =>
    runHelper<ApplyResult>(editProgram, { op: "apply", change }, l => { if (l.progress !== undefined) onProgress?.(l.progress); });

export interface CleanupItem { kind: "container" | "volume" | "network" | "image"; name: string; names?: string[]; label: string; force?: boolean;
    key?: string /* echoed back in removedKeys when removed */ }
export interface CleanupResult { removed: string[]; removedKeys?: string[]; failed: { label: string; message: string }[]; notes: string[] }
/* Removes unmanaged podman objects under the host lock, after checking again that no quadlet file and no
 * container uses each one */
export const cleanupObjects = (items: CleanupItem[], onProgress?: (text: string) => void) =>
    runHelper<CleanupResult>(editProgram, { op: "cleanup", items }, l => { if (l.progress !== undefined) onProgress?.(l.progress); });
