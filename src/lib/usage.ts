/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * Memory and CPU of the services on a page, read from their cgroups by systemd: `systemctl --user show`
 * gives MemoryCurrent (bytes now) and CPUUsageNSec (CPU time since the service started), also for a user
 * manager that has no cpu controller delegated. CPU load is the difference between two samples; `podman
 * stats --no-stream` would give the average since the container started instead. A stack's figure is the
 * sum over its services.
 */

import { useEffect, useState } from 'react';

import cockpit from 'cockpit';

import type { Unit } from './types';
import { cpuBetween, parseShow } from './usagecalc';
import type { Sample, Usage } from './usagecalc';

export { sumUsage } from './usagecalc';
export type { Usage } from './usagecalc';

/* The services whose cgroups hold a unit's processes: itself, or for a template its instances. A file that
 * lost to another of the same name has none: the service of that name belongs to the other file. */
export const servicesOf = (u: Unit): string[] =>
    u.state === "shadowed"
        ? []
        : u.instances?.length ? u.instances.map(i => i.service) : u.service && !u.service.includes("@.") ? [u.service] : [];

const QUICK_MS = 1500; // the second sample, so a CPU figure shows soon after the page opens
const SAMPLE_MS = 5000;

/* Live usage of these services, by service name. Sampled while the page is visible. */
export function useUsage(services: string[]): Map<string, Usage> {
    const [usage, setUsage] = useState<Map<string, Usage>>(new Map());
    const key = [...services].sort().join(" ");

    useEffect(() => {
        const names = key ? key.split(" ") : [];
        if (!names.length) {
            setUsage(new Map());
            return;
        }
        let stopped = false;
        let busy = false;
        let last: { at: number; samples: Map<string, Sample> } | null = null;
        const take = (out: string) => {
            if (stopped)
                return;
            const samples = parseShow(out);
            if (!samples.size)
                return;
            const at = performance.now();
            const before = last;
            last = { at, samples };
            setUsage(old => new Map([...samples].map(([name, s]) => [name, {
                memory: s.memory,
                // Until there are two samples to compare, keep what was shown
                cpu: s.memory === null
                    ? null
                    : before ? cpuBetween(before.samples.get(name), s, at - before.at) : old.get(name)?.cpu ?? null,
            }])));
        };
        const sample = () => {
            if (busy)
                return;
            if (document.hidden || cockpit.hidden) {
                last = null; // the next figure is for the time since the page came back, not since it was left
                return;
            }
            busy = true;
            cockpit.spawn(["systemctl", "--user", "show", "-p", "Id", "-p", "InvocationID", "-p", "MemoryCurrent", "-p", "CPUUsageNSec",
                "--", ...names], { err: "message" })
                    // systemctl prints what it has for the others when it rejects one name
                    .then(take, (_ex: unknown, out?: string) => { if (out) take(out); })
                    .finally(() => { busy = false });
        };
        sample();
        const quick = window.setTimeout(sample, QUICK_MS);
        const timer = window.setInterval(sample, SAMPLE_MS);
        return () => {
            stopped = true;
            window.clearTimeout(quick);
            window.clearInterval(timer);
        };
    }, [key]);

    return usage;
}

export const memoryText = (bytes: number | null) => bytes === null ? null : cockpit.format_bytes(bytes);
export const cpuText = (percent: number | null) => percent === null ? null : `${percent.toFixed(1)}%`;
