/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * Checks (helper.py's lints) grouped the way the pages list them: the same check on several units shows
 * once, with one fix for all of them. Only types and pure code, so test/unit can use it.
 */

import type { Lint, LintSeverity, Unit } from './types';

export interface CheckGroup {
    key: string;
    id: Lint["id"];
    severity: LintSeverity;
    title: string;
    summary: string | null;
    pairs: { unit: Unit; lint: Lint }[];
    units: Unit[]; // each unit once
    fixLabel: string | null; // what fixing it does; opens a review of the exact change
}

// Titles for a check that several units share (the per-unit title names that unit's details)
const GROUP_TITLE: Partial<Record<Lint["id"], string>> = {
    "plaintext-secret": "Passwords in plain text",
    "env-file-readable": "Environment files readable by other users",
    "selinux-relabel": "Bind mounts without :Z",
    "notify-without-health": "Notify=healthy without a health check",
    "data-in-quadlet-dir": "App data inside the quadlet directory",
    "short-name": "Short image names",
    "no-healthcheck": "No health check",
};

const FIX_LABEL: Partial<Record<Lint["id"], string>> = {
    "plaintext-secret": "Move to secrets…",
    "selinux-relabel": "Add :Z…",
    "unknown-key": "Fix…",
    "misplaced-key": "Fix…",
    "short-name": "Use the full name…",
    "env-file-readable": "Make private…",
};

const firstSentence = (s: string | null) => s ? s.replace(/`/g, "").split(/(?<=\.)\s/)[0] : null;

function summaryOf(id: Lint["id"], lints: Lint[]): string | null {
    switch (id) {
    case "plaintext-secret":
        return [...new Set(lints.flatMap(l => (l.fix?.toSecret as string[] | undefined) ?? []))].join(", ") || null;
    case "data-in-quadlet-dir": {
        const dirs = [...new Set(lints.flatMap(l => l.title.split(": ")[1]?.split(", ") ?? []))].map(d => d + "/");
        return `${dirs.join(", ")}: podman searches it on every reload. Moving it out is done by hand for now.`;
    }
    case "no-healthcheck":
        return "An update can only tell that the new version stayed up, not that it works";
    case "short-name":
        return "Resolved through registries.conf; a full name is unambiguous";
    default:
        return firstSentence(lints[0].detail);
    }
}

const RANK: Record<LintSeverity, number> = { danger: 0, warning: 1, info: 2 };

export function checkGroups(units: Unit[]): CheckGroup[] {
    const groups = new Map<string, CheckGroup>();
    for (const unit of units)
        for (const lint of unit.lints) {
            const key = GROUP_TITLE[lint.id] ? lint.id : lint.id + lint.title;
            let g = groups.get(key);
            if (!g) {
                g = { key, id: lint.id, severity: lint.severity, title: GROUP_TITLE[lint.id] ?? lint.title, summary: null, pairs: [], units: [], fixLabel: FIX_LABEL[lint.id] ?? null };
                groups.set(key, g);
            }
            g.pairs.push({ unit, lint });
            if (!g.units.includes(unit))
                g.units.push(unit);
            if (RANK[lint.severity] < RANK[g.severity])
                g.severity = lint.severity;
        }
    for (const g of groups.values())
        g.summary = summaryOf(g.id, g.pairs.map(p => p.lint));
    return [...groups.values()].sort((a, b) => RANK[a.severity] - RANK[b.severity] || a.title.localeCompare(b.title));
}

/* What a tab, a card or a stack row counts: warnings and errors, one per check group. Suggestions (info)
 * aren't problems, so they are counted apart. Every page counts with these two, so their numbers agree. */
export const countChecks = (groups: CheckGroup[]) => groups.filter(g => g.severity !== "info").length;
export const countSuggestions = (groups: CheckGroup[]) => groups.filter(g => g.severity === "info").length;
