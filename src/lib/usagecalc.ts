/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * The arithmetic behind usage.ts, kept free of Cockpit and React so test/unit can run it.
 */

export interface Usage {
    memory: number | null; // bytes; null when the service isn't running
    cpu: number | null; // percent of one CPU, as top shows it; null until there are two samples
}

export interface Sample {
    memory: number | null;
    cpuNs: bigint | null;
    invocation: string; // changes on every start, so CPU time is only compared within one run
}

// systemd prints "[not set]", or the largest 64-bit number, for a counter it doesn't have
const UNSET = BigInt("18446744073709551615");
function counter(value: string | undefined): bigint | null {
    if (!value || !/^\d+$/.test(value))
        return null;
    const n = BigInt(value);
    return n === UNSET ? null : n;
}

/* The output of `systemctl show -p Id -p InvocationID -p MemoryCurrent -p CPUUsageNSec a b ...`: one block of Key=value
 * lines per unit, with an empty line between them */
export function parseShow(out: string): Map<string, Sample> {
    const samples = new Map<string, Sample>();
    for (const block of out.split(/\n\s*\n/)) {
        const props: Record<string, string> = {};
        for (const line of block.split("\n")) {
            const eq = line.indexOf("=");
            if (eq > 0)
                props[line.slice(0, eq)] = line.slice(eq + 1);
        }
        if (!props.Id)
            continue;
        const memory = counter(props.MemoryCurrent);
        samples.set(props.Id, { memory: memory === null ? null : Number(memory), cpuNs: counter(props.CPUUsageNSec), invocation: props.InvocationID ?? "" });
    }
    return samples;
}

/* CPU load between two samples taken elapsedMs apart. A service that restarted in between starts counting
 * from zero again, which gives no figure for that interval. */
export const cpuBetween = (before: Sample | undefined, after: Sample, elapsedMs: number): number | null =>
    before && before.invocation === after.invocation ? cpuPercent(before.cpuNs, after.cpuNs, elapsedMs) : null;

export function cpuPercent(before: bigint | null | undefined, after: bigint | null, elapsedMs: number): number | null {
    if (before === null || before === undefined || after === null || elapsedMs <= 0 || after < before)
        return null;
    return Number(after - before) / (elapsedMs * 1e6) * 100;
}

/* The total of several services; null where none of them has a figure */
export function sumUsage(usage: Map<string, Usage>, services: string[]): Usage {
    const total: Usage = { memory: null, cpu: null };
    for (const name of services) {
        const u = usage.get(name);
        if (u?.memory !== null && u?.memory !== undefined)
            total.memory = (total.memory ?? 0) + u.memory;
        if (u?.cpu !== null && u?.cpu !== undefined)
            total.cpu = (total.cpu ?? 0) + u.cpu;
    }
    return total;
}
