/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * The first view: one row per stack, with a line per service (state, version, what an update would bring) and
 * the stack's memory and CPU. A stack that is waiting for something comes first, with the reason and its
 * action on a line under it. Updates and checks are done on the stack's own page.
 */

import React, { useMemo, useState } from 'react';

import { Alert } from "@patternfly/react-core/dist/esm/components/Alert";
import { Button } from "@patternfly/react-core/dist/esm/components/Button";
import { Card } from "@patternfly/react-core/dist/esm/components/Card";
import { DropdownItem } from "@patternfly/react-core/dist/esm/components/Dropdown";
import { ExpandableSection } from "@patternfly/react-core/dist/esm/components/ExpandableSection";
import { Label } from "@patternfly/react-core/dist/esm/components/Label";
import { SearchInput } from "@patternfly/react-core/dist/esm/components/SearchInput";
import { ToggleGroup, ToggleGroupItem } from "@patternfly/react-core/dist/esm/components/ToggleGroup";
import { Toolbar, ToolbarContent, ToolbarItem } from "@patternfly/react-core/dist/esm/components/Toolbar";
import { Tooltip } from "@patternfly/react-core/dist/esm/components/Tooltip";
import { ArrowRightIcon } from '@patternfly/react-icons/dist/esm/icons/arrow-right-icon';
import { ExclamationTriangleIcon } from '@patternfly/react-icons/dist/esm/icons/exclamation-triangle-icon';
import { ExternalLinkAltIcon } from '@patternfly/react-icons/dist/esm/icons/external-link-alt-icon';
import { InfoCircleIcon } from '@patternfly/react-icons/dist/esm/icons/info-circle-icon';
import { Table, Tbody, Td, Th, Thead, Tr } from '@patternfly/react-table';

import cockpit from 'cockpit';
import { KebabDropdown } from 'cockpit-components-dropdown';
import { EmptyStatePanel } from "cockpit-components-empty-state.tsx";
import * as timeformat from 'timeformat';

import { containerHealth, healthOf } from '../lib/backend';
import { plural, tildify } from '../lib/format';
import { hostNotices, stackGroup, stackHref, stackLabel, unitHref } from '../lib/model';
import type { HostNotice, Stack, StackGroup, UnitUpdate } from '../lib/model';
import type { Inventory, Unit } from '../lib/types';
import { releaseLink } from '../lib/updates';
import { cpuText, memoryText, servicesOf, sumUsage, useUsage } from '../lib/usage';
import type { Usage } from '../lib/usage';

import { cleanItems, useActions } from './Actions';
import { SEVERITY_ICON } from './Checks';
import { Dot, PageHeader, StackLink, UnitLink, ago, useUnitAction } from './common';
import type { UpdatesState } from './common';

type Filter = "all" | "attention" | "updates" | "warnings" | "stopped";
type Action = ReturnType<typeof useUnitAction>;

const go = (href: string[], options?: Record<string, string>) => (ev: React.MouseEvent) => {
    ev.preventDefault();
    cockpit.location.go(href, options);
};

/* ---------- one service: name | version | what changes or what is wrong ---------- */

const NEW_DIGEST = "Same tag, newer digest: the registry has a newer build of the image this tag names";

const externalLabelProps = (href: string) => ({
    isClickable: true,
    render: ({ className, content, componentRef }: { className: string; content: React.ReactNode; componentRef: React.Ref<HTMLAnchorElement> }) => (
        <a ref={componentRef} href={href} target="_blank" rel="noopener noreferrer" className={className}>{content}</a>
    ),
});

/* What an update would bring, as a blue label; a held unit says so instead. The stack and service pages
 * use this; the stack list says the same in plain text (QuietChange), since it has a line for every service. */
export const VersionChange = ({ update }: { update: UnitUpdate | undefined }) => {
    if (!update?.pending)
        return update?.held ? <Label isCompact variant="outline">held</Label> : null;
    const { image, held } = update;
    const to = image.status === "pin-update" ? image.availableTag ?? image.available : image.available;
    const notes = releaseLink(image);
    if (held) {
        const text = `held${to ? ` · ${to} available` : ""}`;
        return (
            <Tooltip content={`Pull=never: updates leave it alone until it is unheld${notes ? ` · Open ${notes.label.toLowerCase()}` : ""}`}>
                <Label isCompact variant="outline" {...notes && externalLabelProps(notes.href)}>
                    {text}{notes && <> <ExternalLinkAltIcon className="quadlet-ext-icon" /></>}
                </Label>
            </Tooltip>
        );
    }
    const labelText = image.status === "rebuild" ? "new digest" : to ?? "new image";
    const mainLabel = (
        <Label isCompact color="blue" icon={<ArrowRightIcon />} {...notes && externalLabelProps(notes.href)}>
            {labelText}{notes && <> <ExternalLinkAltIcon className="quadlet-ext-icon" /></>}
        </Label>
    );
    const tip = image.status === "rebuild"
        ? (notes ? `${NEW_DIGEST} · Open ${notes.label.toLowerCase()}` : NEW_DIGEST)
        : (notes ? `Open ${notes.label.toLowerCase()}` : null);
    return (
        <>
            {tip ? <Tooltip content={tip}>{mainLabel}</Tooltip> : mainLabel}
            {image.status === "pin-update" && <Label isCompact variant="outline">pin</Label>}
            {image.isDatabase && image.status !== "rebuild" && <Label isCompact variant="outline">database</Label>}
        </>
    );
};

const QuietChange = ({ update }: { update: UnitUpdate | undefined }) => {
    if (!update?.pending)
        return update?.held ? <span className="quadlet-subtle quadlet-small">held</span> : null;
    const { image, held } = update;
    const to = image.status === "pin-update" ? image.availableTag ?? image.available : image.available;
    const notes = releaseLink(image);
    if (held) {
        if (notes && to)
            return (
                <span className="quadlet-subtle quadlet-small">
                    held,{" "}
                    <Tooltip content={`Open ${notes.label.toLowerCase()}`}>
                        <a href={notes.href} target="_blank" rel="noopener noreferrer" className="quadlet-subtle">
                            {to} available <ExternalLinkAltIcon className="quadlet-ext-icon" />
                        </a>
                    </Tooltip>
                </span>
            );
        return <span className="quadlet-subtle quadlet-small">held{to ? `, ${to} available` : ""}</span>;
    }
    const text = image.status === "rebuild" ? "→ new digest" : `→ ${to ?? "new image"}`;
    const inner = notes
        ? (
            <a href={notes.href} target="_blank" rel="noopener noreferrer" className="quadlet-mono quadlet-to quadlet-nowrap-text">
                {text} <ExternalLinkAltIcon className="quadlet-ext-icon" />
            </a>
        )
        : <span className="quadlet-mono quadlet-to">{text}</span>;
    const tip = image.status === "rebuild"
        ? (notes ? `${NEW_DIGEST} · Open ${notes.label.toLowerCase()}` : NEW_DIGEST)
        : (notes ? `Open ${notes.label.toLowerCase()}` : null);
    return tip ? <Tooltip content={tip}>{inner}</Tooltip> : inner;
};

/* A word only for what the dot can't say. The line under the stack already names what failed, isn't
 * generated, or waits for a restart, and in a stopped stack every line would say "stopped". */
const stateWord = (unit: Unit, group: StackGroup): [string, "danger" | "warning" | "subtle"] | null => {
    const h = healthOf(unit);
    if (h === "failed" || h === "not-generated")
        return group === "down" ? null : [h === "failed" ? "failed" : "no service", "danger"];
    if (h === "masked")
        return ["masked", "warning"];
    if (h === "starting")
        return ["starting", "warning"];
    if (containerHealth(unit) === "unhealthy")
        return ["unhealthy", "warning"];
    if (h === "stopped" && group !== "stopped")
        return ["stopped", "subtle"];
    return null;
};

const ServiceLine = ({ unit, update, group }: {
    unit: Unit, update: UnitUpdate | undefined, group: StackGroup,
}) => {
    const h = healthOf(unit);
    const word = stateWord(unit, group);
    return (
        <>
            <span className={"quadlet-nowrap" + (h === "stopped" ? " quadlet-subtle" : "")}>
                <Dot health={containerHealth(unit) === "unhealthy" && h === "running" ? "starting" : h} />
                <UnitLink unit={unit} from={unit.stack} subtle />
            </span>
            <span className="quadlet-mono quadlet-ver">{(!update?.stale && update?.image.current) || unit.image?.replace(/^.*[:/]/, "") || ""}</span>
            <span className="quadlet-svc-change">
                {/* An update is beside the point for a unit that isn't even a service */}
                {h !== "not-generated" && <QuietChange update={update} />}
                {word && <span className={`quadlet-small quadlet-state-${word[1]}`}>{word[0]}</span>}
            </span>
        </>
    );
};

/* ---------- what a stack is waiting for: the reason and its action, on a line under the stack ---------- */

const Strip = ({ severity, children, actions }: { severity: "danger" | "warning", children: React.ReactNode, actions: React.ReactNode }) => (
    <Tr className={`quadlet-strip-row ${severity}`}>
        <Td colSpan={COLUMNS}>
            <div className="quadlet-strip">
                {SEVERITY_ICON[severity]}
                <span className="quadlet-strip-text">{children}</span>
                <span className="quadlet-strip-actions">{actions}</span>
            </div>
        </Td>
    </Tr>
);

const StackStrips = ({ stack, action }: { stack: Stack, action: Action }) => {
    const actions = useActions();
    const failed = stack.units.filter(u => healthOf(u) === "failed");
    const broken = stack.units.filter(u => healthOf(u) === "not-generated");
    const waiting = stack.restartPending;
    return (
        <>
            {failed.map(u => {
                const restarts = Number(u.systemd?.NRestarts ?? 0);
                const since = ago(u.systemd?.StateChangeEpoch);
                return (
                    <Strip key={u.rel} severity="danger"
                           actions={<>
                               <a href={"#" + cockpit.location.encode(unitHref(u), { tab: "logs" })} onClick={go(unitHref(u), { tab: "logs" })}>Logs</a>
                               <Button variant="secondary" size="sm" isDisabled={action.anyBusy} isLoading={action.isBusy("restart", [u])}
                                       onClick={() => action.run("restart", [u])}>Restart</Button>
                           </>}>
                        <strong>{u.name} failed{since && ` ${since}`}</strong>
                        {u.systemd?.Result && u.systemd.Result !== "success" && <span className="quadlet-subtle"> · {u.systemd.Result}</span>}
                        {restarts > 0 && <span className="quadlet-subtle"> · restarted {plural(restarts, "time", "times")}</span>}
                    </Strip>
                );
            })}
            {broken.map(u => {
                const fix = u.lints.find(l => l.id === "unknown-key" || l.id === "misplaced-key");
                const errors = u.generatorErrors.join("; ").replace(` in ${u.path}`, "");
                return (
                    <Strip key={u.rel} severity="danger"
                           actions={fix
                               ? <Button variant="secondary" size="sm" onClick={() => actions.fix(fix.id, [{ unit: u, lint: fix }])}>Fix…</Button>
                               : <Button variant="secondary" size="sm" onClick={() => cockpit.location.go(unitHref(u))}>Show</Button>}>
                        <strong>{u.file} isn&apos;t turned into a service</strong>
                        {(fix || errors) && <span className="quadlet-subtle"> · {fix ? fix.title : <span className="quadlet-mono">{errors}</span>}</span>}
                        {u.state === "shadowed" && u.shadowedBy && <span className="quadlet-subtle"> · {u.shadowedBy} is used instead</span>}
                    </Strip>
                );
            })}
            {waiting.length > 0 &&
                <Strip severity="warning"
                       actions={
                           <Button variant="secondary" size="sm" isDisabled={action.anyBusy} isLoading={action.isBusy("restart", waiting)}
                                   onClick={() => action.run("restart", waiting)}>Restart</Button>
                       }>
                    <strong>A newer image is already pulled</strong>
                    <span className="quadlet-subtle"> · Restart {waiting.map(u => u.name).join(", ")} to run it</span>
                </Strip>}
        </>
    );
};

/* ---------- one stack: name | services & versions | memory | CPU | actions ---------- */

const COLUMNS = 5;

// A stack that is waiting for something comes first: whatever gets a line under it (StackStrips). A failed
// network or volume counts too, though the stack's services may all run.
const isDown = (s: Stack) => stackGroup(s) === "down" || s.units.some(u => healthOf(u) === "failed");
const needsAttention = (s: Stack) => isDown(s) || s.restartPending.length > 0;

/* Nothing runs here: the way to make it run. Everything else is in the menu or on the stack's page. */
const RowAction = ({ stack, action }: { stack: Stack, action: Action }) => {
    const actions = useActions();
    if (stackGroup(stack) !== "stopped")
        return null;
    if (stack.services.length)
        return (
            <Button variant="secondary" size="sm" isDisabled={action.anyBusy} isLoading={action.isBusy("start", stack.services)}
                    onClick={() => action.run("start", stack.services, `stack ${stackLabel(stack.name)}`)}>Start</Button>
        );
    if (stack.disabled.length === 1) {
        const file = stack.disabled[0];
        return file.kind === "masked"
            ? <Button variant="link" isInline onClick={() => actions.unmask(file)}>Unmask…</Button>
            : <Button variant="link" isInline onClick={() => actions.enable(file)}>Enable…</Button>;
    }
    return null;
};

const StackMenu = ({ stack, action }: { stack: Stack, action: Action }) => {
    const label = `stack ${stackLabel(stack.name)}`;
    const none = !stack.services.length;
    const activeServices = stack.services.filter(u => {
        const h = healthOf(u);
        return h === "running" || h === "starting" || h === "exited";
    });
    const anyActive = activeServices.length > 0;
    const allActive = !none && activeServices.length === stack.services.length;
    const items = [
        <DropdownItem key="open" onClick={() => cockpit.location.go(stackHref(stack.name))}>Open stack</DropdownItem>,
        <DropdownItem key="start" isDisabled={none || allActive || action.anyBusy} onClick={() => action.run("start", stack.services, label)}>Start all</DropdownItem>,
        <DropdownItem key="restart" isDisabled={none || !anyActive || action.anyBusy} onClick={() => action.run("restart", activeServices, label)}>
            {allActive ? "Restart all" : "Restart running"}
        </DropdownItem>,
        <DropdownItem key="stop" isDisabled={none || !anyActive || action.anyBusy} onClick={() => action.run("stop", activeServices, label)}>Stop all</DropdownItem>,
    ];
    return <KebabDropdown dropdownItems={items} toggleButtonId={stack.name ? `stack-actions-s-${stack.name}` : "stack-actions-top"} />;
};

const StackRow = ({ stack, updates, usage, action }: {
    stack: Stack, updates: Map<string, UnitUpdate>, usage: Map<string, Usage>, action: Action,
}) => {
    const group = stackGroup(stack);
    const lines = stack.services.length ? stack.services : stack.resources;
    const total = sumUsage(usage, stack.services.flatMap(servicesOf));
    return (
        <Tbody className={"quadlet-stack-body" + (isDown(stack) ? " down" : stack.restartPending.length ? " waiting" : "")}>
            <Tr>
                <Td dataLabel="Stack" className="quadlet-stack-id">
                    <span className={"quadlet-stack-name" + (group === "stopped" ? " quadlet-subtle" : "")}><StackLink stack={stack.name} /></span>
                    {stack.warnings > 0 &&
                        <Tooltip content={`${plural(stack.warnings, "warning", "warnings")} in this stack's files`}>
                            <a className="quadlet-warning-icon" aria-label={`${stackLabel(stack.name)}: ${plural(stack.warnings, "warning", "warnings")}`}
                               href={"#" + cockpit.location.encode(stackHref(stack.name), { section: "checks" })}
                               onClick={go(stackHref(stack.name), { section: "checks" })}>
                                <ExclamationTriangleIcon />
                            </a>
                        </Tooltip>}
                </Td>
                <Td dataLabel="Services and updates">
                    <div className="quadlet-svc-grid">
                        {lines.map(u => (
                            <ServiceLine key={u.rel} unit={u} update={updates.get(u.rel)} group={group} />
                        ))}
                        {stack.disabled.map(o => (
                            <React.Fragment key={o.path}>
                                <span className="quadlet-nowrap quadlet-subtle">
                                    <Dot health="off" />{o.name.replace(/\.disabled$/, "").replace(/\.(container|pod|kube)$/, "")}
                                </span>
                                <span />
                                <span className="quadlet-svc-change quadlet-subtle quadlet-small">{o.kind === "masked" ? "masked" : "disabled"}</span>
                            </React.Fragment>
                        ))}
                    </div>
                </Td>
                <Td dataLabel="Memory" className="quadlet-usage">{memoryText(total.memory) ?? <span className="quadlet-subtle">–</span>}</Td>
                <Td dataLabel="CPU" className="quadlet-usage">{cpuText(total.cpu) ?? <span className="quadlet-subtle">–</span>}</Td>
                <Td dataLabel="Actions" className="quadlet-stack-actions-cell">
                    <div className="quadlet-stack-actions">
                        <RowAction stack={stack} action={action} />
                        <StackMenu stack={stack} action={action} />
                    </div>
                </Td>
            </Tr>
            <StackStrips stack={stack} action={action} />
        </Tbody>
    );
};

/* ---------- what belongs to no stack ---------- */

const Notice = ({ notice }: { notice: HostNotice }) => {
    const actions = useActions();
    return (
        <div className={`quadlet-host-notice ${notice.severity}`}>
            {SEVERITY_ICON[notice.severity]}
            <div className="quadlet-att-text">
                <span className="quadlet-att-title">{notice.title}</span>
                {notice.units.length > 0 &&
                    <> · {notice.units.map((u, i) => <React.Fragment key={u.rel}>{i > 0 && ", "}<UnitLink unit={u} /></React.Fragment>)}</>}
                {notice.detail && <div className="quadlet-att-detail">{notice.detail}</div>}
            </div>
            {notice.reload && <Button variant="link" isInline onClick={() => actions.reload()}>Review and reload</Button>}
        </div>
    );
};

/* Information from the scan (data directories podman can't read, .kube units present) is worth knowing,
 * not worth a strip each: one bar that says what it is about, with the list folded under it */
const ScanNotices = ({ notices }: { notices: HostNotice[] }) => {
    const [open, setOpen] = useState(false);
    if (!notices.length)
        return null;
    const dirs = notices.filter(n => n.kind === "unreadable-dir");
    const others = notices.filter(n => n.kind !== "unreadable-dir");
    const text = !others.length
        ? `${plural(dirs.length, "unreadable data directory", "unreadable data directories")} skipped during scan (rootless UID-mapped volumes)`
        : plural(notices.length, "scan notice", "scan notices");
    return (
        <div className="quadlet-host-notes">
            <InfoCircleIcon className="quadlet-att-icon info" />
            <ExpandableSection isExpanded={open} onToggle={(_ev, v) => setOpen(v)} isIndented={false} className="quadlet-host-notes-body"
                               toggleText={text}>
                {others.map(n => (
                    <div key={n.key} className="quadlet-small quadlet-host-note">
                        {n.title}
                        {n.detail && <div className="quadlet-subtle">{n.detail}</div>}
                    </div>
                ))}
                {dirs.length > 0 &&
                    <div className="quadlet-small quadlet-host-note">
                        {others.length > 0 && <div>{plural(dirs.length, "data directory", "data directories")} owned by another user (rootless UID-mapped volumes) and skipped:</div>}
                        <div className="quadlet-subtle">Podman can&apos;t read them either, so no quadlet file can be inside.</div>
                        <ul className="quadlet-peek-list quadlet-mono">
                            {dirs.map(n => <li key={n.key}>{n.path}</li>)}
                        </ul>
                    </div>}
            </ExpandableSection>
        </div>
    );
};

export const Overview = ({ inventory, stacks, updates, updatesState, onCheckUpdates }: {
    inventory: Inventory, stacks: Stack[], updates: Map<string, UnitUpdate>,
    updatesState: UpdatesState, onCheckUpdates: () => void,
}) => {
    const [filter, setFilter] = useState<Filter>("all");
    const [text, setText] = useState("");
    const action = useUnitAction();
    const notices = useMemo(() => hostNotices(inventory), [inventory]);
    const usage = useUsage(useMemo(() => stacks.flatMap(s => s.services.flatMap(servicesOf)), [stacks]));
    const unmanaged = useMemo(() => cleanItems(inventory).length, [inventory]);

    // "Stopped" also finds a stack that only partly runs; "Updates" includes stacks waiting for a restart
    const partlyStopped = (s: Stack) => stackGroup(s) === "stopped" || s.status === "partial";
    const hasUpdate = (s: Stack) => s.updates.length > 0 || s.restartPending.length > 0;
    const matches: Record<Filter, (s: Stack) => boolean> = {
        all: () => true,
        attention: needsAttention,
        updates: hasUpdate,
        warnings: s => s.warnings > 0,
        stopped: partlyStopped,
    };
    const q = text.trim().toLowerCase();
    // What is waiting for something first, then what has updates, what runs, and what is stopped; by name
    // within each (the top-level files last), so a row only moves when its state changes
    const rank = (s: Stack) => needsAttention(s) ? 0 : stackGroup(s) === "stopped" ? 3 : s.updates.length ? 1 : 2;
    const shown = stacks
            .filter(s => matches[filter](s) &&
                (!q || `${s.name} ${s.units.map(u => `${u.file} ${u.image ?? ""}`).join(" ")}`.toLowerCase().includes(q)))
            .sort((a, b) => rank(a) - rank(b) || Number(!a.name) - Number(!b.name) || a.name.localeCompare(b.name));

    const toggle = (key: Filter, label: string) => (
        <ToggleGroupItem text={`${label} ${stacks.filter(matches[key]).length}`} isSelected={filter === key} onChange={() => setFilter(key)} />
    );
    const checked = updatesState.report ? new Date(updatesState.report.checkedAt) : null;

    return (
        <>
            <PageHeader title="Quadlets"
                        meta={<>
                            <span className="quadlet-mono">{tildify(inventory.quadletDir, inventory.home)}</span>
                            {" · user scope"}
                            {checked && (
                                <>
                                    {" · "}
                                    <Tooltip content={timeformat.dateTime(checked)}>
                                        <span>updates checked {timeformat.distanceToNow(checked)}</span>
                                    </Tooltip>
                                </>
                            )}
                        </>}
                        actions={
                            <Button variant="secondary" onClick={onCheckUpdates} isLoading={updatesState.checking} isDisabled={updatesState.checking}>
                                {updatesState.checking ? "Checking…" : "Check updates"}
                            </Button>
                        } />
            {action.errorAlert}
            {updatesState.error && <Alert variant="danger" isInline title="Update check failed">{updatesState.error}</Alert>}
            {(updatesState.report?.errors ?? []).map(e => <Alert key={e} variant="warning" isInline title={e} />)}
            <Card className="quadlet-card">
                <div className="quadlet-stack-toolbar">
                    <Toolbar>
                        <ToolbarContent alignItems="center">
                            <ToolbarItem>
                                <ToggleGroup aria-label="Show stacks">
                                    {toggle("all", "All")}
                                    {toggle("attention", "Attention")}
                                    {toggle("updates", "Updates")}
                                    {toggle("warnings", "Warnings")}
                                    {toggle("stopped", "Stopped")}
                                </ToggleGroup>
                            </ToolbarItem>
                            <ToolbarItem align={{ default: "alignEnd" }}>
                                <SearchInput placeholder="Filter stacks or images" value={text}
                                             onChange={(_ev, v) => setText(v)} onClear={() => setText("")} />
                            </ToolbarItem>
                        </ToolbarContent>
                    </Toolbar>
                </div>
                {notices.filter(n => n.severity !== "info").map(n => <Notice key={n.key} notice={n} />)}
                <ScanNotices notices={notices.filter(n => n.severity === "info")} />
                {!inventory.exists
                    ? <EmptyStatePanel title="No quadlet directory" paragraph={`${inventory.quadletDir} does not exist yet.`} />
                    : !shown.length
                        ? <EmptyStatePanel title={stacks.length ? "No stacks match the filter" : "No quadlets yet"} />
                        : (
                            <Table aria-label="Stacks" variant="compact" className="quadlet-stacks-table">
                                <Thead>
                                    <Tr>
                                        <Th>Stack</Th>
                                        <Th>Services and updates</Th>
                                        <Th className="quadlet-usage" modifier="nowrap">Memory</Th>
                                        <Th className="quadlet-usage" modifier="nowrap" info={{ tooltip: "100% is one CPU core in full use" }}>CPU</Th>
                                        <Th screenReaderText="Actions" />
                                    </Tr>
                                </Thead>
                                {shown.map(s => <StackRow key={s.name} stack={s} updates={updates} usage={usage} action={action} />)}
                            </Table>
                        )}
                {/* The other place this page has: podman objects no quadlet file created */}
                <div className="quadlet-outside">
                    <span>
                        <strong>Outside quadlets</strong>
                        <span className="quadlet-subtle">
                            {" · "}{unmanaged
                                ? `${plural(unmanaged, "Podman object", "Podman objects")} no quadlet file created (containers, networks, volumes, images)`
                                : "every container, network, volume and image belongs to a quadlet"}
                        </span>
                    </span>
                    {unmanaged > 0 &&
                        <Button variant="secondary" onClick={() => cockpit.location.go(["unmanaged"])}>Inspect and clean up</Button>}
                </div>
            </Card>
        </>
    );
};
