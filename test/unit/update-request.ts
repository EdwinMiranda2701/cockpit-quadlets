/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * T-req: the update request exactly as the page builds it. Reads {inventory (helper.py's output), report
 * (an update check), select?: [ref]} on stdin and prints {planned, blockers, notes, kube, affected,
 * cascadeOnly, pinChange, request}.
 * test_backend.py feeds the request to update.py, so the tests see the shapes the UI really sends.
 * Run: node --import ./test/unit/resolve-ts.mjs test/unit/update-request.ts < input.json
 */

import { readFileSync } from 'node:fs';

import { mergeEntries, pinChange, planImage, planUpdate, updateRequest } from '../../src/lib/updateplan.ts';
import { classify } from '../../src/lib/updates.ts';

const input = JSON.parse(readFileSync(0, "utf8"));
const inv = input.inventory;
// the entries UpdateDialog gets: actions.updatesFor() is classify(report, inventory).ready
const planned = mergeEntries(classify(input.report, inv).ready).map(e => planImage(e, inv));
const chosen = planned.filter(p => !p.blocked && (!input.select || input.select.includes(p.ref)));
const plan = planUpdate(chosen, inv);
const read = async (path: string) => { try { return readFileSync(path, "utf8") } catch { return null } };
const pins = chosen.filter(p => p.pin);
const pc = pins.length ? await pinChange(pins, read) : null;
const out = {
    planned: planned.map(p => ({ ref: p.ref, pin: p.pin, blocked: p.blocked, running: p.running.map(u => u.service) })),
    blockers: plan.blockers,
    notes: plan.notes,
    kube: plan.kube,
    affected: plan.affected.map(u => u.service),
    cascadeOnly: plan.cascadeOnly.map(u => u.service),
    pinChange: pc,
    request: plan.blockers.length ? null : updateRequest(plan, { watchSeconds: 1, pinChange: pc }),
};
process.stdout.write(JSON.stringify(out));
