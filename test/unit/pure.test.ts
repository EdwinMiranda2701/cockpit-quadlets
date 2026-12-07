/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * Pure-logic regression tests, run with plain node (it strips the types): `make unit-check`.
 */

import assert from 'node:assert/strict';
import { test } from 'node:test';

import { tildify } from '../../src/lib/format.ts';
import { normalizeImage, withTag } from '../../src/lib/imageref.ts';
import { mountRows } from '../../src/lib/mounts.ts';
import type { MountRow } from '../../src/lib/mounts.ts';

const mountTag = (r: MountRow) => {
    const kind = r.kind === "anonymous volume" ? "anonymous" : r.kind;
    const source = r.source?.replace(/\.volume$/, "");
    return [kind, source, source && r.target ? "→" : null, r.target, r.readOnly ? "(ro)" : null].filter(Boolean).join(" ");
};
import { fileKind, maskLine } from '../../src/lib/secrets.ts';
import type { ImageUpdate, Inventory, Unit, UpdatesReport } from '../../src/lib/types.ts';
import { UnitText, envTokens } from '../../src/lib/unitedit.ts';
import { classify, staleRefs } from '../../src/lib/updates.ts';

const FOLDED = [
    "[Container]",
    "Image=docker.io/library/app:1",
    "Environment=A=1 \\",
    "  B=2",
    "Image=docker.io/library/app:1",
    "Environment=KEEP=me",
    "",
].join("\n");

test("setValue on several entries in a forward loop edits the right lines", () => {
    const t = new UnitText(FOLDED);
    // the first Environment= folds two lines into one, which used to shift every later entry
    for (const e of t.find("Container", "Environment"))
        t.setValue(e, e.value.startsWith("A=1") ? "A=1" : e.value);
    for (const e of t.find("Container", "Image"))
        t.setValue(e, "docker.io/library/app:2");
    assert.equal(t.toString(), [
        "[Container]",
        "Image=docker.io/library/app:2",
        "Environment=A=1",
        "Image=docker.io/library/app:2",
        "Environment=KEEP=me",
        "",
    ].join("\n"));
});

test("entries read before an edit are mapped through it", () => {
    const t = new UnitText(FOLDED);
    const [env, keep] = t.find("Container", "Environment");
    const images = t.find("Container", "Image");
    t.setValue(env, "A=1"); // 2 lines -> 1
    t.setValue(images[1], "x:2"); // read before the fold: must still hit the second Image=
    t.remove(keep);
    assert.equal(t.toString(), "[Container]\nImage=docker.io/library/app:1\nEnvironment=A=1\nImage=x:2\n");
});

test("insert after an entry, then remove it, keeps the order (secrets plan)", () => {
    const t = new UnitText("[Container]\nEnvironment=PASS=x \\\n  USER=y\nImage=a\n");
    const [e] = t.find("Container", "Environment");
    for (const l of ["s1,type=env,target=PASS", "s0"].reverse())
        t.insert("Container", "Secret", l, e);
    t.setValue(e, "USER=y");
    assert.equal(t.toString(), "[Container]\nEnvironment=USER=y\nSecret=s1,type=env,target=PASS\nSecret=s0\nImage=a\n");
});

test("using an entry whose lines were already replaced throws", () => {
    const t = new UnitText("[Container]\nImage=a\n");
    const [e] = t.find("Container", "Image");
    t.setValue(e, "b");
    assert.throws(() => t.setValue(e, "c"), /already changed/);
});

test("envTokens and maskLine follow systemd quoting (mid-word, single, double, unbalanced)", () => {
    assert.deepEqual(
        envTokens('DB_PASSWORD="hunter2" USER=alice').map(({ key, val, raw, unbalanced }) => ({ key, val, raw, unbalanced })),
        [
            { key: "DB_PASSWORD", val: "hunter2", raw: 'DB_PASSWORD="hunter2"', unbalanced: false },
            { key: "USER", val: "alice", raw: "USER=alice", unbalanced: false },
        ],
    );
    assert.deepEqual(
        envTokens('DB_PASSWORD="my secret" \'API_KEY=tok en\' USER=bob').map(({ key, val, unbalanced }) => ({ key, val, unbalanced })),
        [
            { key: "DB_PASSWORD", val: "my secret", unbalanced: false },
            { key: "API_KEY", val: "tok en", unbalanced: false },
            { key: "USER", val: "bob", unbalanced: false },
        ],
    );
    assert.deepEqual(
        envTokens('DB_PASSWORD="unclosed secret').map(({ key, val, unbalanced }) => ({ key, val, unbalanced })),
        [{ key: "DB_PASSWORD", val: "unclosed secret", unbalanced: true }],
    );
    assert.equal(maskLine('Environment=DB_PASSWORD="my secret" USER=alice', "unit"), "Environment=DB_PASSWORD=•••••••• USER=alice");
    assert.equal(maskLine("Environment='PASSWORD=my secret' USER=alice", "unit"), "Environment='PASSWORD=••••••••' USER=alice");
    assert.equal(maskLine('Environment="TOKEN=abc def"', "unit"), 'Environment="TOKEN=••••••••"');
    assert.equal(maskLine('Environment=DB_PASSWORD="unclosed secret', "unit"), "Environment=DB_PASSWORD=••••••••");
    assert.equal(maskLine('Environment=DB_PASSWORD="" USER=alice', "unit"), null);
    assert.equal(fileKind("foo.artifact.before-edit-20261207T000000Z"), "unit");
    assert.equal(fileKind("foo.artifact.disabled"), "unit");
});

test("normalizeImage matches refs.py normalize_image", () => {
    assert.equal(normalizeImage("postgres:16-alpine"), "docker.io/library/postgres:16-alpine");
    assert.equal(normalizeImage("louislam/uptime-kuma:2"), "docker.io/louislam/uptime-kuma:2");
    assert.equal(normalizeImage("docker.io/alpine"), "docker.io/library/alpine:latest");
    assert.equal(normalizeImage("ghcr.io/x/y"), "ghcr.io/x/y:latest");
    assert.equal(normalizeImage("host:5000/x"), "host:5000/x:latest");
    assert.equal(normalizeImage("localhost/x:1"), "localhost/x:1");
    assert.equal(normalizeImage("$MY_IMAGE"), "$MY_IMAGE");
    assert.equal(normalizeImage("app.image"), "app.image");
    assert.equal(withTag("getmeili/meilisearch:v1.55.1", "v1.56.1"), "getmeili/meilisearch:v1.56.1");
});

test("tildify shortens only on a path boundary", () => {
    assert.equal(tildify("/home/ed/.config/containers/systemd", "/home/ed"), "~/.config/containers/systemd");
    assert.equal(tildify("/home/ed", "/home/ed"), "~");
    assert.equal(tildify("/home/edward/data", "/home/ed"), "/home/edward/data");
    assert.equal(tildify("/etc/foo", "/"), "/etc/foo");
    assert.equal(tildify("/var/data", ""), "/var/data");
});


const INV = { quadletDir: "/home/u/.config/containers/systemd", home: "/home/u" };
const mount = (o: Record<string, unknown>) => ({ key: "Volume", raw: "", kind: "bind", path: null, name: null, pattern: null, spelling: null,
                                               start: 0, end: 0, target: null, options: [], readOnly: false, origin: "app/db.container",
                                               originScope: "unit", line: 1, continued: false, ...o });
const unitWith = (o: Record<string, unknown>) => ({ stack: "app", files: [], mounts: [], sections: {}, container: null, ...o }) as unknown as Unit;

test("a volume only the image declares is a row of its own, declared by the image", () => {
    const rows = mountRows(unitWith({
        files: [{ path: INV.quadletDir + "/app/backup", kind: "mount", isDir: true }],
        mounts: [
            mount({ kind: "bind", path: INV.quadletDir + "/app/backup", target: "/backup" }),
            mount({ kind: "bind", path: "/etc/localtime", target: "/etc/localtime", readOnly: true }),
            mount({ kind: "named", name: "pgdata", target: "/var/lib/postgresql", origin: "app/db.container.d/10-data.conf", originScope: "own" }),
        ],
        container: { anonymousVolumes: [{ name: "3e1a5c56972c0123456789", destination: "/var/lib/dbb" }] },
    }), INV);
    assert.deepEqual(rows.map(r => [mountTag(r), r.declaredBy]), [
        ["bind backup/ → /backup", "unit"],
        ["volume pgdata → /var/lib/postgresql", "dropin"],
        ["anonymous 3e1a5c56972c → /var/lib/dbb", "image"],
    ]);
});

test("an anonymous volume the unit file asks for stays declared by the unit file", () => {
    const anon = { anonymousVolumes: [{ name: "aaaaaaaaaaaabbbb", destination: "/cache" }] };
    // Volume=/cache: one row, which gains the volume podman made for it
    const declared = mountRows(unitWith({ mounts: [mount({ kind: "anonymous", target: "/cache" })], container: anon }), INV);
    assert.deepEqual(declared.map(r => [r.source, r.target, r.declaredBy]), [["aaaaaaaaaaaa", "/cache", "unit"]]);
    // not running: the entry is still listed, without a volume
    const stopped = mountRows(unitWith({ mounts: [mount({ kind: "anonymous", target: "/cache" })] }), INV);
    assert.deepEqual(stopped.map(r => [r.source, r.target, r.declaredBy]), [[null, "/cache", "unit"]]);
    // PodmanArgs=-v /cache
    const args = mountRows(unitWith({ sections: { Container: { PodmanArgs: ["-v /cache"] } }, container: anon }), INV);
    assert.deepEqual(args.map(r => r.declaredBy), ["unit"]);
    // a path that merely appears in PodmanArgs= mounts nothing
    const env = mountRows(unitWith({ sections: { Container: { PodmanArgs: ["--env LOG=/cache/log -v /other"] } }, container: anon }), INV);
    assert.deepEqual(env.map(r => r.declaredBy), ["image"]);
    const long = mountRows(unitWith({ sections: { Container: { PodmanArgs: ["--mount type=volume,destination=/cache"] } }, container: anon }), INV);
    assert.deepEqual(long.map(r => r.declaredBy), ["unit"]);
});

test("the old container's anonymous volume is not listed against what the unit file mounts there now", () => {
    // Volume=cache:/cache was added, the service not restarted yet
    const rows = mountRows(unitWith({
        mounts: [mount({ kind: "named", name: "cache", target: "/cache/", readOnly: true })],
        container: { anonymousVolumes: [{ name: "aaaaaaaaaaaabbbb", destination: "/cache" }] },
    }), INV);
    assert.deepEqual(rows.map(r => [mountTag(r), r.declaredBy]), [["volume cache → /cache/ (ro)", "unit"]]);
});

test("a .volume unit is named by its file, and a pod's volume is declared by the pod", () => {
    const pod = unitWith({ type: "pod", file: "web.pod", mounts: [mount({ kind: "anonymous", target: "/shared" })] });
    const rows = mountRows(unitWith({
        pod: "web.pod",
        mounts: [mount({ key: "Mount", kind: "volume-unit", name: "systemd-data", unit: "data.volume", target: "/data" })],
        container: { anonymousVolumes: [{ name: "ccccccccccccdddd", destination: "/shared" }] },
    }), { ...INV, units: [pod] });
    assert.deepEqual(rows.map(r => [mountTag(r), r.unitFile, r.declaredBy, r.origin]), [
        ["volume data → /data", "data.volume", "unit", null],
        ["anonymous cccccccccccc → /shared", null, "pod", "web.pod"],
    ]);
});

// The update report records which local image each Image= pointed to when it was checked; the inventory
// looks it up again on every load (helper.py local_image_ids)
const reported = (ref: string, imageId: string | null) => ({
    ref, name: normalizeImage(ref), units: ["canary/canary.container"], status: "up-to-date", newerMajors: [],
    local: imageId ? { imageId, digests: [], created: null, version: null } : null,
}) as unknown as ImageUpdate;
const reportOf = (...images: ImageUpdate[]) => ({ checkedAt: "2026-12-01T22:20:00Z", durationMs: 1, arch: "amd64", images, errors: [] }) as UpdatesReport;
const canaryRunning = (imageId: string) => unitWith({ rel: "canary/canary.container", image: "alpine:3", pull: null, container: { imageId } });
const invWith = (unit: Unit, imageIds?: Record<string, string | null>) => ({ units: [unit], imageIds }) as unknown as Inventory;

test("gone back by hand after an update: the container runs what its tag points to now, nothing waits for a restart", () => {
    const report = reportOf(reported("alpine:3", "3ea06e4cb95e")); // checked right after the update
    const inv = invWith(canaryRunning("bf8527eb54c3"), { "alpine:3": "bf8527eb54c3" }); // podman tag <old-id> + restart
    assert.deepEqual(classify(report, inv).restartPending, []);
    assert.deepEqual(staleRefs(report, inv), ["alpine:3"]);
});

test("pulled by hand: the tag moved and the container didn't, so it waits for a restart", () => {
    const report = reportOf(reported("alpine:3", "bf8527eb54c3"));
    const inv = invWith(canaryRunning("bf8527eb54c3"), { "alpine:3": "3ea06e4cb95e" });
    assert.deepEqual(classify(report, inv).restartPending.map(r => r.unit.rel), ["canary/canary.container"]);
    assert.deepEqual(staleRefs(report, inv), ["alpine:3"]);
});

test("stopped container with an older image does not wait for a restart", () => {
    const report = reportOf(reported("alpine:3", "bf8527eb54c3"));
    const stopped = unitWith({ rel: "canary/canary.container", image: "alpine:3", pull: null, container: { imageId: "bf8527eb54c3", state: "exited" } });
    const inv = invWith(stopped, { "alpine:3": "3ea06e4cb95e" });
    assert.deepEqual(classify(report, inv).restartPending, []);
});

test("after a pin update, the stale report for the old tag is ignored while rechecking", () => {
    const report = reportOf({
        ...reported("docker.io/library/alpine:3.20.0", "old111111111"),
        units: ["healthy/healthy.container"],
        status: "pin-update",
        availableTag: "3.24.4",
    } as unknown as ImageUpdate);
    const updated = unitWith({
        rel: "healthy/healthy.container",
        image: "docker.io/library/alpine:3.24.4",
        pull: null,
        container: { imageId: "new222222222", state: "running" },
    });
    const inv = invWith(updated, { "docker.io/library/alpine:3.20.0": "old111111111", "docker.io/library/alpine:3.24.4": "new222222222" });
    const c = classify(report, inv);
    assert.deepEqual(c.ready, []);
    assert.deepEqual(c.restartPending, []);
});

test("after a floating update, a stale ready entry whose local image already moved is not shown as ready", () => {
    const report = reportOf({
        ...reported("alpine:3", "old111111111"),
        status: "update",
        available: "3.21.0",
    } as unknown as ImageUpdate);
    const inv = invWith(canaryRunning("new222222222"), { "alpine:3": "new222222222" });
    const c = classify(report, inv);
    assert.deepEqual(c.ready, []);
    assert.deepEqual(c.refreshing.map(e => e.image.ref), ["alpine:3"]);
    assert.deepEqual(c.restartPending, []);
});

test("short name resolved outside docker.io still matches its report entry", () => {
    const report = reportOf({
        ...reported("fedora:40", "old111111111"),
        name: "registry.fedoraproject.org/fedora:40",
        units: ["app/fed.container"],
        status: "update",
        available: "40.1",
    } as unknown as ImageUpdate);
    const unit = unitWith({ rel: "app/fed.container", image: "fedora:40", pull: null, container: { imageId: "old111111111", state: "running" } });
    const inv = invWith(unit, { "fedora:40": "old111111111" });
    const c = classify(report, inv);
    assert.deepEqual(c.ready.map(e => e.image.name), ["registry.fedoraproject.org/fedora:40"]);
});

test("an inventory without the live lookup (an older helper) falls back to the report's record", () => {
    const report = reportOf(reported("alpine:3", "3ea06e4cb95e"));
    const inv = invWith(canaryRunning("bf8527eb54c3"));
    assert.deepEqual(classify(report, inv).restartPending.map(r => r.unit.rel), ["canary/canary.container"]);
    assert.deepEqual(staleRefs(report, inv), []);
});

test("a ref the report never checked is stale; an image that is still not pulled is not", () => {
    const report = reportOf(reported("alpine:3", "bf8527eb54c3"), reported("grafana/grafana:12.4.11", null));
    const inv = invWith(canaryRunning("bf8527eb54c3"),
                        { "alpine:3": "bf8527eb54c3", "grafana/grafana:12.4.11": null, "busybox:1.38.0": "30ecbe150909" });
    assert.deepEqual(staleRefs(report, inv), ["busybox:1.38.0"]);
    assert.deepEqual(staleRefs(null, inv), []);
});

/* ---------- memory and CPU (usagecalc.ts) ---------- */

test('systemctl show output becomes one sample per service', async () => {
    const { parseShow } = await import('../../src/lib/usagecalc.ts');
    const samples = parseShow([
        "Id=forgejo.service", "InvocationID=abc", "MemoryCurrent=169877504", "CPUUsageNSec=16298841000", "",
        "Id=stopped.service", "MemoryCurrent=[not set]", "CPUUsageNSec=[not set]", "",
        "Id=old.service", "MemoryCurrent=18446744073709551615", "CPUUsageNSec=18446744073709551615", "",
    ].join("\n"));
    assert.deepEqual(samples.get("forgejo.service"), { memory: 169877504, cpuNs: 16298841000n, invocation: "abc" });
    assert.deepEqual(samples.get("stopped.service"), { memory: null, cpuNs: null, invocation: "" });
    assert.deepEqual(samples.get("old.service"), { memory: null, cpuNs: null, invocation: "" });
    assert.equal(samples.size, 3);
});

test('CPU load is the CPU time used between two samples, 100% being one core', async () => {
    const { cpuPercent, cpuBetween } = await import('../../src/lib/usagecalc.ts');
    // Restarted and already past the old counter: still no figure, the two readings are of different runs
    assert.equal(cpuBetween({ memory: 1, cpuNs: 1_000_000_000n, invocation: "a" }, { memory: 1, cpuNs: 2_000_000_000n, invocation: "b" }, 5000), null);
    assert.equal(cpuBetween({ memory: 1, cpuNs: 1_000_000_000n, invocation: "a" }, { memory: 1, cpuNs: 2_000_000_000n, invocation: "a" }, 5000), 20);
    assert.equal(cpuBetween(undefined, { memory: 1, cpuNs: 2n, invocation: "a" }, 5000), null);
    assert.equal(cpuPercent(1_000_000_000n, 3_500_000_000n, 5000), 50); // 2.5 s of CPU in 5 s
    assert.equal(cpuPercent(0n, 10_000_000_000n, 5000), 200); // two cores busy
    assert.equal(cpuPercent(5_000_000_000n, 1_000_000n, 5000), null); // restarted: the counter began again
    assert.equal(cpuPercent(undefined, 1n, 5000), null); // no earlier sample
    assert.equal(cpuPercent(1n, null, 5000), null);
    // Past 2^53 ns (104 days of CPU time) the difference is still exact
    assert.equal(cpuPercent(9_007_199_254_740_993n, 9_007_199_254_740_993n + 50_000_000n, 5000), 1);
});

test('a stack is the sum of its services, and has no figure when none of them has one', async () => {
    const { sumUsage } = await import('../../src/lib/usagecalc.ts');
    const usage = new Map([
        ["a.service", { memory: 100, cpu: 1.5 }],
        ["b.service", { memory: 50, cpu: null }],
        ["c.service", { memory: null, cpu: null }],
    ]);
    assert.deepEqual(sumUsage(usage, ["a.service", "b.service", "c.service", "gone.service"]), { memory: 150, cpu: 1.5 });
    assert.deepEqual(sumUsage(usage, ["c.service"]), { memory: null, cpu: null });
    assert.deepEqual(sumUsage(usage, []), { memory: null, cpu: null });
});
