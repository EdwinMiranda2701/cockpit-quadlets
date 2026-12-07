/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * Plans: the concrete file changes behind each action (fixes, hold, disable, edit, ...).
 * Each reads the current file text, edits it line-wise and returns a Change for the review dialog, which
 * validates it (generator dry-run on a copy) before anything is written.
 */

import { healthOf, readFile } from './backend';
import type { Change } from './edit';
import { restartCascade } from './graph';
import { isActive } from './health';
import { isService } from './model';
import { holdTarget, stopSet, unholdTarget, SECTION_FOR } from './planlogic';
import type { Inventory, Lint, OtherFile, Unit } from './types';
import { UnitText, checkValue, envTokens } from './unitedit';

export { SECTION_FOR };

export interface ServiceAction {
    service: string;
    verb: "restart" | "start";
    checked: boolean;
    label: string;
    // only offered when validation says the change generates this service
    needsService?: boolean;
}

export interface Plan {
    title: string;
    summary?: string;
    change: Change;
    actions: ServiceAction[]; // restart/start checkboxes; checked ones are added to the change
    notes: string[]; // warnings shown above the diff
    successText: string;
    applyLabel?: string;
    after?: () => void;
}

export { isActive };
const baseOf = (p: string) => p.slice(p.lastIndexOf("/") + 1);

async function read(path: string): Promise<string> {
    const text = await readFile(path);
    if (text === null)
        throw new Error(`${path} does not exist`);
    return text;
}

/* Restart what was running (lesson 7: never start what the user had stopped); offer to start units the
 * change makes generate for the first time. */
export function serviceActions(units: Unit[], opts: { restart?: boolean; stopped?: string[] } = {}): ServiceAction[] {
    const out: ServiceAction[] = [];
    for (const u of units) {
        if (!isService(u) || out.some(a => a.service === u.service))
            continue;
        const h = healthOf(u);
        if (opts.stopped?.includes(u.service))
            out.push({ service: u.service, verb: "start", checked: true, label: `Start ${u.service} again`, needsService: true });
        else if (isActive(u))
            out.push({
                service: u.service,
                verb: "restart",
                checked: opts.restart ?? true,
                label: `Restart ${u.service} so the change takes effect`,
            });
        else if (h === "not-generated")
            out.push({ service: u.service, verb: "start", checked: true, label: `Start ${u.service}`, needsService: true });
        else if (h === "stopped" || h === "failed")
            out.push({ service: u.service, verb: "start", checked: false, label: `Start ${u.service} (it is ${h} now)`, needsService: true });
    }
    return out;
}

const fileChange = (path: string, original: string, text: UnitText) => ({ path, original, content: text.toString() });

/* ---------- edit ---------- */

/* A unit file, or a drop-in: then every unit it applies to is checked and offered a restart */
export function editPlan(path: string, units: Unit[], original: string, content: string): Plan {
    const name = baseOf(path);
    const dropin = !units.some(u => u.path === path);
    return {
        title: `Edit ${name}`,
        change: { label: "edit", files: [{ path, original, content }] },
        actions: serviceActions(units),
        notes: dropin && units.length > 1 ? [`This drop-in applies to ${units.map(u => u.file).join(", ")}; the review checks each of them.`] : [],
        successText: `Saved ${name}`,
    };
}

export async function restorePlan(backupPath: string, targetPath: string, units: Unit[], labelText: string): Promise<Plan> {
    const [backupContent, original] = await Promise.all([read(backupPath), read(targetPath)]);
    const name = baseOf(targetPath);
    const dropin = !units.some(u => u.path === targetPath);
    const notes: string[] = [];
    if (dropin && units.length > 1)
        notes.push(`This drop-in applies to ${units.map(u => u.file).join(", ")}; the review checks each of them.`);
    const isSecretsBackup = /\.before-secrets(?:-|$)/i.test(baseOf(backupPath));
    if (isSecretsBackup)
        notes.push("This backup was saved before moving passwords to podman secrets; restoring it puts the plaintext values back in the file and sets its mode to 0600.");
    return {
        title: `Restore ${name}`,
        summary: `Replaces ${name} with the contents of ${labelText}. The current file is kept as a new backup.`,
        change: {
            label: "restore",
            files: [{ path: targetPath, original, content: backupContent }],
            ...isSecretsBackup && { chmods: [{ path: targetPath, mode: "600" }] },
        },
        actions: serviceActions(units),
        notes,
        successText: `Restored ${name}`,
        applyLabel: "Restore",
    };
}

/* ---------- hold ---------- */

/* Pull=never in the unit file: its winning Pull= line, or a new line after Image=. Unhold removes every
 * Pull=never from the unit file. Both refuse when a drop-in sets Pull= (planlogic holdTarget); edit.py
 * refuses that too and checks the result against the generator's output (op: hold/unhold). */
export async function holdPlan(unit: Unit, hold: boolean): Promise<Plan> {
    const sec = SECTION_FOR[unit.type];
    let file: string;
    if (hold) {
        const t = holdTarget(unit);
        if (t.kind === "refuse")
            throw new Error(`Can't hold ${unit.name}: ${t.reason}`);
        file = t.file;
    } else {
        const t = unholdTarget(unit);
        if ("refuse" in t)
            throw new Error(`Can't unhold ${unit.name}: ${t.refuse}`);
        file = t.file;
    }
    const original = await read(file);
    const text = new UnitText(original);
    const pulls = text.find(sec, "Pull");
    if (hold) {
        if (pulls.length)
            text.setValue(pulls[pulls.length - 1], "never");
        else
            text.insert(sec, "Pull", "never", text.find(sec, "Image").pop());
    } else {
        for (const e of [...pulls].reverse())
            if (e.value === "never")
                text.remove(e);
    }
    return {
        title: hold ? `Hold updates for ${unit.name}` : `Unhold updates for ${unit.name}`,
        summary: hold
            ? "Pull=never keeps podman from pulling this image on restart, and the update flow skips it until you unhold it."
            : "Removes Pull=never. Updates for this image are offered again.",
        change: { label: hold ? "hold" : "unhold", files: [fileChange(file, original, text)], op: { kind: hold ? "hold" : "unhold", units: [unit.path] } },
        // Pull= is read on the next start; nothing needs restarting for it
        actions: serviceActions([unit], { restart: false }),
        notes: [],
        successText: hold ? `${unit.name} is held` : `${unit.name} is no longer held`,
    };
}

/* ---------- check fixes ---------- */

export interface SecretChoice { unit: Unit; variable: string; value: string; raw?: string; unbalanced?: boolean; name: string }

// Default name: <unit>-<variable>, lower case, e.g. forgejo-db-mysql-root-password
export const defaultSecretName = (unit: Unit, variable: string) =>
    `${unit.name}-${variable}`.toLowerCase().replace(/_+/g, "-")
            .replace(/[^a-z0-9.-]/g, "-");

/* Every plaintext secret of these units, with its value; identical values share one secret */
export async function findSecrets(units: Unit[]): Promise<SecretChoice[]> {
    const out: SecretChoice[] = [];
    for (const u of units) {
        const lint = u.lints.find(l => l.id === "plaintext-secret");
        const vars = (lint?.fix?.toSecret as string[] | undefined) ?? [];
        const t = new UnitText(await read(u.path));
        for (const e of t.find("Container", "Environment"))
            for (const tok of envTokens(e.value))
                if (vars.includes(tok.key) && !out.some(s => s.unit === u && s.variable === tok.key)) {
                    const same = !tok.unbalanced ? out.find(s => !s.unbalanced && s.value === tok.val) : undefined;
                    out.push({
                        unit: u,
                        variable: tok.key,
                        value: tok.val,
                        raw: tok.raw,
                        unbalanced: tok.unbalanced,
                        name: same?.name ?? defaultSecretName(u, tok.key),
                    });
                }
    }
    return out;
}

export function secretProblem(value: string, opts?: { raw?: string | undefined; unbalanced?: boolean | undefined }): string | null {
    if (opts?.unbalanced)
        return "has an unclosed quote; move it by hand";
    if (/[%\\$]/.test(value) || (opts?.raw && /\\/.test(opts.raw)))
        return "contains %, \\ or $, which systemd or quadlet interpret; move it by hand";
    if (/[\r\n]/.test(value))
        return "contains a line break";
    return null;
}

async function secretsChange(choices: SecretChoice[]): Promise<Change> {
    const files = [];
    const byUnit = new Map<Unit, SecretChoice[]>();
    for (const c of choices)
        byUnit.set(c.unit, [...byUnit.get(c.unit) ?? [], c]);
    for (const [unit, list] of byUnit) {
        const original = await read(unit.path);
        const t = new UnitText(original);
        const found = new Set<string>();
        for (const e of t.find("Container", "Environment")) {
            const toks = envTokens(e.value);
            const moved = toks.filter(tok => list.some(c => c.variable === tok.key));
            if (!moved.length)
                continue;
            // The values were read when the form opened. The file is read again here, and its assignment is
            // what gets removed, so it must still hold the value that becomes the secret.
            for (const tok of moved) {
                const choice = list.find(c => c.variable === tok.key)!;
                if (tok.unbalanced || choice.value !== tok.val || (choice.raw !== undefined && choice.raw !== tok.raw))
                    throw new Error(`${unit.file}: ${tok.key} changed since this form was opened. Close it and open it again.`);
                found.add(tok.key);
            }
            const rest = toks.filter(tok => !moved.includes(tok));
            const lines = moved.map(tok => {
                const c = list.find(c => c.variable === tok.key)!;
                return `${checkValue(c.name)},type=env,target=${tok.key}`;
            });
            // Secret= lines take the place of the moved assignments: inserted right after it, then the
            // Environment= line is shortened or removed
            for (const l of [...lines].reverse())
                t.insert("Container", "Secret", l, e);
            if (rest.length)
                t.setValue(e, rest.map(r => r.raw).join(" "));
            else
                t.remove(e);
        }
        const missing = list.filter(c => !found.has(c.variable));
        if (missing.length)
            throw new Error(`${unit.file} no longer sets ${missing.map(c => c.variable).join(", ")} in Environment=. Close this form and open it again.`);
        files.push(fileChange(unit.path, original, t));
    }
    const secrets = new Map<string, { name: string; value: string; from: string }>();
    for (const c of choices)
        if (secrets.has(c.name))
            secrets.get(c.name)!.from += `, ${c.unit.name} ${c.variable}`;
        else
            secrets.set(c.name, { name: c.name, value: c.value, from: `${c.unit.name} ${c.variable}` });
    return { label: "secrets", files, secrets: [...secrets.values()] };
}

export async function secretsPlan(choices: SecretChoice[], inventory: Inventory): Promise<Plan> {
    const values = new Map<string, string>();
    for (const c of choices) {
        const p = secretProblem(c.value, c);
        if (p)
            throw new Error(`${c.unit.name} ${c.variable} ${p}`);
        if (!/^[A-Za-z0-9][A-Za-z0-9_.-]*$/.test(c.name))
            throw new Error(`"${c.name}" isn't a valid secret name (letters, digits, - _ .)`);
        if (values.has(c.name) && values.get(c.name) !== c.value)
            throw new Error(`Secret ${c.name} would hold two different values`);
        values.set(c.name, c.value);
    }
    const units = [...new Set(choices.map(c => c.unit))];
    const affected = [...new Set([...units, ...units.flatMap(u => restartCascade(inventory, u))])];
    return {
        title: "Move passwords to podman secrets",
        summary: "Each value is passed to podman secret create on stdin, then the Environment= assignment is replaced by Secret=NAME,type=env,target=VAR. The container sees the same variable.",
        change: await secretsChange(choices),
        actions: serviceActions(affected.filter(u => units.includes(u))),
        notes: ["Each edited unit file keeps a mode 0600 backup that still contains the old plaintext values until you delete it."],
        successText: `Moved ${choices.length} ${choices.length === 1 ? "value" : "values"} to podman secrets`,
    };
}

// Another unit mounting the same directory needs the shared label (:z), not a private one
function relabelOption(lint: Lint, unit: Unit, inventory: Inventory): "Z" | "z" {
    const path = unit.mounts.find(m => m.raw === lint.fix?.addOption)?.path ?? null;
    const shared = inventory.units.some(o => o !== unit && o.mounts.some(m => m.kind === "bind" && m.path === path));
    return shared ? "z" : "Z";
}

// A lint fix edits the unit file; an entry that comes from a drop-in is left to the user
function fixOrigin(lint: Lint, unit: Unit): void {
    const raw = lint.fix?.addOption ?? lint.fix?.replaceValue;
    if (raw === undefined)
        return;
    const m = unit.mounts.find(m => m.raw === raw);
    const origin = m?.origin ?? (lint.id === "short-name" ? unit.origins.Image[unit.origins.Image.length - 1]?.origin : unit.path);
    if (origin && origin !== unit.path)
        throw new Error(`${unit.file}: that line comes from ${origin}; change it there`);
}

function applyLintFix(t: UnitText, lint: Lint, unit: Unit, inventory: Inventory) {
    const fix = lint.fix ?? {};
    const sec = SECTION_FOR[unit.type];
    switch (lint.id) {
    case "unknown-key":
        for (const e of t.find(String(fix.section), String(fix.replaceKey)))
            t.renameKey(e, String(fix.with));
        break;
    case "misplaced-key": {
        const moving = t.find(String(fix.from), String(fix.moveKey));
        for (const e of [...moving].reverse())
            t.remove(e);
        for (const e of moving)
            t.insert(String(fix.to), e.key, e.value);
        break;
    }
    case "short-name":
        for (const e of t.find(sec, "Image"))
            if (e.value === fix.replaceValue)
                t.setValue(e, String(fix.with));
        break;
    case "selinux-relabel": {
        const option = relabelOption(lint, unit, inventory);
        for (const e of [...t.find(sec, "Volume"), ...t.find(sec, "Mount")]) {
            if (e.value !== fix.addOption)
                continue;
            if (e.key === "Mount")
                t.setValue(e, `${e.value},relabel=${option === "Z" ? "private" : "shared"}`);
            else {
                const parts = e.value.split(":");
                t.setValue(e, parts.length >= 3 ? `${parts.slice(0, 2).join(":")}:${parts.slice(2).join(":")},${option}` : `${e.value}:${option}`);
            }
        }
        break;
    }
    }
}

const FIX_TITLE: Record<string, string> = {
    "unknown-key": "Fix unsupported key",
    "misplaced-key": "Move key to its section",
    "short-name": "Use fully qualified image names",
    "selinux-relabel": "Relabel bind mounts for SELinux",
    "env-file-readable": "Make environment files private",
};

/* Fixes that are a line edit (or chmod) in each unit; secrets have their own plan */
export async function lintFixPlan(id: string, pairs: { unit: Unit; lint: Lint }[], inventory: Inventory): Promise<Plan> {
    const change: Change = { label: "fix-" + id.replace(/[^a-z0-9]+/g, "-").slice(0, 30), files: [], chmods: [] };
    const notes: string[] = [];
    if (id === "env-file-readable") {
        for (const { unit, lint } of pairs) {
            const path = String(lint.fix?.chmod);
            const file = unit.files.find(f => f.path === path);
            if (!change.chmods!.some(c => c.path === path))
                change.chmods!.push({ path, mode: String(lint.fix?.mode ?? "600"), oldMode: file?.mode != null ? file.mode.toString(8) : undefined });
        }
        return {
            title: FIX_TITLE[id],
            summary: "Only you can read the files afterwards. Podman reads EnvironmentFile= as you, so the containers are unaffected.",
            change,
            actions: [],
            notes,
            successText: "Environment files are private now",
        };
    }
    const byUnit = new Map<Unit, Lint[]>();
    for (const { unit, lint } of pairs)
        byUnit.set(unit, [...byUnit.get(unit) ?? [], lint]);
    for (const [unit, lints] of byUnit) {
        const original = await read(unit.path);
        const t = new UnitText(original);
        for (const l of lints) {
            fixOrigin(l, unit);
            applyLintFix(t, l, unit, inventory);
        }
        if (t.toString() !== original)
            change.files.push(fileChange(unit.path, original, t));
    }
    if (id === "selinux-relabel")
        notes.push("Podman relabels the directory when the container starts. :Z makes it private to this container; :z is used where another container mounts the same directory.");
    const units = [...byUnit.keys()];
    return {
        title: FIX_TITLE[id] ?? "Fix",
        change,
        actions: serviceActions(units),
        notes,
        successText: pairs.length === 1 ? `Fixed ${pairs[0].unit.file}` : `Fixed ${units.length} units`,
    };
}

/* ---------- disable / enable / unmask ---------- */

export function disablePlan(unit: Unit, inventory: Inventory): Plan {
    // Everything systemd stops with it is stopped explicitly: a failed apply starts all of it again, and on
    // success the dependents stay stopped (they can't start without it)
    const { stop } = stopSet(inventory, [unit.service]);
    const cascade = stop.filter(s => s !== unit.service);
    const generatorCascade = restartCascade(inventory, unit).map(u => u.service)
            .filter(s => !cascade.includes(s));
    const notes: string[] = [];
    if (cascade.length)
        notes.push(`${cascade.join(", ")} ${cascade.length === 1 ? "depends" : "depend"} on it and stop with it; they stay stopped and can't start while it is disabled.`);
    if (generatorCascade.length)
        notes.push(`${generatorCascade.join(", ")} ${generatorCascade.length === 1 ? "requires" : "require"} it and can't start while it is disabled.`);
    return {
        title: `Disable ${unit.file}`,
        summary: `Stops ${unit.service} and renames the file to ${unit.file}.disabled, so the generator skips it. Enabling renames it back.`,
        change: {
            label: "disable",
            files: [],
            renames: [{ from: unit.path, to: unit.path + ".disabled" }],
            stop,
        },
        actions: [],
        notes,
        successText: `${unit.file} is disabled`,
        applyLabel: "Disable",
    };
}

export function enablePlan(file: OtherFile): Plan {
    const target = file.path.replace(/\.disabled$/, "");
    const name = baseOf(target);
    const service = name.replace(/\.(container|kube)$/, "")
            .replace(/\.(pod|network|volume|image|build|artifact)$/, "-$1") + ".service";
    const runs = /\.(container|pod|kube)$/.test(name);
    return {
        title: `Enable ${name}`,
        summary: `Renames ${file.name} back to ${name}, so the generator turns it into a service again.`,
        change: { label: "enable", files: [], renames: [{ from: file.path, to: target }] },
        actions: runs ? [{ service, verb: "start", checked: true, label: `Start ${service}`, needsService: true }] : [],
        notes: [],
        successText: `${name} is enabled`,
        applyLabel: "Enable",
    };
}

export function unmaskPlan(file: OtherFile): Plan {
    return {
        title: `Unmask ${file.name}`,
        summary: `${file.name} is a symlink to /dev/null, which hides a unit of the same name in a lower-priority quadlet directory. Removing the symlink unhides it.`,
        change: { label: "unmask", files: [], unlinks: [file.path] },
        actions: [],
        notes: [],
        successText: `Removed the mask ${file.name}`,
        applyLabel: "Unmask",
    };
}

/* ---------- review and reload ---------- */

// No file changes: the same validation, acknowledgement and apply path as every change, then daemon-reload
export function reloadPlan(): Plan {
    return {
        title: "Review and reload",
        summary: "Reloads systemd so it reads the quadlet files as they are now, including changes made outside Cockpit. Nothing is restarted.",
        change: { label: "reload", files: [] },
        actions: [],
        notes: [],
        successText: "systemd reloaded",
        applyLabel: "Reload",
    };
}

export const NAME_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]*$/;
