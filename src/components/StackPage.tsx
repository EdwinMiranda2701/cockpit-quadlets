/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * One stack: its units in start order, its files, and what's worth fixing.
 */

import React, { useEffect, useRef, useState } from 'react';

import { Button } from "@patternfly/react-core/dist/esm/components/Button";
import { Card, CardBody, CardHeader, CardTitle } from "@patternfly/react-core/dist/esm/components/Card";
import { DropdownItem } from "@patternfly/react-core/dist/esm/components/Dropdown";
import { Label } from "@patternfly/react-core/dist/esm/components/Label";
import { Tooltip } from "@patternfly/react-core/dist/esm/components/Tooltip";
import { Grid, GridItem } from "@patternfly/react-core/dist/esm/layouts/Grid";
import { FileIcon } from '@patternfly/react-icons/dist/esm/icons/file-icon';
import { FolderIcon } from '@patternfly/react-icons/dist/esm/icons/folder-icon';
import { Table, Tbody, Td, Th, Thead, Tr } from '@patternfly/react-table';

import cockpit from 'cockpit';
import { KebabDropdown } from 'cockpit-components-dropdown';
import { EmptyStatePanel } from "cockpit-components-empty-state.tsx";
import * as timeformat from 'timeformat';

import { containerHealth, healthOf } from '../lib/backend';
import { plural, tildify } from '../lib/format';
import { hardDeps, restartCascade, serviceIndex } from '../lib/graph';
import { isService, portText, stackLabel, startLevels, unitHref } from '../lib/model';
import type { Stack, UnitUpdate } from '../lib/model';
import type { Inventory, OtherFile, Unit } from '../lib/types';
import { cpuText, memoryText, servicesOf, sumUsage, useUsage } from '../lib/usage';
import type { Usage } from '../lib/usage';

import { useActions } from './Actions';
import { CheckList } from './Checks';
import { FileModal, backupLabel } from './FileViews';
import type { OpenFile } from './FileViews';
import { VersionChange } from './Overview';
import { Dot, HealthLabel, PageHeader, UnitLink, ago, useApp, useUnitAction } from './common';

type Action = ReturnType<typeof useUnitAction>;

/* ---------- services in start order: a table with a tree ---------- */

// "Running" plus when and how well; a failed unit says what systemd recorded
const StateCell = ({ unit }: { unit: Unit }) => {
    const h = healthOf(unit);
    const check = containerHealth(unit);
    const when = h === "running" ? ago(unit.systemd?.ActiveEnterEpoch) : h === "failed" || h === "stopped" ? ago(unit.systemd?.StateChangeEpoch) : null;
    const restarts = Number(unit.systemd?.NRestarts ?? 0);
    const details = [
        h === "running" ? when && `since ${when}` : when,
        h === "failed" && unit.systemd?.Result && unit.systemd.Result !== "success" && unit.systemd.Result,
        h === "running" && unit.type === "container" && (check ?? (unit.healthCmd && "health check pending")),
        restarts > 0 && `restarted ${plural(restarts, "time", "times")}`,
    ].filter(Boolean);
    return (
        <>
            <HealthLabel unit={unit} />
            {details.length > 0 && <div className="quadlet-subtle quadlet-small">{details.join(" · ")}</div>}
        </>
    );
};

const ImageCell = ({ unit, update }: { unit: Unit, update: UnitUpdate | undefined }) => {
    const { checkingUpdates } = useApp();
    if (!unit.image)
        return null;
    const img = update?.image;
    const stale = !!update?.stale;
    const name = (img?.name ?? unit.image).replace(/^.*\//, "").replace(/:[^:]*$/, "");
    return (
        <>
            <div className="quadlet-svc-change">
                <span className="quadlet-mono quadlet-ver" title={img?.name ?? unit.image}>{(!stale && img?.current) || unit.image.replace(/^.*[:/]/, "")}</span>
                <VersionChange update={update} />
            </div>
            <div className="quadlet-subtle quadlet-small">
                <span className="quadlet-mono">{name}</span>
                {stale && (checkingUpdates ? " · rechecking…" : " · local image changed")}
                {!stale && update && !update.pending && img?.status === "up-to-date" && " · up to date"}
                {!stale && (img?.status === "error" || img?.status === "skipped") && ` · not checked${img.message ? `: ${img.message}` : ""}`}
                {!stale && img && img.newerMajors.length > 0 && ` · ${img.newerMajors.map(m => m.major).join(", ")} exists`}
            </div>
        </>
    );
};

const ServiceRow = ({ unit, level, above, stack, inventory, update, usage, action }: {
    unit: Unit, level: number, above: number, stack: Stack, inventory: Inventory, update: UnitUpdate | undefined, usage: Usage, action: Action,
}) => {
    const actions = useActions();
    const h = healthOf(unit);
    const generated = h !== "not-generated";
    const running = h === "running" || h === "starting";
    const active = running || h === "exited";
    const failed = h === "failed";
    const index = serviceIndex(inventory);
    // What it needs among services; the networks and volumes it uses are tags
    const needs = hardDeps(unit).map(s => index.get(s))
            .filter((d): d is Unit => !!d && isService(d));
    const cascade = running
        ? restartCascade(inventory, unit).filter(c => healthOf(c) === "running" || healthOf(c) === "starting")
        : [];
    const ports = [...new Set(unit.publishPort.map(portText))];
    const items = [
        ...active
            ? [<DropdownItem key="stop" isDisabled={!generated} onClick={() => action.run("stop", [unit])}>Stop</DropdownItem>]
            : [],
        ...unit.type === "container" && unit.image
            ? [<DropdownItem key="hold" onClick={() => actions.hold(unit, unit.pull !== "never")}>{unit.pull === "never" ? "Unhold updates" : "Hold updates"}</DropdownItem>]
            : [],
        <DropdownItem key="edit" onClick={() => actions.edit(unit)}>Edit unit file</DropdownItem>,
        <DropdownItem key="disable" onClick={() => actions.disable(unit)}>Disable…</DropdownItem>,
    ];
    // The step number and the indent already say it when only one service comes before this one
    const namesNeeds = needs.length > 0 && (above > 1 || needs.some(n => n.stack !== stack.name));
    const restartButton = (
        <Button variant="secondary" size="sm" isDisabled={!generated || action.anyBusy} isLoading={action.isBusy("restart", [unit])}
                onClick={() => action.run("restart", [unit])}>Restart</Button>
    );
    // What needs it restarts with it: said where the click is
    const restart = cascade.length > 0
        ? <Tooltip content={`Also restarts ${cascade.map(c => c.name).join(", ")}`}>{restartButton}</Tooltip>
        : restartButton;
    return (
        <Tr>
            <Td dataLabel="Service">
                {/* Indented under what it needs; the elbow joins it to the rows above */}
                <div className={"quadlet-tree-node" + (level > 0 ? " child" : "")} style={{ "--quadlet-level": Math.min(level, 4) } as React.CSSProperties}>
                    <div className="quadlet-tree-name">
                        <span className="quadlet-step" title={`Starts in step ${level + 1}`}>{level + 1}</span>
                        <Dot health={containerHealth(unit) === "unhealthy" && h === "running" ? "starting" : h} />
                        <UnitLink unit={unit} from={stack.name} />
                    </div>
                    <div className="quadlet-tree-detail">
                        {!generated && <div className="quadlet-danger-text quadlet-mono">{unit.generatorErrors.join("; ").replace(` in ${unit.path}`, "") || "The generator made no service from this file"}</div>}
                        {namesNeeds &&
                            <div className="quadlet-subtle quadlet-small">
                                needs {needs.map((n, i) => <React.Fragment key={n.rel}>{i > 0 && ", "}<UnitLink unit={n} from={stack.name} /></React.Fragment>)}
                            </div>}
                    </div>
                </div>
            </Td>
            <Td dataLabel="State"><StateCell unit={unit} /></Td>
            <Td dataLabel="Image"><ImageCell unit={unit} update={update} /></Td>
            <Td dataLabel="Memory" className="quadlet-usage">{memoryText(usage.memory) ?? <span className="quadlet-subtle">–</span>}</Td>
            <Td dataLabel="CPU" className="quadlet-usage">{cpuText(usage.cpu) ?? <span className="quadlet-subtle">–</span>}</Td>
            <Td dataLabel="Ports" className="quadlet-mono">{ports.length ? ports.map(p => <div key={p} className="quadlet-nowrap-text">{p}</div>) : <span className="quadlet-subtle">—</span>}</Td>
            <Td dataLabel="Actions" className="quadlet-row-actions">
                <div>
                    {active || failed
                        ? restart
                        : <Button variant="secondary" size="sm" isDisabled={!generated || action.anyBusy} isLoading={action.isBusy("start", [unit])}
                                  onClick={() => action.run("start", [unit])}>Start</Button>}
                    <KebabDropdown dropdownItems={items} toggleButtonId={`unit-actions-${unit.name}`} />
                </div>
            </Td>
        </Tr>
    );
};

const DisabledRow = ({ file }: { file: OtherFile }) => {
    const actions = useActions();
    return (
        <Tr>
            <Td dataLabel="Service">
                <div className="quadlet-tree-name quadlet-subtle">
                    <Dot health="off" />{file.name.replace(/\.disabled$/, "")}
                </div>
            </Td>
            <Td dataLabel="State">
                <Label isCompact variant="outline">{file.kind === "masked" ? "masked" : "disabled"}</Label>
                <div className="quadlet-subtle quadlet-small">{file.kind === "masked" ? "symlink to /dev/null" : "renamed to " + file.name}</div>
            </Td>
            <Td /><Td /><Td /><Td />
            <Td dataLabel="Actions" className="quadlet-row-actions">
                <div>
                    {file.kind === "masked"
                        ? <Button variant="secondary" size="sm" onClick={() => actions.unmask(file)}>Unmask…</Button>
                        : <Button variant="secondary" size="sm" onClick={() => actions.enable(file)}>Enable…</Button>}
                </div>
            </Td>
        </Tr>
    );
};

const Services = ({ stack, inventory, updates, action }: { stack: Stack, inventory: Inventory, updates: Map<string, UnitUpdate>, action: Action }) => {
    const usage = useUsage(stack.services.flatMap(servicesOf));
    const levels = startLevels(stack.services);
    const ordered = [...stack.services].sort((a, b) => levels.get(a)! - levels.get(b)! || a.name.localeCompare(b.name));
    const hasDeps = [...levels.values()].some(l => l > 0);
    return (
        <Card className="quadlet-card">
            <CardHeader>
                <CardTitle>
                    <h2 className="quadlet-card-title">
                        Services
                        {hasDeps && <span className="quadlet-subtle quadlet-small">in start order, each under what it needs</span>}
                    </h2>
                </CardTitle>
            </CardHeader>
            {!ordered.length && !stack.disabled.length
                ? <CardBody><EmptyStatePanel title="No services in this stack" /></CardBody>
                : (
                    <Table aria-label="Services in start order" variant="compact" className="quadlet-services-table">
                        <Thead>
                            <Tr>
                                <Th>Service</Th><Th>State</Th><Th>Image</Th>
                                <Th className="quadlet-usage" modifier="nowrap">Memory</Th>
                                <Th className="quadlet-usage" modifier="nowrap" info={{ tooltip: "100% is one CPU core in full use" }}>CPU</Th>
                                <Th>Ports</Th><Th screenReaderText="Actions" />
                            </Tr>
                        </Thead>
                        <Tbody>
                            {ordered.map(u => (
                                <ServiceRow key={u.rel} unit={u} level={levels.get(u)!} stack={stack}
                                            above={ordered.filter(o => levels.get(o)! < levels.get(u)!).length} inventory={inventory}
                                            update={updates.get(u.rel)} usage={sumUsage(usage, servicesOf(u))} action={action} />
                            ))}
                            {stack.disabled.map(o => <DisabledRow key={o.path} file={o} />)}
                        </Tbody>
                    </Table>
                )}
        </Card>
    );
};

/* Networks, volumes and images the stack's files create: what services use, so not rows among them */
const Resources = ({ stack }: { stack: Stack }) => stack.resources.length > 0 && (
    <div className="quadlet-resources">
        <span className="quadlet-subtle">Creates</span>
        {stack.resources.map(u => (
            <a key={u.rel} className="quadlet-chip" href={"#" + cockpit.location.encode(unitHref(u))}
               onClick={ev => { ev.preventDefault(); cockpit.location.go(unitHref(u)) }}>
                <Dot health={healthOf(u)} />
                <span className="quadlet-subtle">{u.type}</span> {u.resourceName ?? u.name}
                {healthOf(u) === "not-generated" && <Label isCompact color="red">not generated</Label>}
            </a>
        ))}
    </div>
);

/* Pulled images waiting for a restart, in one line */
const RestartBanner = ({ stack, action }: { stack: Stack, action: Action }) => {
    if (!stack.restartPending.length)
        return null;
    const waiting = stack.restartPending;
    return (
        <div className="quadlet-restart-bar">
            <span>
                <strong>{waiting.length === 1 ? `${waiting[0].name} has a newer image pulled` : `${waiting.length} services have newer images pulled`}</strong>
                {" · restart to switch from the previous image"}
            </span>
            <Button variant="secondary" size="sm" isDisabled={action.anyBusy} isLoading={action.isBusy("restart", waiting)}
                    onClick={() => action.run("restart", waiting)}>
                Restart {waiting.length === 1 ? waiting[0].name : plural(waiting.length, "service", "services")}
            </Button>
        </div>
    );
};

/* What the stack is waiting for from you: its updates, in one line */
const UpdateBanner = ({ stack, updates }: { stack: Stack, updates: Map<string, UnitUpdate> }) => {
    const actions = useActions();
    if (!stack.updates.length)
        return null;
    return (
        <div className="quadlet-apply-bar">
            <span>
                <strong>{plural(stack.updates.length, "update", "updates")} ready</strong>
                {stack.updates.map(u => {
                    const img = updates.get(u.rel)?.image;
                    const to = img?.status === "pin-update" ? img.availableTag ?? img.available : img?.status === "rebuild" ? "new digest" : img?.available;
                    return <React.Fragment key={u.rel}> · {u.name} <span className="quadlet-mono">{img?.current ?? "?"} → <strong className="quadlet-to">{to ?? "new image"}</strong></span></React.Fragment>;
                })}
            </span>
            <Button variant="primary" size="sm" onClick={() => actions.update(actions.updatesFor(stack.updates))}>Update…</Button>
        </div>
    );
};

interface FileRow { key: string; label: string; open: OpenFile | null; indent: boolean; tag?: React.ReactNode; dir?: boolean }

const shortDate = (iso: string) => timeformat.formatter({ month: "short", day: "numeric" }).format(new Date(iso));

const Files = ({ stack, onOpen }: { stack: Stack, onOpen: (f: OpenFile) => void }) => {
    const actions = useActions();
    const rows: FileRow[] = [];
    const usedBackups = new Set<string>();
    for (const u of [...stack.units].sort((a, b) => a.file.localeCompare(b.file))) {
        rows.push({
            key: u.path,
            label: u.file,
            open: { path: u.path, title: u.file, onEdit: () => actions.edit(u) },
            indent: false,
            ...(u.backups.length && { tag: <span className="quadlet-subtle">{u.backups.length} {u.backups.length === 1 ? "backup" : "backups"}</span> }),
        });
        for (const b of u.backups) {
            usedBackups.add(b.path);
            rows.push({
                key: b.path,
                label: b.label,
                open: {
                    path: b.path,
                    title: `${u.file}: ${b.label}`,
                    backupOf: u.path,
                    ...u.writable && {
                        onRestore: () => actions.restore(b.path, u.path, inv => [inv.units.find(x => x.path === u.path) ?? u], backupLabel(b)),
                    },
                },
                indent: true,
                ...(b.timestamp && { tag: <span className="quadlet-subtle">{shortDate(b.timestamp)}</span> }),
            });
        }
    }
    const backupsByFile = new Map<string, { path: string; name: string }[]>();
    for (const o of stack.files.filter(o => o.kind === "backup")) {
        const target = stack.files.find(t => t.kind !== "backup" && o.name.startsWith(t.name + "."));
        if (target) {
            backupsByFile.set(target.path, [...backupsByFile.get(target.path) ?? [], o]);
            usedBackups.add(o.path);
        }
    }
    for (const o of stack.files.filter(o => o.kind !== "backup")) {
        rows.push({ key: o.path, label: o.name, open: { path: o.path, title: o.name }, indent: false, tag: <span className="quadlet-subtle">{o.kind === "env" ? "environment" : "config"}</span> });
        for (const b of backupsByFile.get(o.path) ?? [])
            rows.push({ key: b.path, label: b.name.slice(o.name.length + 1), open: { path: b.path, title: b.name, backupOf: o.path }, indent: true });
    }
    for (const o of stack.files.filter(o => o.kind === "backup" && !usedBackups.has(o.path)))
        rows.push({ key: o.path, label: o.name, open: { path: o.path, title: o.name }, indent: false, tag: <span className="quadlet-subtle">backup</span> });
    for (const o of stack.disabled)
        rows.push({ key: o.path, label: o.name, open: o.kind === "masked" ? null : { path: o.path, title: o.name }, indent: false, tag: <Label isCompact>{o.kind}</Label> });
    for (const d of stack.dataDirs)
        rows.push({ key: "dir:" + d, label: d + "/", open: null, indent: false, dir: true, tag: <Label isCompact color="yellow">app data</Label> });
    return (
        <Card className="quadlet-card">
            <CardHeader>
                <CardTitle>
                    <h2 className="quadlet-card-title">Files</h2>
                </CardTitle>
            </CardHeader>
            <CardBody>
                <ul className="quadlet-files">
                    {rows.map(r => (
                        <li key={r.key} className={r.indent ? "indent" : undefined}>
                            {r.dir ? <FolderIcon className="quadlet-file-icon" /> : r.indent ? <span className="quadlet-file-icon">↳</span> : <FileIcon className="quadlet-file-icon" />}
                            {r.open ? <Button variant="link" isInline onClick={() => onOpen(r.open!)}>{r.label}</Button> : <span>{r.label}</span>}
                            <span className="quadlet-spacer" />
                            {r.tag}
                        </li>
                    ))}
                </ul>
            </CardBody>
        </Card>
    );
};

/* The badge counts what the stack list's warning label counts (stack.warnings); suggestions stay folded */
const Checks = ({ stack }: { stack: Stack }) => {
    const groups = stack.checks;
    const n = stack.warnings;
    const ref = useRef<HTMLDivElement>(null);
    // The stack list's warning label opens this page at its checks
    useEffect(() => {
        if (cockpit.location.options.section === "checks")
            ref.current?.scrollIntoView({ block: "start" });
    }, []);
    return (
        <Card className="quadlet-card" ref={ref} id="quadlet-stack-checks">
            <CardHeader>
                <CardTitle>
                    <h2 className="quadlet-card-title">
                        Checks
                        {n > 0 && <Label isCompact color="yellow">{plural(n, "warning", "warnings")}</Label>}
                        {stack.suggestions > 0 && <span className="quadlet-subtle quadlet-small">{plural(stack.suggestions, "suggestion", "suggestions")}</span>}
                    </h2>
                </CardTitle>
            </CardHeader>
            <CardBody>
                <CheckList groups={groups} from={stack.name} />
            </CardBody>
        </Card>
    );
};

export const StackPage = ({ stack, inventory, updates }: { stack: Stack, inventory: Inventory, updates: Map<string, UnitUpdate> }) => {
    const action = useUnitAction();
    const [open, setOpen] = useState<OpenFile | null>(null);
    const label = `stack ${stackLabel(stack.name)}`;
    const none = !stack.services.length;
    const activeServices = stack.services.filter(u => {
        const h = healthOf(u);
        return h === "running" || h === "starting" || h === "exited";
    });
    const anyActive = activeServices.length > 0;
    const allActive = !none && activeServices.length === stack.services.length;
    const items = anyActive && !allActive
        ? [<DropdownItem key="start" isDisabled={action.anyBusy} onClick={() => action.run("start", stack.services, label)}>Start all</DropdownItem>]
        : [];
    const summary = [
        stack.services.length > 0 && (stack.running === stack.services.length
            ? `${plural(stack.services.length, "service", "services")} running`
            : `${stack.running} of ${plural(stack.services.length, "service", "services")} running`),
        stack.services.length > 0 && (stack.services.some(u => u.wantedBy.length) ? "starts at boot" : "not started at boot"),
    ].filter(Boolean);
    return (
        <>
            <PageHeader crumbs={[{ label: "Quadlets", href: [] }, { label: stackLabel(stack.name) }]}
                        title={stackLabel(stack.name)}
                        meta={<>
                            {summary.map(t => <React.Fragment key={String(t)}>{t} · </React.Fragment>)}
                            <span className="quadlet-mono">{tildify(stack.name ? `${inventory.quadletDir}/${stack.name}/` : inventory.quadletDir + "/", inventory.home)}</span>
                        </>}
                        actions={<>
                            {anyActive
                                ? <>
                                    <Button variant="secondary" isDisabled={action.anyBusy}
                                            isLoading={action.isBusy("restart", activeServices)}
                                            onClick={() => action.run("restart", activeServices, label)}>
                                        {allActive ? "Restart all" : "Restart running"}
                                    </Button>
                                    <Button variant="secondary" isDisabled={action.anyBusy}
                                            isLoading={action.isBusy("stop", activeServices)}
                                            onClick={() => action.run("stop", activeServices, label)}>Stop all</Button>
                                </>
                                : <Button variant="secondary" isDisabled={none || action.anyBusy}
                                          isLoading={action.isBusy("start", stack.services)}
                                          onClick={() => action.run("start", stack.services, label)}>Start all</Button>}
                            {items.length > 0 && <KebabDropdown dropdownItems={items} toggleButtonId="stack-actions" />}
                        </>} />
            {action.errorAlert}
            <Resources stack={stack} />
            <RestartBanner stack={stack} action={action} />
            <UpdateBanner stack={stack} updates={updates} />
            <Services stack={stack} inventory={inventory} updates={updates} action={action} />
            {stack.checks.length > 0
                ? (
                    <Grid hasGutter md={6}>
                        <GridItem><Files stack={stack} onOpen={setOpen} /></GridItem>
                        <GridItem><Checks stack={stack} /></GridItem>
                    </Grid>
                )
                : <Files stack={stack} onOpen={setOpen} />}
            <FileModal file={open} onClose={() => setOpen(null)} />
        </>
    );
};
