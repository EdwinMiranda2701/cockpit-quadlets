/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * Unmanaged: podman objects that no quadlet accounts for (leftovers from docker-compose, `podman run`,
 * deleted quadlets, anonymous volumes, dangling images), as one list with what each is and whether
 * anything uses it. What is selected here is what the clean-up review starts with.
 */

import React, { useEffect, useMemo, useState } from 'react';

import { Button } from "@patternfly/react-core/dist/esm/components/Button";
import { Card, CardBody } from "@patternfly/react-core/dist/esm/components/Card";
import { Checkbox } from "@patternfly/react-core/dist/esm/components/Checkbox";
import { Label } from "@patternfly/react-core/dist/esm/components/Label";
import { SearchInput } from "@patternfly/react-core/dist/esm/components/SearchInput";
import { ToggleGroup, ToggleGroupItem } from "@patternfly/react-core/dist/esm/components/ToggleGroup";
import { Toolbar, ToolbarContent, ToolbarGroup, ToolbarItem } from "@patternfly/react-core/dist/esm/components/Toolbar";
import { Table, Tbody, Td, Th, Thead, Tr } from '@patternfly/react-table';

import cockpit from 'cockpit';
import { EmptyStatePanel } from "cockpit-components-empty-state.tsx";
import * as timeformat from 'timeformat';

import { plural } from '../lib/format';
import type { Inventory } from '../lib/types';

import { cleanItems, imageKey, useActions } from './Actions';
import { PageHeader } from './common';

const when = (t: string | number | null) => {
    if (t === null || t === undefined)
        return null;
    const d = typeof t === "number" ? new Date(t * 1000) : new Date(t);
    return isNaN(d.getTime()) ? null : timeformat.distanceToNow(d);
};

type Kind = "volume" | "image" | "network" | "container";
const KINDS: { kind: Kind; title: string }[] = [
    { kind: "volume", title: "Volumes" },
    { kind: "image", title: "Images" },
    { kind: "network", title: "Networks" },
    { kind: "container", title: "Containers" },
];

interface Row {
    key: string; // the clean-up key (same as cleanItems), what the selection is kept by; unique among the rows
    kind: Kind;
    name: string; // full name, also the tooltip when it is cut off
    badge?: "anonymous" | "dangling";
    origin: string;
    usedBy: string[];
    running?: boolean;
    size: number; // bytes freed by removing it (images only; 0 when unknown)
}

function rowsOf(inv: Inventory): Row[] {
    const { containers, networks, volumes, images } = inv.unmanaged;
    const join = (...parts: (string | null | false | undefined)[]) => parts.filter(Boolean).join(" · ");
    const rows: Row[] = [
        ...containers.map(c => ({
            key: "c:" + c.id,
            kind: "container" as const,
            name: c.name || c.id,
            origin: join(c.compose ? `compose project ${c.compose}` : c.pod ? `pod ${c.pod}` : "podman run / create", c.image, c.status),
            usedBy: [],
            running: c.state === "running",
            size: 0,
        })),
        ...volumes.map(v => ({
            key: "v:" + v.name,
            kind: "volume" as const,
            name: v.anonymous ? v.name.slice(0, 12) : v.name,
            ...v.anonymous && { badge: "anonymous" as const },
            origin: join(when(v.created) && `created ${when(v.created)}`),
            usedBy: v.usedBy,
            size: 0,
        })),
        ...networks.map(n => ({
            key: "n:" + n.name,
            kind: "network" as const,
            name: n.name,
            origin: join(n.driver, when(n.created) && `created ${when(n.created)}`),
            usedBy: n.usedBy,
            size: 0,
        })),
        ...images.map((i, n) => ({
            key: imageKey(i) ?? `i:#${n}`,
            kind: "image" as const,
            name: i.names.length ? i.names.join(", ") : i.id.slice(0, 12) || "<none>",
            ...!i.names.length && { badge: "dangling" as const },
            origin: join(i.size ? cockpit.format_bytes(i.size) : null, when(i.created) && `created ${when(i.created)}`),
            usedBy: i.usedBy,
            size: i.size ?? 0,
        })),
    ];
    // podman can list one object twice (an image under two storage roots): one row per clean-up key, the
    // same way cleanItems has one item per key
    return [...new Map(rows.map(r => [r.key, r])).values()];
}

const InUse = ({ row }: { row: Row }) => {
    if (row.running)
        return <Label isCompact color="green">Running</Label>;
    if (!row.usedBy.length)
        return <Label isCompact variant="outline">No</Label>;
    const users = row.usedBy.join(", ");
    return (
        <span className="quadlet-unmanaged-inuse" title={`Used by ${users}`}>
            <Label isCompact color="blue">Yes</Label>
            <span className="quadlet-unmanaged-truncate quadlet-mono">{users}</span>
        </span>
    );
};

export const Unmanaged = ({ inventory }: { inventory: Inventory }) => {
    const actions = useActions();
    const rows = useMemo(() => rowsOf(inventory), [inventory]);
    // What the clean-up may remove and what it would pick by itself (unused things, nothing that runs)
    const items = useMemo(() => new Map(cleanItems(inventory).map(i => [i.key, i])), [inventory]);
    const [chosenByUser, setChosenByUser] = useState<Record<string, boolean>>({});
    const [kindFilter, setKindFilter] = useState<Kind | "all">("all");
    const [text, setText] = useState("");
    // Forget choices for objects that are gone, so one that comes back under the same key starts fresh
    useEffect(() => {
        const present = new Set(rows.map(r => r.key));
        setChosenByUser(c => Object.keys(c).some(k => !present.has(k))
            ? Object.fromEntries(Object.entries(c).filter(([k]) => present.has(k)))
            : c);
    }, [rows]);

    const disabled = (key: string) => !!items.get(key)?.disabled;
    const isSelected = (key: string) => !disabled(key) && (chosenByUser[key] ?? !!items.get(key)?.checked);

    const counts = Object.fromEntries(KINDS.map(k => [k.kind, rows.filter(r => r.kind === k.kind).length])) as Record<Kind, number>;
    // A kind that is gone (cleaned up) falls back to all
    const filter = kindFilter !== "all" && counts[kindFilter] ? kindFilter : "all";
    const q = text.trim().toLowerCase();
    const visible = rows.filter(r =>
        (filter === "all" || r.kind === filter) &&
        (!q || `${r.kind} ${r.name} ${r.origin} ${r.usedBy.join(" ")}`.toLowerCase().includes(q)));

    const selected = rows.filter(r => isSelected(r.key));
    const visibleSelectable = visible.filter(r => !disabled(r.key));
    const visibleSelected = visibleSelectable.filter(r => isSelected(r.key));
    const hiddenSelected = selected.length - visibleSelected.length;
    const reclaim = selected.reduce((sum, r) => sum + r.size, 0);
    const allVisible = visibleSelectable.length > 0 && visibleSelected.length === visibleSelectable.length;
    const someVisible = visibleSelected.length > 0 && !allVisible;
    const blocked = rows.filter(r => disabled(r.key)).length;

    const scope = filter === "all" ? "everything" : `all ${KINDS.find(k => k.kind === filter)?.title.toLowerCase()}`;

    return (
        <>
            <PageHeader crumbs={[{ label: "Quadlets", href: [] }, { label: "Unmanaged" }]} title="Unmanaged"
                        meta={<>Podman objects that no quadlet creates. Usually leftovers from docker-compose, <code>podman run</code> or deleted quadlets.</>} />
            <Card className="quadlet-card">
                {!rows.length
                    ? <CardBody><EmptyStatePanel title="Nothing unmanaged" paragraph="Every container, network, volume and image belongs to a quadlet." /></CardBody>
                    : (
                        <>
                            <div className="quadlet-unmanaged-toolbar">
                                <Toolbar>
                                    <ToolbarContent alignItems="center">
                                        <ToolbarItem>
                                            <SearchInput placeholder="Filter unmanaged" aria-label="Filter unmanaged objects" value={text}
                                                         onChange={(_ev, v) => setText(v)} onClear={() => setText("")} />
                                        </ToolbarItem>
                                        <ToolbarItem>
                                            <ToggleGroup aria-label="Show kind" isCompact>
                                                <ToggleGroupItem text={`All ${rows.length}`} isSelected={filter === "all"}
                                                                 onChange={() => setKindFilter("all")} />
                                                {KINDS.filter(k => counts[k.kind] > 0).map(k => (
                                                    <ToggleGroupItem key={k.kind} text={`${k.title} ${counts[k.kind]}`}
                                                                     isSelected={filter === k.kind}
                                                                     onChange={() => setKindFilter(k.kind)} />
                                                ))}
                                            </ToggleGroup>
                                        </ToolbarItem>
                                        <ToolbarGroup align={{ default: "alignEnd" }} alignItems="center">
                                            <ToolbarItem className="quadlet-subtle quadlet-small">
                                                {selected.length
                                                    ? `${selected.length} selected${hiddenSelected > 0 ? ` (${hiddenSelected} in other kinds)` : ""}`
                                                    : "Nothing selected"}
                                                {reclaim > 0 && <> · {cockpit.format_bytes(reclaim)} of images</>}
                                            </ToolbarItem>
                                            <ToolbarItem>
                                                <Button variant="primary" isDisabled={!selected.length}
                                                        onClick={() => actions.cleanup(selected.map(r => r.key))}>
                                                    Clean up {selected.length} selected…
                                                </Button>
                                            </ToolbarItem>
                                        </ToolbarGroup>
                                    </ToolbarContent>
                                </Toolbar>
                            </div>
                            {!visible.length
                                ? <CardBody><EmptyStatePanel title="No unmanaged objects match the filter" /></CardBody>
                                : (
                                    <Table aria-label="Unmanaged podman objects" variant="compact" className="quadlet-unmanaged-table">
                                        <Thead>
                                            <Tr>
                                                <Th className="pf-v6-c-table__check quadlet-unmanaged-col-check" aria-label="Select">
                                                    <Checkbox id="unmanaged-select-all" aria-label={`Select ${scope}`}
                                                              isDisabled={!visibleSelectable.length}
                                                              isChecked={allVisible ? true : someVisible ? null : false}
                                                              onChange={(_ev, on) => setChosenByUser(c => ({
                                                                  ...c,
                                                                  ...Object.fromEntries(visibleSelectable.map(r => [r.key, on])),
                                                              }))} />
                                                </Th>
                                                <Th className="quadlet-unmanaged-col-kind">Kind</Th>
                                                <Th className="quadlet-unmanaged-col-name">Name</Th>
                                                <Th className="quadlet-unmanaged-col-details">Details</Th>
                                                <Th className="quadlet-unmanaged-col-inuse">In use</Th>
                                            </Tr>
                                        </Thead>
                                        <Tbody>
                                            {visible.map((r, i) => (
                                                <Tr key={r.key}>
                                                    <Td className="pf-v6-c-table__check">
                                                        <Checkbox id={`unmanaged-select-${filter}-${i}`} aria-label={`Select ${r.kind} ${r.name}`}
                                                                  isChecked={isSelected(r.key)} isDisabled={disabled(r.key)}
                                                                  onChange={(_ev, on) => setChosenByUser(c => ({ ...c, [r.key]: on }))} />
                                                    </Td>
                                                    <Td dataLabel="Kind">
                                                        <Label isCompact variant="outline">{r.kind}</Label>
                                                    </Td>
                                                    <Td dataLabel="Name">
                                                        <span className="quadlet-unmanaged-name">
                                                            <span className="quadlet-unmanaged-truncate quadlet-mono"
                                                                  title={r.badge === "dangling" ? r.key.slice(2) : r.name}>
                                                                {r.name}
                                                            </span>
                                                            {r.badge && <Label isCompact variant="outline" className="quadlet-unmanaged-badge">{r.badge}</Label>}
                                                        </span>
                                                    </Td>
                                                    <Td dataLabel="Details" className="quadlet-unmanaged-details">{r.origin}</Td>
                                                    <Td dataLabel="In use"><InUse row={r} /></Td>
                                                </Tr>
                                            ))}
                                        </Tbody>
                                    </Table>
                                )}
                        </>
                    )}
                {blocked > 0 &&
                    <CardBody className="quadlet-subtle quadlet-small">
                        {plural(blocked, "object", "objects")} can&apos;t be selected: Kube units are present, and their YAML isn&apos;t inspected, so no volume or image can be shown to be unused.
                    </CardBody>}
            </Card>
        </>
    );
};
