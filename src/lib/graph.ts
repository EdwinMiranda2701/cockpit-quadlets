/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * Dependency helpers over the generator's resolved [Unit] dependencies.
 */

import type { Inventory, Unit } from './types';

export const serviceIndex = (inv: Inventory) => new Map(inv.units.filter(u => u.deps).map(u => [u.service, u]));

// Services this unit needs running (Requires=, BindsTo=, Requisite=), plus soft Wants=
export const hardDeps = (u: Unit) => u.deps ? [...new Set([...u.deps.requires, ...u.deps.bindsTo, ...u.deps.requisite])] : [];
export const softDeps = (u: Unit) => u.deps ? u.deps.wants.filter(w => !hardDeps(u).includes(w)) : [];

/* Units that systemd restarts when `unit` restarts: restarting or stopping a unit propagates to units
 * that have Requires=, BindsTo= or PartOf= on it (Requisite= and Wants= don't propagate). */
export function requiredBy(inv: Inventory, unit: Unit): Unit[] {
    return inv.units.filter(u => u.deps && u !== unit &&
        [...u.deps.requires, ...u.deps.bindsTo, ...u.deps.partOf].includes(unit.service));
}

export function restartCascade(inv: Inventory, unit: Unit): Unit[] {
    const seen = new Set<Unit>([unit]);
    const queue = [unit];
    while (queue.length)
        for (const dep of requiredBy(inv, queue.shift()!))
            if (!seen.has(dep)) {
                seen.add(dep);
                queue.push(dep);
            }
    seen.delete(unit);
    return [...seen];
}
