/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * planlogic.ts: hold/unhold/pin targets (H4, T3), stop sets (H7), update batches. Plain node.
 */

import assert from 'node:assert/strict';
import { test } from 'node:test';

import { batchChecks, destinationConsumers, holdTarget, kubeBlock, kubeUpdateNote, pinTarget, stopSet, unholdTarget } from '../../src/lib/planlogic.ts';
import type { Inventory, Unit } from '../../src/lib/types.ts';

const Q = "/home/u/.config/containers/systemd";

function unit(rel: string, extra: Partial<Unit> = {}): Unit {
    const file = rel.split("/").pop()!;
    const name = file.replace(/\.[^.]+$/, "");
    return {
        path: `${Q}/${rel}`, rel, stack: rel.split("/")[0], file, type: "container", name, service: `${name}.service`,
        state: "enabled", shadowedBy: null, crossCheck: "matched", dropins: [], dropinErrors: [], sourceSections: {},
        mounts: [], origins: { Pull: [], Image: [] }, writable: true,
        description: null, image: null, pull: null, autoUpdate: null, containerName: null, network: [], volume: [],
        pod: null, publishPort: [], healthCmd: null, logDriver: null, requires: [], wants: [], after: [], wantedBy: [],
        hasDropins: false, sections: {}, deps: { requires: [], requisite: [], bindsTo: [], partOf: [], wants: [], after: [] },
        backups: [], files: [], lints: [], generatorErrors: [], systemd: null, container: null,
        ...extra,
    } as Unit;
}

function inventory(units: Unit[], extra: Partial<Inventory> = {}): Inventory {
    return {
        scope: "user", user: "u", home: "/home/u", quadletDir: Q, exists: true, selinux: "enforcing", units,
        otherFiles: [], dataDirs: [], unreadable: [], generator: { path: null, ok: true, noise: 0, noiseDirs: [], failure: null },
        provisional: false, generatorErrorsUnmatched: {}, unmanaged: { containers: [], networks: [], volumes: [], images: [] },
        dropins: [], kubeUnits: [], stopEdges: {}, externalUnits: {}, externalDependents: [], scanNotes: [],
        otherRoots: [], live: { pendingUnloads: [], pendingSwitches: [], pendingExternal: [], error: null },
        ...extra,
    } as Inventory;
}

const active = { ActiveState: "active" } as Unit["systemd"];

test("Kube: any .kube unit blocks clean-up of volumes and images and every update; its YAML is never consulted", () => {
    const app = unit("app/app.container");
    for (const f of [`${Q}/k/pod.kube`, `${Q}/k/pod.kube.disabled`, "/etc/containers/systemd/users/pod.kube"]) {
        const inv = inventory([app], { kubeUnits: [f] });
        assert.equal(kubeBlock(inv, "removing volumes and images"),
                     `Kube units are present (${f.replace(Q + "/", "")}). Their YAML isn't inspected, so removing volumes and images can't be proven safe.`);
    }
    assert.equal(kubeBlock(inventory([app]), "removing volumes and images"), null);
});

const origin = (o: string, scope: "unit" | "own" | "shared", value: string) => ({ origin: o, scope, value, continued: false, writable: true });

test("T3: hold edits the unit file's winning Pull= line or inserts one, and refuses when any drop-in sets Pull=", () => {
    const u = unit("a/a.container");
    assert.deepEqual(holdTarget(u), { kind: "insert", file: u.path });
    u.origins.Pull = [origin(u.path, "unit", "always")];
    assert.deepEqual(holdTarget(u), { kind: "edit", file: u.path, from: "always" });
    for (const [o, scope] of [[`${u.path}.d/10.conf`, "own"], [`${Q}/container.d/pull.conf`, "shared"], [`${Q}/a-.container.d/p.conf`, "shared"]] as const) {
        u.origins.Pull = [origin(u.path, "unit", "always"), origin(o, scope, "missing")];
        const t = holdTarget(u);
        assert.equal(t.kind, "refuse");
        assert.match((t as { reason: string }).reason, new RegExp(`set in the drop-in ${o.replace(/[.]/g, "\\.")}; .*by hand`));
    }
    u.origins.Pull = [];
    u.writable = false;
    assert.equal(holdTarget(u).kind, "refuse");
    u.writable = true;
    u.crossCheck = "mismatch";
    assert.equal(holdTarget(u).kind, "refuse");
    u.crossCheck = "matched";
    u.state = "shadowed";
    assert.equal(holdTarget(u).kind, "refuse");
    assert.ok("refuse" in pinTarget(u));
});

test("T3: unhold edits only the unit file and refuses while a drop-in sets Pull=", () => {
    const u = unit("a/a.container");
    u.origins.Pull = [origin(u.path, "unit", "never")];
    assert.deepEqual(unholdTarget(u), { file: u.path });
    u.origins.Pull = [origin(u.path, "unit", "never"), origin(`${Q}/container.d/hold.conf`, "shared", "never")];
    assert.match((unholdTarget(u) as { refuse: string }).refuse, /container\.d\/hold\.conf/);
    u.origins.Pull = [origin(`${u.path}.d/hold.conf`, "own", "never")];
    assert.ok("refuse" in unholdTarget(u));
});

test("T3: pin rewrites the unit file's Image= and refuses when any drop-in sets Image=", () => {
    const u = unit("a/a.container");
    u.origins.Image = [origin(u.path, "unit", "x:1")];
    assert.deepEqual(pinTarget(u), { file: u.path, value: "x:1" });
    u.origins.Image.push(origin(`${u.path}.d/img.conf`, "own", "x:2"));
    assert.ok("refuse" in pinTarget(u));
    u.origins.Image = [origin(u.path, "unit", "x:1"), origin(`${Q}/container.d/img.conf`, "shared", "x:2")];
    assert.ok("refuse" in pinTarget(u));
});

test("H7: the stop set follows live dependencies, external ones included, active only", () => {
    const db = unit("app/db.container", { systemd: active });
    const app = unit("app/app.container", { systemd: active });
    app.deps!.requires = ["db.service"];
    const idle = unit("app/idle.container", { systemd: { ActiveState: "inactive" } as Unit["systemd"] });
    idle.deps!.requires = ["db.service"];
    const inv = inventory([db, app, idle], {
        stopEdges: { "db.service": ["app.service", "idle.service", "backup.timer"], "backup.timer": ["report.service"] },
        externalUnits: { "backup.timer": "active", "report.service": "inactive" },
    });
    assert.deepEqual(stopSet(inv, ["db.service"]), { stop: ["db.service", "app.service", "backup.timer"], external: ["backup.timer"] });
});

test("updates: a destination's consumers are every enabled unit that runs it", () => {
    const a = unit("a/a.container", { image: "alpine:3", systemd: active });
    const b = unit("b/b.container", { image: "docker.io/library/alpine:3" });
    const viaImage = unit("c/c.container", { image: "alp.image" });
    const img = unit("c/alp.image", { type: "image", image: "docker.io/library/alpine:3" });
    const other = unit("d/d.container", { image: "docker.io/library/redis:7" });
    const shadowed = unit("e/a.container", { image: "alpine:3", state: "shadowed" });
    const pod = unit("k/pod.kube", { type: "kube" });
    const inv = inventory([a, b, viaImage, img, other, shadowed, pod], { kubeUnits: [pod.path] });
    const c = destinationConsumers("docker.io/library/alpine:3", inv);
    assert.deepEqual(c.map(x => x.unit.replace(Q + "/", "")).sort(), ["a/a.container", "b/b.container", "c/c.container"]);
    assert.equal(c.find(x => x.unit === a.path)!.active, true);
});

test("updates: held consumers block the batch; drift and .kube units are notes", () => {
    const a = unit("a/a.container", { image: "docker.io/library/alpine:3", systemd: active });
    a.container = { imageId: "aaaaaaaaaaaa" } as Unit["container"];
    const dest = [{ tag: "docker.io/library/alpine:3", pull: "docker.io/library/alpine:3", consumers: destinationConsumers("docker.io/library/alpine:3", inventory([a])) }];
    assert.deepEqual(batchChecks(dest, inventory([a]), new Map([["docker.io/library/alpine:3", "aaaaaaaaaaaa"]])), { blockers: [], notes: [] });
    const drift = batchChecks(dest, inventory([a]), new Map([["docker.io/library/alpine:3", "bbbbbbbbbbbb"]]));
    assert.deepEqual(drift.blockers, []);
    assert.match(drift.notes.join(), /a runs aaaaaaaaaaaa, not docker.io\/library\/alpine:3's current image \(bbbbbbbbbbbb\): it was pulled but not restarted, or it already runs a newer image/);
    a.pull = "never";
    assert.match(batchChecks(dest, inventory([a]), new Map()).blockers.join(), /held/);
    a.pull = null;
    // any .kube unit, also one that runs none of these images: a warning, never a blocker
    const kube = inventory([a], { kubeUnits: [`${Q}/k/k.kube.disabled`] });
    assert.deepEqual(batchChecks(dest, kube, new Map()), { blockers: [], notes: [] });
    assert.equal(kubeUpdateNote(kube), "Kube units are present (k/k.kube.disabled). Their YAML isn't inspected, so a pod using one of these images isn't restarted; restart it yourself.");
    assert.equal(kubeUpdateNote(inventory([a])), null);
});
