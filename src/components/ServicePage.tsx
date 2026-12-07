/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * One quadlet unit: status, image and update, what it uses and what depends on it; then its unit file,
 * logs, environment, referenced files and backups.
 */

import React, { useCallback, useEffect, useState } from 'react';

import { Alert } from "@patternfly/react-core/dist/esm/components/Alert";
import { Button } from "@patternfly/react-core/dist/esm/components/Button";
import { Card, CardBody } from "@patternfly/react-core/dist/esm/components/Card";
import { DropdownItem } from "@patternfly/react-core/dist/esm/components/Dropdown";
import { ExpandableSection } from "@patternfly/react-core/dist/esm/components/ExpandableSection";
import { Label } from "@patternfly/react-core/dist/esm/components/Label";
import { Popover } from "@patternfly/react-core/dist/esm/components/Popover";
import { Switch } from "@patternfly/react-core/dist/esm/components/Switch";
import { Tab, Tabs, TabTitleText } from "@patternfly/react-core/dist/esm/components/Tabs";
import { ToggleGroup, ToggleGroupItem } from "@patternfly/react-core/dist/esm/components/ToggleGroup";
import { Flex } from "@patternfly/react-core/dist/esm/layouts/Flex";
import { Stack } from "@patternfly/react-core/dist/esm/layouts/Stack";
import { ExternalLinkAltIcon } from '@patternfly/react-icons/dist/esm/icons/external-link-alt-icon';
import { InfoCircleIcon } from '@patternfly/react-icons/dist/esm/icons/info-circle-icon';

import cockpit from 'cockpit';
import { KebabDropdown } from 'cockpit-components-dropdown';
import * as timeformat from 'timeformat';

import { containerHealth, containerLogs, generatedUnit, healthOf, readFile, unitLogs } from '../lib/backend';
import { checkGroups } from '../lib/checks';
import { plural, tildify } from '../lib/format';
import { hardDeps, requiredBy, restartCascade, serviceIndex, softDeps } from '../lib/graph';
import { isService, portText, stackHref, stackLabel, startOrder, unitHref } from '../lib/model';
import type { Stack as StackModel, UnitUpdate } from '../lib/model';
import { mountRows } from '../lib/mounts';
import type { MountRow } from '../lib/mounts';
import { MASK, isSecretKey } from '../lib/secrets';
import type { Backup, Inventory, Unit } from '../lib/types';
import { envTokens } from '../lib/unitedit';
import { shortImage, versionSourceDetail, webLink } from '../lib/updates';

import { useActions } from './Actions';
import { CheckList } from './Checks';
import { BackupView, FileView, Text, backupLabel, useText } from './FileViews';
import { KeepHeight } from './KeepHeight';
import { Dot, HEALTH_TEXT, PageHeader, UnitLink, ago, useApp, useUnitAction } from './common';

/* ---------- summary: is it up, what does it run, what is it wired to ---------- */

const Panel = ({ title, children }: { title: string, children: React.ReactNode }) => (
    <div className="quadlet-panel">
        <h3 className="quadlet-panel-title">{title}</h3>
        {children}
    </div>
);

const Fact = ({ term, children }: { term: string, children: React.ReactNode }) => {
    if (children === null || children === undefined || children === false || children === "")
        return null;
    return <><dt>{term}</dt><dd>{children}</dd></>;
};

/* What a short value doesn't say, behind an icon that is there to be seen */
const Info = ({ label, header, children }: { label: string, header: string, children: React.ReactNode }) => (
    <Popover headerContent={header} bodyContent={children}>
        <Button variant="plain" hasNoPadding className="quadlet-info" aria-label={label} icon={<InfoCircleIcon />} />
    </Popover>
);

const StatePanel = ({ unit }: { unit: Unit }) => {
    const h = healthOf(unit);
    const generated = h !== "not-generated";
    const check = containerHealth(unit);
    const restarts = Number(unit.systemd?.NRestarts ?? 0);
    const since = h === "running" ? ago(unit.systemd?.ActiveEnterEpoch) : h === "failed" || h === "stopped" ? ago(unit.systemd?.StateChangeEpoch) : null;
    return (
        <Panel title="State">
            <div className="quadlet-panel-big"><Dot health={check === "unhealthy" && h === "running" ? "starting" : h} />{HEALTH_TEXT[h]}</div>
            {!generated && unit.generatorErrors.length > 0 &&
                <div className="quadlet-mono quadlet-danger-text">{unit.generatorErrors.join("; ").replace(` in ${unit.path}`, "")}</div>}
            <dl className="quadlet-kv">
                <Fact term="since">{since}</Fact>
                <Fact term="result">{h === "failed" && unit.systemd?.Result !== "success" && unit.systemd?.Result}</Fact>
                <Fact term="health">{unit.type === "container" && generated && (check ?? (unit.healthCmd ? "check pending" : "no health check"))}</Fact>
                <Fact term="restarts">{restarts > 0 && restarts}</Fact>
                <Fact term="at boot">{generated && (unit.wantedBy.length ? `yes (${unit.wantedBy.join(", ")})` : "no")}</Fact>
                {/* Named after the unit, the name says nothing new */}
                <Fact term="container">
                    {unit.container &&
                        <span className="quadlet-mono">{unit.container.name !== unit.name && `${unit.container.name} · `}{unit.container.id}</span>}
                </Fact>
            </dl>
        </Panel>
    );
};

const ImagePanel = ({ unit, update }: { unit: Unit, update: UnitUpdate | undefined }) => {
    const actions = useActions();
    const { checkingUpdates } = useApp();
    if (!unit.image)
        return (
            <Panel title="Creates">
                <div className="quadlet-panel-big quadlet-mono">{unit.resourceName ? `podman ${unit.type} ${unit.resourceName}` : unit.type}</div>
                {unit.description && <div className="quadlet-subtle">{unit.description}</div>}
            </Panel>
        );
    const image = update?.image;
    const stale = !!update?.stale;
    const name = shortImage(image?.name ?? unit.image).replace(/:[^:/]*$/, "");
    const held = unit.pull === "never";
    const to = image?.status === "pin-update" ? image.availableTag ?? image.available : image?.available;
    const version = stale ? null : (image?.local?.version ?? image?.remote?.version);
    const from = versionSourceDetail(version, image?.tagKind);
    return (
        <Panel title="Image">
            <div className="quadlet-panel-big quadlet-mono">
                <span title={image?.name ?? unit.image}>{name}</span>
                <span className="quadlet-ver">{(!stale && image?.current) || unit.image.replace(/^.*[:/]/, "")}</span>
                {held && <Label isCompact variant="outline">held</Label>}
            </div>
            <dl className="quadlet-kv">
                {update?.pending && image
                    ? (
                        <Fact term="available">
                            <strong className="quadlet-mono quadlet-to">{image.status === "rebuild" ? "rebuild" : to ?? "new image"}</strong>
                            {image.bump && image.bump !== "unknown" && image.bump !== "rebuild" && ` ${image.bump}`}
                            {image.status === "pin-update" && <> · exact pin, changes <span className="quadlet-mono">Image=</span></>}
                            {image.status === "rebuild" && image.remote?.created && ` of ${timeformat.date(new Date(image.remote.created))}`}
                            {webLink(image.links.releases) &&
                                <> · <a href={image.links.releases} target="_blank" rel="noopener noreferrer">Release notes <ExternalLinkAltIcon className="quadlet-ext-icon" /></a></>}
                        </Fact>
                    )
                    : (
                        <Fact term="updates">
                            {stale
                                ? (checkingUpdates ? "rechecking…" : "local image changed since last check")
                                : image ? (image.status === "up-to-date" ? "up to date" : image.message ?? "not checked") : "not checked yet"}
                            {!stale && image?.status === "up-to-date" && version && from &&
                                <Info label="How the version was found" header={`Version ${version.version}`}>{from}</Info>}
                        </Fact>
                    )}
                <Fact term="policy">
                    {unit.type === "container" && (held
                        ? <><span className="quadlet-mono">Pull=never</span> · <Button variant="link" isInline onClick={() => actions.hold(unit, false)}>Unhold…</Button></>
                        : <>
                            {image?.tag ? <>follows <span className="quadlet-mono">:{image.tag}</span></> : "updates with its tag"}
                            {image?.isDatabase && (image.tagKind === "floating" || image.tagKind === "latest") && " (a database: consider holding it)"}
                            {" · "}<Button variant="link" isInline onClick={() => actions.hold(unit, true)}>Hold…</Button>
                        </>)}
                </Fact>
                <Fact term="newer major">{image && image.newerMajors.length > 0 && <>{image.newerMajors.map(m => m.newest).join(", ")}, not followed by <span className="quadlet-mono">:{image.tag}</span></>}</Fact>
            </dl>
            {update?.pending && !update.held &&
                <Button variant="primary" size="sm" className="quadlet-panel-action" onClick={() => actions.update(actions.updatesFor([unit]))}>Update…</Button>}
        </Panel>
    );
};

const KIND_TEXT: Partial<Record<MountRow["kind"], string>> = { other: "other mount", invalid: "not a valid source" };

/* Where each mount comes from is a column, so a volume the image brings along explains itself */
const MountTable = ({ mounts, from, unitOf }: { mounts: MountRow[], from: string, unitOf: (file: string) => Unit | undefined }) => (
    <div>
        <h3 className="quadlet-section-title">Storage · {plural(mounts.length, "mount", "mounts")}</h3>
        <table className="quadlet-mounts">
            <thead>
                <tr><th scope="col">in container</th><th scope="col">source</th><th scope="col">declared by</th></tr>
            </thead>
            <tbody>
                {mounts.map((m, i) => (
                    <tr key={i}>
                        <td className="quadlet-mono">{m.target ?? <span className="quadlet-subtle">—</span>}</td>
                        <td>
                            {m.unitFile && unitOf(m.unitFile)
                                ? <><UnitLink unit={unitOf(m.unitFile)!} from={from} />{" "}</>
                                : m.source && <span className="quadlet-mono">{m.source} </span>}
                            <span className="quadlet-subtle">{KIND_TEXT[m.kind] ?? m.kind}{m.readOnly && ", read-only"}</span>
                        </td>
                        <td>
                            {m.declaredBy === "unit" && "unit file"}
                            {m.declaredBy === "dropin" && <span className="quadlet-mono" title={m.origin ?? undefined}>{m.origin?.replace(/^.*\//, "") ?? "drop-in"}</span>}
                            {m.declaredBy === "pod" && (m.origin && unitOf(m.origin) ? <UnitLink unit={unitOf(m.origin)!} from={from} /> : "pod")}
                            {m.declaredBy === "image" && "image"}
                        </td>
                    </tr>
                ))}
            </tbody>
        </table>
    </div>
);

const WiringPanel = ({ unit, inventory, mounts, onShowStorage }: {
    unit: Unit, inventory: Inventory, mounts: MountRow[], onShowStorage: () => void,
}) => {
    const index = serviceIndex(inventory);
    const box = (s: string) => {
        const u = index.get(s);
        return <span key={s} className="quadlet-wire-box">{u ? <UnitLink unit={u} from={unit.stack} plain /> : <span className="quadlet-mono">{s}</span>}</span>;
    };
    // The units behind Network=x.network and Volume=x.volume: the ones it depends on, else any of that name
    const unitOf = (file: string) => [...hardDeps(unit), ...softDeps(unit)].map(s => index.get(s)).find(d => d?.file === file) ??
        inventory.units.find(u => u.file === file);
    const networks = unit.network.map(n => n.split(":")[0]);
    // A network or volume unit it requires is linked from the network row or the storage tab
    const shownBelow = (s: string) => {
        const d = index.get(s);
        return !!d && unitOf(d.file) === d &&
            ((d.type === "network" && networks.includes(d.file)) || (d.type === "volume" && mounts.some(m => m.unitFile === d.file)));
    };
    const h = healthOf(unit);
    const needs = hardDeps(unit).filter(s => !shownBelow(s));
    const dependents = requiredBy(inventory, unit);
    const cascade = (h === "running" || h === "starting")
        ? restartCascade(inventory, unit).filter(c => healthOf(c) === "running" || healthOf(c) === "starting")
        : [];
    const wants = softDeps(unit).filter(s => !shownBelow(s));
    const ports = [...new Set(unit.publishPort.map(portText))];
    const aliases = unit.sections.Container?.NetworkAlias ?? [];
    return (
        <Panel title="Wiring">
            {/* what it needs → this unit → what needs it */}
            {needs.length + dependents.length > 0 &&
                <div className="quadlet-wire">
                    {needs.length > 0 && <>{needs.map(box)}<span aria-label="needed by">→</span></>}
                    <span className="quadlet-wire-box me">{unit.name}</span>
                    {dependents.length > 0 && <><span aria-label="needed by">→</span>{dependents.map(u => box(u.service))}</>}
                </div>}
            <dl className="quadlet-kv">
                <Fact term="restart">{cascade.length > 0 && `also restarts ${cascade.map(c => c.name).join(", ")}`}</Fact>
                <Fact term="wants">{wants.length > 0 && wants.map(box)}</Fact>
                <Fact term="ports">{ports.length > 0 && <span className="quadlet-mono">{ports.join(", ")}</span>}</Fact>
                <Fact term="network">
                    {networks.length > 0 &&
                        <>
                            {networks.map((n, i) => {
                                const net = unitOf(n);
                                return <React.Fragment key={n}>{i > 0 && ", "}{net ? <UnitLink unit={net} from={unit.stack} /> : <span className="quadlet-mono">{n}</span>}</React.Fragment>;
                            })}
                            {aliases.length > 0 && <span className="quadlet-mono">{aliases.map(a => ` · alias ${a}`)}</span>}
                        </>}
                </Fact>
                <Fact term="storage">
                    {mounts.length > 0 && (
                        <Button variant="link" isInline onClick={onShowStorage}>
                            {plural(mounts.length, "mount", "mounts")}
                        </Button>
                    )}
                </Fact>
                <Fact term="log driver">{unit.logDriver && <span className="quadlet-mono">{unit.logDriver}</span>}</Fact>
            </dl>
        </Panel>
    );
};

/* ---------- tabs ---------- */

const UnitFileTab = ({ unit, home }: { unit: Unit, home: string }) => {
    const { rev } = useApp();
    const generated = healthOf(unit) !== "not-generated";
    const [mode, setMode] = useState<"source" | "generated">("source");
    const gen = useText(() => mode === "generated" && generated ? generatedUnit(unit.service) : Promise.resolve(null),
                        `${unit.service}:${mode}:${generated}`, undefined, rev);
    return (
        <Stack hasGutter>
            <Flex alignItems={{ default: "alignItemsCenter" }}>
                <ToggleGroup aria-label="Unit file view" isCompact>
                    <ToggleGroupItem text="Source" isSelected={mode === "source"} onChange={() => setMode("source")} />
                    <ToggleGroupItem text="Generated service" isSelected={mode === "generated"} onChange={() => setMode("generated")} />
                </ToggleGroup>
                <span className="quadlet-subtle quadlet-small quadlet-mono">{mode === "source" ? tildify(unit.path, home) : unit.service}</span>
            </Flex>
            {mode === "source"
                ? <FileView path={unit.path} />
                : generated
                    ? <Text state={gen} />
                    : <Alert variant="danger" isInline title="The quadlet generator did not produce a service for this file">
                        {unit.generatorErrors.map(e => <div key={e} className="quadlet-mono">{e.replace(` in ${unit.path}`, "")}</div>)}
                    </Alert>}
        </Stack>
    );
};

const FILE_LOG_DRIVERS = ["json-file", "k8s-file"];
// The last lines are read again this often while the Logs tab is open
const LOG_RELOAD_MS = 5000;

const LogsTab = ({ unit }: { unit: Unit }) => {
    // File-based log drivers never reach the journal: it then only has systemd's own messages
    const fileDriver = FILE_LOG_DRIVERS.includes(unit.logDriver ?? "");
    const container = unit.container?.name;
    const journal = useText(() => unitLogs(unit.service), unit.service, LOG_RELOAD_MS);
    const podman = useText(() => container && (fileDriver || journal.value === "")
        ? containerLogs(container)
        : Promise.resolve(null), `${container}:${fileDriver}:${journal.value === ""}`, LOG_RELOAD_MS);

    if (!fileDriver && journal.value !== "")
        return (
            <Stack hasGutter>
                <small className="quadlet-subtle">Recent lines from the journal · refreshes every 5 s</small>
                <Text state={journal} follow />
            </Stack>
        );
    return (
        <Stack hasGutter>
            {container &&
                <>
                    <small className="quadlet-subtle">
                        Container output from <span className="quadlet-mono">podman logs {container}</span>
                        {fileDriver ? ` (LogDriver=${unit.logDriver} doesn't write to the journal)` : " (the journal has nothing for this unit)"}
                        {" · refreshes every 5 s"}
                    </small>
                    <Text state={podman} empty="No output." follow />
                </>}
            {fileDriver &&
                <ExpandableSection toggleText="systemd messages from the journal">
                    <Text state={journal} empty="Nothing in the journal." follow />
                </ExpandableSection>}
            {!container && !fileDriver && <Text state={journal} empty="Nothing in the journal for this unit." follow />}
        </Stack>
    );
};

const parseEnv = (lines: string[]) => lines.flatMap(envTokens)
        .filter(t => t.key !== "")
        .map(t => [t.key, t.val] as [string, string]);

const EnvTable = ({ vars, reveal }: { vars: [string, string][], reveal: boolean }) => (
    <dl className="quadlet-env">
        {vars.map(([k, v], i) => (
            <React.Fragment key={k + i}>
                <dt className="quadlet-mono">{k}</dt>
                <dd className="quadlet-mono">{isSecretKey(k) && !reveal ? MASK : v}</dd>
            </React.Fragment>
        ))}
    </dl>
);

const EnvFile = ({ path, reveal, onSecret }: { path: string, reveal: boolean, onSecret: (path: string, has: boolean) => void }) => {
    const { rev } = useApp();
    const state = useText(() => readFile(path), path, undefined, rev);
    const vars = (state.value ?? "").split("\n").map(l => l.trim())
            .filter(l => l && !l.startsWith("#") && l.includes("="))
            .map(l => l.replace(/^export\s+/, ""))
            .map(l => [l.slice(0, l.indexOf("=")), l.slice(l.indexOf("=") + 1)] as [string, string]);
    const hasSecret = vars.some(([k]) => isSecretKey(k));
    useEffect(() => { onSecret(path, hasSecret) }, [path, hasSecret, onSecret]);
    if (state.error || state.value === undefined)
        return <Text state={state} />;
    return <EnvTable vars={vars} reveal={reveal} />;
};

const EnvironmentTab = ({ unit, inventory }: { unit: Unit, inventory: Inventory }) => {
    const [reveal, setReveal] = useState(false);
    const [secretsByFile, setSecretsByFile] = useState<Record<string, boolean>>({});
    const onSecret = useCallback((path: string, has: boolean) => {
        setSecretsByFile(m => m[path] === has ? m : { ...m, [path]: has });
    }, []);
    const vars = parseEnv(unit.sections.Container?.Environment ?? []);
    const secrets = unit.sections.Container?.Secret ?? [];
    const envFiles = unit.files.filter(f => f.kind === "env" && f.path);
    const anySecrets = vars.some(([k]) => isSecretKey(k)) || envFiles.some(f => f.exists && !!secretsByFile[f.path!]);
    return (
        <Stack hasGutter>
            {anySecrets && <Switch id={`reveal-${unit.rel}`} label="Show secret values" isChecked={reveal} onChange={(_ev, v) => setReveal(v)} />}
            {vars.length > 0 && <><h3 className="quadlet-section-title">Environment=</h3><EnvTable vars={vars} reveal={reveal} /></>}
            {secrets.length > 0 &&
                <>
                    <h3 className="quadlet-section-title">Podman secrets</h3>
                    <ul className="quadlet-mono">{secrets.map(s => <li key={s}>{s}</li>)}</ul>
                </>}
            {envFiles.map(f => (
                <React.Fragment key={f.path}>
                    <h3 className="quadlet-section-title">EnvironmentFile= <span className="quadlet-mono quadlet-subtle">{tildify(f.path!, inventory.home)}</span></h3>
                    {f.exists ? <EnvFile path={f.path!} reveal={reveal} onSecret={onSecret} /> : <Alert variant="warning" isInline isPlain title="File does not exist" />}
                </React.Fragment>
            ))}
            {!vars.length && !secrets.length && !envFiles.length && <p className="quadlet-subtle">No environment set in the unit.</p>}
        </Stack>
    );
};

const StorageAndFilesTab = ({ unit, inventory, mounts, files }: {
    unit: Unit, inventory: Inventory, mounts: MountRow[], files: Unit["files"],
}) => {
    const actions = useActions();
    const index = serviceIndex(inventory);
    const unitOf = (file: string) => [...hardDeps(unit), ...softDeps(unit)].map(s => index.get(s)).find(d => d?.file === file) ??
        inventory.units.find(u => u.file === file);
    const viewable = files.filter(f => f.exists && !f.isDir);
    const [chosen, setSelected] = useState(viewable[0]?.path ?? null);
    // A file that is gone (or none existed when the tab opened) falls back to the first one there now
    const selected = viewable.some(f => f.path === chosen) ? chosen : viewable[0]?.path ?? null;
    const dropin = inventory.dropins.find(d => d.path === selected && !d.masked);
    return (
        <Stack hasGutter>
            {mounts.length > 0 && <MountTable mounts={mounts} from={unit.stack} unitOf={unitOf} />}
            {files.length > 0 && (
                <>
                    {mounts.length > 0 && <h3 className="quadlet-section-title">Referenced files</h3>}
                    <ul className="quadlet-files">
                        {files.map(f => (
                            <li key={f.path}>
                                <span className="quadlet-file-icon">{f.isDir ? "▣" : "▤"}</span>
                                {f.exists && !f.isDir
                                    ? <Button variant="link" isInline onClick={() => setSelected(f.path)}>{tildify(f.path!, inventory.home)}</Button>
                                    : <span className="quadlet-mono">{tildify(f.path!, inventory.home)}{f.isDir ? "/" : ""}</span>}
                                <span className="quadlet-spacer" />
                                <span className="quadlet-subtle quadlet-small">
                                    {f.kind === "dropin" ? "drop-in" : f.kind === "mount" ? `mounted at ${f.target ?? "?"}${f.readOnly ? " (ro)" : ""}` : f.key}
                                    {!f.exists && " · missing"}
                                </span>
                            </li>
                        ))}
                    </ul>
                    {selected && dropin &&
                        <Flex alignItems={{ default: "alignItemsCenter" }}>
                            <span className="quadlet-subtle quadlet-small">
                                Drop-in for {dropin.appliesTo.length === 1 ? "this unit" : `${dropin.appliesTo.length} units: ${dropin.appliesTo.map(p => p.slice(p.lastIndexOf("/") + 1)).join(", ")}`}
                            </span>
                            <span className="quadlet-spacer" />
                            <Button variant="secondary" size="sm" isDisabled={!dropin.writable} onClick={() => actions.editDropin(dropin.path)}>Edit</Button>
                        </Flex>}
                    {selected && <FileView path={selected} />}
                </>
            )}
        </Stack>
    );
};

const HistoryTab = ({ unit, inventory }: { unit: Unit, inventory: Inventory }) => {
    const actions = useActions();
    const entries: { backup: Backup; of: string }[] = [
        ...unit.backups.map(b => ({ backup: b, of: unit.path })),
        ...unit.files.flatMap(f => f.backups.map(b => ({ backup: b, of: f.path! }))),
    ];
    const [selected, setSelected] = useState(entries[0]?.backup.path ?? null);
    // A pruned backup (or none when the tab opened) falls back to the newest one there now
    const current = entries.find(e => e.backup.path === selected) ?? entries[0];
    if (!entries.length)
        return <p className="quadlet-subtle">No backup copies of this unit or its files. Backups appear here once edits are made through this page.</p>;
    const dropin = current ? inventory.dropins.find(d => d.path === current.of) : undefined;
    const canRestore = !!current && (current.of === unit.path
        ? unit.writable
        : dropin
            ? dropin.writable
            : current.of.startsWith(inventory.home.replace(/\/+$/, "") + "/"));
    const unitsOf = (inv: Inventory) => {
        if (!current)
            return [];
        if (current.of === unit.path)
            return [inv.units.find(u => u.path === unit.path) ?? unit];
        const d = inv.dropins.find(x => x.path === current.of);
        if (d)
            return inv.units.filter(u => d.appliesTo.includes(u.path));
        const sharers = inv.units.filter(u => u.files.some(f => f.path === current.of));
        return sharers.length ? sharers : [inv.units.find(u => u.path === unit.path) ?? unit];
    };
    return (
        <Stack hasGutter>
            <ul className="quadlet-files">
                {entries.map(({ backup, of }) => (
                    <li key={backup.path} className={backup.path === current?.backup.path ? "selected" : undefined}>
                        <Button variant="link" isInline onClick={() => setSelected(backup.path)}>{backupLabel(backup)}</Button>
                        <span className="quadlet-spacer" />
                        <span className="quadlet-subtle quadlet-small quadlet-mono">{of.startsWith(inventory.quadletDir + "/") ? of.slice(inventory.quadletDir.length + 1) : tildify(of, inventory.home)}</span>
                    </li>
                ))}
            </ul>
            {current && (
                <BackupView backup={current.backup.path} current={current.of}
                    {...canRestore && { onRestore: () => actions.restore(current.backup.path, current.of, unitsOf, backupLabel(current.backup)) }} />
            )}
        </Stack>
    );
};

/* ---------- sibling switcher: jump between units in the same stack ---------- */

const SiblingBar = ({ stack, current }: { stack: StackModel, current: Unit }) => {
    if (stack.units.length <= 1)
        return null;
    const ordered = [...startOrder(stack.services), ...[...stack.resources].sort((a, b) => a.name.localeCompare(b.name))];
    return (
        <nav className="quadlet-sibling-bar" aria-label={`Units in ${stackLabel(stack.name)}`}>
            <span className="quadlet-sibling-label">{stackLabel(stack.name)}</span>
            {ordered.map(u => {
                const h = healthOf(u);
                const active = u.rel === current.rel;
                return (
                    <a key={u.rel}
                       href={"#" + cockpit.location.encode(unitHref(u))}
                       title={`${u.name} (${HEALTH_TEXT[h]})`}
                       aria-current={active ? "page" : undefined}
                       className={"quadlet-sibling-pill" + (active ? " active" : "")}
                       onClick={ev => { ev.preventDefault(); if (!active) cockpit.location.go(unitHref(u)); }}>
                        <Dot health={containerHealth(u) === "unhealthy" && h === "running" ? "starting" : h} />
                        {u.name}
                        {u.type !== "container" && <span className="quadlet-type">.{u.type}</span>}
                    </a>
                );
            })}
        </nav>
    );
};

/* ---------- page ---------- */

export const ServicePage = ({ unit, stack, inventory, update, initialTab }: {
    unit: Unit, stack: StackModel, inventory: Inventory, update: UnitUpdate | undefined, initialTab?: string | undefined,
}) => {
    const action = useUnitAction();
    const actions = useActions();
    const h = healthOf(unit);
    const generated = h !== "not-generated";
    const mounts = mountRows(unit, inventory);
    // Avoid duplicating directory mounts already in the mount table, while keeping bind-mounted files viewable
    const otherFiles = unit.files.filter(f => f.path && f.kind !== "env" && !(mounts.length > 0 && f.kind === "mount" && f.isDir));
    const storageCount = mounts.length + otherFiles.length;
    const backups = unit.backups.length + unit.files.reduce((n, f) => n + f.backups.length, 0);
    // Services open on Logs when generated so output is immediately visible; resources and ungenerated units open on their file
    const defaultTab = generated && isService(unit) ? "logs" : "file";
    const availableTabs = [
        ...generated ? ["logs"] : [],
        "file",
        ...storageCount > 0 ? ["files"] : [],
        ...unit.type === "container" ? ["env"] : [],
        ...backups > 0 ? ["history"] : [],
    ];
    const [tab, setTab] = useState<string | number>(() => initialTab ?? defaultTab);
    useEffect(() => {
        if (initialTab)
            setTab(initialTab);
    }, [initialTab]);
    const activeTab = availableTabs.includes(String(tab)) ? String(tab) : defaultTab;
    const checks = checkGroups([unit]);
    const items = [
        ...unit.type === "container" && unit.image
            ? [<DropdownItem key="hold" onClick={() => actions.hold(unit, unit.pull !== "never")}>{unit.pull === "never" ? "Unhold updates" : "Hold updates"}</DropdownItem>]
            : [],
        h === "masked" && unit.systemd?.LoadState === "masked"
            ? <DropdownItem key="unmask" onClick={() => actions.systemdUnmask(unit)}>Unmask</DropdownItem>
            : <DropdownItem key="disable" onClick={() => actions.disable(unit)}>Disable…</DropdownItem>,
    ];
    const active = h === "running" || h === "starting" || h === "exited";
    const failed = h === "failed";
    return (
        <>
            <PageHeader crumbs={[{ label: "Quadlets", href: [] }, { label: stackLabel(unit.stack), href: stackHref(unit.stack) }, { label: unit.name }]}
                        title={<>{unit.name}{unit.type !== "container" && <span className="quadlet-type">.{unit.type}</span>}</>}
                        meta={<>{unit.description && `${unit.description} · `}<span className="quadlet-mono">{unit.file} → {generated ? unit.service : "no service"}</span></>}
                        actions={<>
                            <Button variant="secondary" onClick={() => actions.edit(unit)}>Edit unit file</Button>
                            {active && <>
                                <Button variant="secondary" isDisabled={!generated || action.anyBusy} isLoading={action.isBusy("restart", [unit])}
                                        onClick={() => action.run("restart", [unit])}>Restart</Button>
                                <Button variant="secondary" isDisabled={action.anyBusy} isLoading={action.isBusy("stop", [unit])}
                                        onClick={() => action.run("stop", [unit])}>Stop</Button>
                            </>}
                            {failed &&
                                <Button variant="secondary" isDisabled={!generated || action.anyBusy} isLoading={action.isBusy("restart", [unit])}
                                        onClick={() => action.run("restart", [unit])}>Restart</Button>}
                            {!active && !failed &&
                                <Button variant="secondary" isDisabled={!generated || action.anyBusy} isLoading={action.isBusy("start", [unit])}
                                        onClick={() => action.run("start", [unit])}>Start</Button>}
                            <KebabDropdown dropdownItems={items} toggleButtonId="unit-actions" />
                        </>} />
            <SiblingBar stack={stack} current={unit} />
            {action.errorAlert}
            <div className="quadlet-panels">
                <StatePanel unit={unit} />
                <ImagePanel unit={unit} update={update} />
                <WiringPanel unit={unit} inventory={inventory} mounts={mounts} onShowStorage={() => setTab("files")} />
            </div>
            {checks.length > 0 &&
                <Card className="quadlet-card quadlet-unit-checks">
                    <CardBody><CheckList groups={checks} from={unit.stack} single /></CardBody>
                </Card>}
            <Card className="quadlet-card">
                <Tabs activeKey={activeTab} onSelect={(_ev, k) => setTab(k)} aria-label="Unit details" className="quadlet-card-tabs">
                    {generated && <Tab eventKey="logs" title={<TabTitleText>Logs</TabTitleText>} />}
                    <Tab eventKey="file" title={<TabTitleText>Unit file</TabTitleText>} />
                    {storageCount > 0 && <Tab eventKey="files" title={<TabTitleText>Storage &amp; files <Label isCompact>{storageCount}</Label></TabTitleText>} />}
                    {unit.type === "container" && <Tab eventKey="env" title={<TabTitleText>Environment</TabTitleText>} />}
                    {backups > 0 && <Tab eventKey="history" title={<TabTitleText>History <Label isCompact>{backups}</Label></TabTitleText>} />}
                </Tabs>
                <CardBody>
                    <KeepHeight>
                        {activeTab === "logs" && <LogsTab unit={unit} />}
                        {activeTab === "file" && <UnitFileTab unit={unit} home={inventory.home} />}
                        {activeTab === "files" && <StorageAndFilesTab unit={unit} inventory={inventory} mounts={mounts} files={otherFiles} />}
                        {activeTab === "env" && <EnvironmentTab unit={unit} inventory={inventory} />}
                        {activeTab === "history" && <HistoryTab unit={unit} inventory={inventory} />}
                    </KeepHeight>
                </CardBody>
            </Card>
        </>
    );
};
