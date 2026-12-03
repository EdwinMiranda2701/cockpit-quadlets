/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * Host access. Everything runs as the logged-in user; nothing here asks for superuser.
 */

import { debounce } from 'throttle-debounce';

import cockpit from 'cockpit';
import * as python from 'python';

import helperSource from './helper.py';
import { spawnScript } from './pyrun';
import quadletSource from './quadlet.py';
import refsSource from './refs.py';
import type { Inventory, Unit, UpdatesReport } from './types';
import updatesSource from './updates.py';

export { containerHealth, healthOf, statusHealth } from './health';

export function loadInventory(): Promise<Inventory> {
    return spawnScript([quadletSource, refsSource, helperSource]).then(out => JSON.parse(out) as Inventory);
}

export function readFile(path: string): Promise<string | null> {
    const file = cockpit.file(path);
    return file.read().finally(() => file.close());
}

export function generatedUnit(service: string): Promise<string> {
    return cockpit.spawn(["systemctl", "--user", "cat", "--no-pager", service], { err: "message" });
}

/* Start, stop or restart generated services. Several services go into one systemctl call so systemd
 * orders the jobs by their dependencies. */
export type UnitVerb = "start" | "stop" | "restart";
export function unitAction(verb: UnitVerb, services: string[]): Promise<string> {
    return cockpit.spawn(["systemctl", "--user", verb, "--", ...services], { err: "message" });
}

/* Update check. It talks to registries, so it only runs on request; the last report is cached on the host
 * (~/.cache/cockpit-quadlets/updates.json) and shown until the next check. */
export function cachedUpdates(): Promise<UpdatesReport | null> {
    return python.spawn(updatesSource, ["--cached-only"], { err: "message" })
            .then(out => JSON.parse(out) as UpdatesReport | null);
}

export function checkUpdates(units: Unit[]): Promise<UpdatesReport> {
    const refs = new Map<string, string[]>();
    for (const u of units)
        if (u.image && (u.type === "container" || u.type === "image" || u.type === "volume")) {
            if (!refs.has(u.image))
                refs.set(u.image, []);
            refs.get(u.image)!.push(u.rel);
        }
    const input = JSON.stringify([...refs.entries()].map(([ref, rels]) => ({ ref, units: rels })));
    return python.spawn(updatesSource, [input], { err: "message" }).then(out => JSON.parse(out) as UpdatesReport);
}

// Container output for file-based log drivers, which never reach the journal. Podman writes the
// container's stderr to its own stderr, so merge it.
export function containerLogs(container: string, lines = 200): Promise<string> {
    return cockpit.spawn(["podman", "logs", "--tail", String(lines), "--timestamps", container], { err: "out" });
}

// The user journal is volatile/absent on our hosts (no /var/log/journal), so `journalctl --user`
// shows nothing. Filtering the system journal by _SYSTEMD_USER_UNIT works for the user's own units.
export function unitLogs(service: string, lines = 200): Promise<string> {
    return cockpit.spawn(["journalctl", `_SYSTEMD_USER_UNIT=${service}`, "-n", String(lines),
        "-o", "short-iso", "--no-pager"], { err: "message" });
}

/* Call onChange (debounced) whenever something we display may have changed:
 *  - systemd user manager: daemon-reload finished (quadlets regenerated), jobs finishing, unit ActiveState changes
 *  - podman: container health status changes (not visible to systemd). podman prints a health_status event for
 *    every run of every health check, changed or not, so only an event that says something else than
 *    `health` knows about that container counts (health: container id, 12 chars -> its health as we show it,
 *    undefined for a container we don't know).
 * Same signals cockpit-podman uses for its quadlet list (Manager.Reloading), plus state changes.
 */
// D-Bus object path of a unit -> unit name (systemd escapes non-alphanumerics as _xx)
const unitFromPath = (path: string) => path.replace(/^.*\//, "").replace(/_([0-9a-f]{2})/g, (_m, hex) => String.fromCharCode(parseInt(hex, 16)));

/* Only signals about the services we show count. Others fire constantly: every podman command runs in a
 * transient podman-<pid>.scope, health checks are transient <id>-<random>.service/.timer units, and slices,
 * mounts and targets report ActiveState with each job; reacting to them would make every refresh (which runs
 * podman) trigger the next one. New services announce themselves through Reloading. */
export function subscribeChanges(
    onChange: () => void, watched: () => Set<string>, health: (id: string) => string | null | undefined
): () => void {
    const changed = debounce(1000, onChange);
    const client = cockpit.dbus("org.freedesktop.systemd1", { bus: "session" });
    const subscriptions: { remove: () => void }[] = [];

    const subscribe = () => {
        subscriptions.push(
            client.subscribe({ interface: "org.freedesktop.systemd1.Manager", member: "Reloading" },
                             (_path, _iface, _signal, args) => { if (!args[0]) changed(); }),
            client.subscribe({ interface: "org.freedesktop.systemd1.Manager", member: "JobRemoved" },
                             (_path, _iface, _signal, args) => { if (watched().has(String(args[2]))) changed(); }),
            client.subscribe({
                interface: "org.freedesktop.DBus.Properties",
                member: "PropertiesChanged",
                path_namespace: "/org/freedesktop/systemd1/unit"
            },
                             (path, _iface, _signal, args) => {
                                 const [iface, props] = args as [string, Record<string, unknown>];
                                 if (iface === "org.freedesktop.systemd1.Unit" && "ActiveState" in props && watched().has(unitFromPath(path)))
                                     changed();
                             }),
        );
    };
    client.call("/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager", "Subscribe", [])
            .then(subscribe)
            .catch(err => {
                if (err.name === "org.freedesktop.systemd1.AlreadySubscribed")
                    subscribe();
                else
                    console.error("Cannot subscribe to systemd user manager signals", err);
            });

    const events = cockpit.spawn(["podman", "events", "--format", "json", "--filter", "event=health_status"],
                                 { err: "ignore" });
    let pending = "";
    const healthChanged = (line: string) => {
        if (!line.trim())
            return false;
        try {
            const ev = JSON.parse(line) as Record<string, unknown>;
            const id = ev.ID ?? ev.Id ?? ev.id;
            const status = ev.health_status ?? ev.HealthStatus;
            // An event we can't read counts as a change
            if (typeof id !== "string" || typeof status !== "string" || !status)
                return true;
            // A container the inventory doesn't list (or none loaded yet) changes nothing shown; its unit
            // starting or stopping arrives through systemd's signals
            const known = health(id.slice(0, 12));
            return known !== undefined && known !== status;
        } catch {
            return true;
        }
    };
    events.stream(data => {
        const lines = (pending + data).split("\n");
        pending = lines.pop() ?? "";
        if (lines.some(healthChanged))
            changed();
    });
    events.catch(() => {}); // closed on cleanup, or podman missing

    return () => {
        subscriptions.forEach(s => s.remove());
        client.close();
        events.close();
        changed.cancel();
    };
}

export function errorMessage(e: unknown): string {
    if (e && typeof e === "object" && "message" in e)
        return String((e as { message: string }).message);
    return String(e);
}
