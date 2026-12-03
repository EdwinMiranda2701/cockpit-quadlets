/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * What a unit is doing, from the inventory alone. Only types are imported, so test/unit can use it.
 */

import type { Health, Unit } from './types';

export function healthOf(u: Unit): Health {
    if (u.systemd?.LoadState === "masked" || u.systemd?.UnitFileState?.startsWith("masked"))
        return "masked";
    if (u.generatorErrors.length || !u.systemd || u.systemd.LoadState === "not-found")
        return "not-generated";
    const { ActiveState: active, SubState: sub } = u.systemd;
    if (active === "failed")
        return "failed";
    if (active === "activating" || active === "deactivating" || sub === "auto-restart")
        return "starting";
    if (active === "active")
        return sub === "exited" ? "exited" : "running";
    if (active === "inactive")
        return "stopped";
    return "unknown";
}

export type ContainerHealth = "healthy" | "unhealthy" | "starting";

// "Up 2 hours (healthy)" -> "healthy"
export function statusHealth(status: string | null | undefined): ContainerHealth | null {
    const m = status?.match(/\((healthy|unhealthy|starting)\)/);
    return m ? (m[1] as ContainerHealth) : null;
}

export const containerHealth = (u: Unit) => statusHealth(u.container?.status);

const ACTIVE = ["active", "activating", "reloading", "refreshing"];

/* A template (web@.service) runs as its instances: the generator only writes the template */
export const isTemplate = (u: Unit) => u.service.endsWith("@.service");
export const activeInstances = (u: Unit) => (u.instances ?? []).filter(i => ACTIVE.includes(i.activeState));

export const isActive = (u: Unit) => isTemplate(u) ? activeInstances(u).length > 0 : ["running", "starting"].includes(healthOf(u));

/* The services systemd runs for this unit: itself, or a template's active instances */
export const runningServices = (u: Unit) => isTemplate(u) ? activeInstances(u).map(i => i.service) : [u.service];
