/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * Small pieces shared by the pages: status labels, page header, unit actions.
 */

import React, { useCallback, useContext, useState } from 'react';

import { Alert, AlertActionCloseButton, AlertGroup } from "@patternfly/react-core/dist/esm/components/Alert";
import { Breadcrumb, BreadcrumbItem } from "@patternfly/react-core/dist/esm/components/Breadcrumb";
import { Label } from "@patternfly/react-core/dist/esm/components/Label";

import cockpit from 'cockpit';
import * as timeformat from 'timeformat';

import { errorMessage, healthOf, unitAction } from '../lib/backend';
import type { UnitVerb } from '../lib/backend';
import { healthColor, stackHref, unitHref } from '../lib/model';
import type { Health, Inventory, Unit, UpdatesReport } from '../lib/types';
import type { UpdateEntry } from '../lib/updates';

/* ---------- app context: re-read the inventory, show a toast ---------- */

export interface Toast { key: number; title: string; variant: "success" | "danger" | "warning" | "info"; detail?: React.ReactNode }

/* The update check: its last report, and whether one is running */
export interface UpdatesState {
    report: UpdatesReport | null;
    loaded: boolean; // the cached report has been read
    checking: boolean;
    error: string | null;
}

export interface AppContextValue {
    inventory: Inventory | null;
    rev: number; // increments when files/units change or after an explicit edit/update refresh
    refresh: (bumpRev?: boolean) => Promise<Inventory | null>;
    toast: (title: string, variant?: Toast["variant"], detail?: React.ReactNode) => void;
    checkUpdates: () => void;
    checkingUpdates: boolean;
    ready: UpdateEntry[]; // updates that can be applied (not held)
}

export const AppContext = React.createContext<AppContextValue>({
    inventory: null,
    rev: 0,
    refresh: () => Promise.resolve(null),
    toast: () => {},
    checkUpdates: () => {},
    checkingUpdates: false,
    ready: [],
});
export const useApp = () => useContext(AppContext);

export function useToasts() {
    const [toasts, setToasts] = useState<Toast[]>([]);
    const toast = useCallback((title: string, variant: Toast["variant"] = "success", detail?: React.ReactNode) =>
        setToasts(ts => [...ts, { key: Date.now() + Math.random(), title, variant, detail }]), []);
    const close = (key: number) => setToasts(ts => ts.filter(t => t.key !== key));
    const group = (
        <AlertGroup isToast isLiveRegion>
            {toasts.map(t => (
                <Alert key={t.key} variant={t.variant} title={t.title} timeout={t.variant === "success" ? 8000 : 0}
                       onTimeout={() => close(t.key)}
                       actionClose={<AlertActionCloseButton onClose={() => close(t.key)} />}>
                    {t.detail}
                </Alert>
            ))}
        </AlertGroup>
    );
    return { toast, group };
}

export const HEALTH_TEXT: Record<Health, string> = {
    running: "Running",
    exited: "Active",
    starting: "Starting",
    failed: "Failed",
    stopped: "Stopped",
    "not-generated": "Not generated",
    masked: "Masked",
    unknown: "Unknown",
};

export const HealthLabel = ({ unit }: { unit: Unit }) => {
    const h = healthOf(unit);
    return <Label isCompact color={healthColor(h)}>{HEALTH_TEXT[h]}</Label>;
};

export const Dot = ({ health }: { health: Health | "off" }) =>
    <span className={`quadlet-dot dot-${health}`} aria-hidden="true" />;

// "3 days ago", from an epoch the helper computed on the host
export const ago = (epoch: number | null | undefined) => epoch ? timeformat.distanceToNow(new Date(epoch * 1000)) : null;

export interface Crumb { label: string; href?: string[] }

export const PageHeader = ({ crumbs, title, meta, actions }: {
    crumbs?: Crumb[], title: React.ReactNode, meta?: React.ReactNode, actions?: React.ReactNode,
}) => (
    <div className="quadlet-page-header">
        {crumbs &&
            <Breadcrumb className="quadlet-crumbs">
                {crumbs.map((c, i) => (
                    <BreadcrumbItem key={i} isActive={!c.href}
                        {...(c.href && { to: "#" + cockpit.location.encode(c.href), onClick: (ev: React.MouseEvent) => { ev.preventDefault(); cockpit.location.go(c.href!) } })}>
                        {c.label}
                    </BreadcrumbItem>
                ))}
            </Breadcrumb>}
        <div className="quadlet-title-row">
            <div className="quadlet-title-block">
                <h1 className="quadlet-title">{title}</h1>
                {meta && <div className="quadlet-title-meta">{meta}</div>}
            </div>
            {actions && <div className="quadlet-title-actions">{actions}</div>}
        </div>
    </div>
);

export const UnitLink = ({ unit, from, plain, subtle }: { unit: Unit, from?: string | undefined, plain?: boolean, subtle?: boolean }) => (
    <a href={"#" + cockpit.location.encode(unitHref(unit))} className={subtle ? "quadlet-svc-link" : plain ? "quadlet-plain-link" : undefined}
       onClick={ev => { ev.preventDefault(); ev.stopPropagation(); cockpit.location.go(unitHref(unit)) }}>
        {unit.stack && unit.stack !== from ? `${unit.stack}/` : ""}{unit.name}
        {unit.type !== "container" && <span className="quadlet-type">.{unit.type}</span>}
    </a>
);

export const StackLink = ({ stack, plain }: { stack: string, plain?: boolean }) => (
    <a href={"#" + cockpit.location.encode(stackHref(stack))} className={plain ? "quadlet-plain-link" : undefined}
       onClick={ev => { ev.preventDefault(); ev.stopPropagation(); cockpit.location.go(stackHref(stack)) }}>
        {stack || "Top level"}
    </a>
);

/* Run systemctl start/stop/restart; keep busy until the refreshed inventory arrives */
export function useUnitAction() {
    const { refresh } = useApp();
    const [busy, setBusy] = useState<string | null>(null);
    const [error, setError] = useState<{ title: string; message: string } | null>(null);
    const run = (verb: UnitVerb, units: Unit[], label?: string) => {
        if (busy !== null)
            return;
        const services = units.filter(u => healthOf(u) !== "not-generated").map(u => u.service);
        if (!services.length)
            return;
        const key = `${verb}:${services.join(",")}`;
        setBusy(key);
        setError(null);
        unitAction(verb, services)
                .then(() => refresh())
                .catch(e => setError({ title: `Could not ${verb} ${label ?? services.join(", ")}`, message: errorMessage(e) }))
                .finally(() => setBusy(null));
    };
    const isBusy = (verb: UnitVerb, units: Unit[]) =>
        busy === `${verb}:${units.filter(u => healthOf(u) !== "not-generated").map(u => u.service)
                .join(",")}`;
    const errorAlert = error &&
        <Alert variant="danger" isInline title={error.title}
               actionClose={<AlertActionCloseButton onClose={() => setError(null)} />}>
            <span className="quadlet-mono">{error.message}</span>
        </Alert>;
    return { run, isBusy, anyBusy: busy !== null, errorAlert };
}
