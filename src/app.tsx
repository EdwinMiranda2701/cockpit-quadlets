/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * Routes (Cockpit list → detail pattern, like the Services page):
 *   #/                        Stacks: one row per stack, what needs attention first
 *   #/stack/<stack>           Stack: services in start order, its updates, files and checks
 *   #/stack/<stack>/<file>    One quadlet unit
 *   #/unmanaged               Unmanaged: podman objects no quadlet creates (reached from the stack list)
 * Updates and checks have no page of their own: they are done per stack, on the stack's page.
 */

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { Alert } from "@patternfly/react-core/dist/esm/components/Alert";
import { Card, CardBody } from "@patternfly/react-core/dist/esm/components/Card";
import { Page, PageSection } from "@patternfly/react-core/dist/esm/components/Page";
import { WithDialogs } from "dialogs.jsx";

import cockpit from 'cockpit';
import { EmptyStatePanel } from "cockpit-components-empty-state.tsx";
import { usePageLocation } from "hooks";
import * as timeformat from 'timeformat';

import { Overview } from './components/Overview';
import { ServicePage } from './components/ServicePage';
import { StackPage } from './components/StackPage';
import { Unmanaged } from './components/Unmanaged';
import { AppContext, PageHeader, useToasts } from './components/common';
import type { UpdatesState } from './components/common';
import { cachedUpdates, checkUpdates, errorMessage, loadInventory, statusHealth, subscribeChanges } from './lib/backend';
import { buildStacks, stackFromKey, stackLabel, updateIndex } from './lib/model';
import type { Inventory } from './lib/types';
import { STALE_MS, staleRefs } from './lib/updates';

// Safety net only; changes normally arrive through subscribeChanges()
const FALLBACK_REFRESH_MS = 60_000;

const NotFound = ({ what, crumbs }: { what: string, crumbs: { label: string, href?: string[] }[] }) => (
    <>
        <PageHeader crumbs={crumbs} title={what} />
        <Card className="quadlet-card"><CardBody>
            <EmptyStatePanel title={`${what} doesn't exist`} paragraph="It may have been renamed or removed."
                             action="Back to Quadlets" onAction={() => cockpit.location.go([])} actionVariant="secondary" />
        </CardBody></Card>
    </>
);

const fileSignature = (inv: Inventory) => [
    ...inv.units.map(u => `${u.path}:${u.state}:${u.image ?? ""}:${u.backups.length}:${u.files.length}`),
    ...inv.dropins.map(d => `${d.path}:${d.masked}`),
    ...inv.live.pendingExternal.map(p => p.service),
].join("|");

export const Application = () => {
    const [inventory, setInventory] = useState<Inventory | null>(null);
    const [rev, setRev] = useState(0);
    const [loadedAt, setLoadedAt] = useState<Date | null>(null);
    const [loadError, setLoadError] = useState<string | null>(null);
    const [updates, setUpdates] = useState<UpdatesState>({ report: null, loaded: false, checking: false, error: null });
    const inventoryRef = useRef<Inventory | null>(null);
    inventoryRef.current = inventory;
    const lastFileSig = useRef("");
    const autoChecked = useRef(false);
    const staleChecked = useRef("");
    const checkSeq = useRef(0);
    const { path, options } = usePageLocation();
    const { toast, group: toasts } = useToasts();

    // One load at a time. Callers resolve with the inventory from the load started at or after their request
    // (or null on failure), so a busy host never starves waiters.
    const loading = useRef(false);
    const loadAgain = useRef(false);
    const forceBump = useRef(false);
    const activeWaiters = useRef<((inv: Inventory | null) => void)[]>([]);
    const nextWaiters = useRef<((inv: Inventory | null) => void)[]>([]);
    const refresh = useCallback((bumpRev = false) => new Promise<Inventory | null>(resolve => {
        if (bumpRev)
            forceBump.current = true;
        if (loading.current) {
            loadAgain.current = true;
            nextWaiters.current.push(resolve);
            return;
        }
        loading.current = true;
        activeWaiters.current.push(resolve);
        const load = () => {
            loadAgain.current = false;
            const shouldBump = forceBump.current;
            forceBump.current = false;
            let loaded: Inventory | null = null;
            loadInventory()
                    .then(inv => {
                        loaded = inv;
                        inventoryRef.current = inv;
                        setInventory(inv);
                        const sig = fileSignature(inv);
                        if (shouldBump || sig !== lastFileSig.current) {
                            lastFileSig.current = sig;
                            setRev(r => r + 1);
                        }
                        setLoadedAt(new Date());
                        setLoadError(null);
                    })
                    .catch(e => setLoadError(errorMessage(e)))
                    .finally(() => {
                        const done = activeWaiters.current;
                        activeWaiters.current = [];
                        done.forEach(fn => fn(loaded));
                        if (loadAgain.current || nextWaiters.current.length > 0) {
                            activeWaiters.current = nextWaiters.current;
                            nextWaiters.current = [];
                            load();
                        } else {
                            loading.current = false;
                        }
                    });
        };
        load();
    }), []);

    const services = useRef(new Set<string>());
    services.current = new Set((inventory?.units ?? []).map(u => u.service));
    const containerStatus = useRef<Record<string, string>>({});
    containerStatus.current = inventory?.containerStatus ?? {};

    useEffect(() => {
        // Nothing is loaded for a page nobody looks at (another browser tab, or another Cockpit page); what
        // was missed is loaded when it shows again
        const hidden = () => document.hidden || cockpit.hidden;
        let missed = false;
        const changed = () => {
            if (hidden())
                missed = true;
            else
                refresh();
        };
        const shown = () => {
            if (missed && !hidden()) {
                missed = false;
                refresh();
            }
        };
        refresh();
        const unsubscribe = subscribeChanges(changed, () => services.current,
                                             id => id in containerStatus.current ? statusHealth(containerStatus.current[id]) : undefined);
        const timer = window.setInterval(changed, FALLBACK_REFRESH_MS);
        document.addEventListener("visibilitychange", shown);
        cockpit.addEventListener("visibilitychange", shown);
        return () => {
            unsubscribe();
            window.clearInterval(timer);
            document.removeEventListener("visibilitychange", shown);
            cockpit.removeEventListener("visibilitychange", shown);
        };
    }, [refresh]);

    // The last update report is cached on the host; showing it costs nothing
    useEffect(() => {
        cachedUpdates()
                .then(report => setUpdates(s => ({ ...s, report: s.report ?? report, loaded: true })))
                .catch(() => setUpdates(s => ({ ...s, loaded: true })));
    }, []);

    // Old deep links: #/unit/<stack>/<file>, and the Updates and Checks tabs that are gone
    useEffect(() => {
        if (path[0] === "unit" && path.length > 1)
            cockpit.location.replace(path.length > 2 ? ["stack", path[1], path[2]] : ["stack", "~top", path[1]]);
        else if (path[0] === "updates" || path[0] === "checks")
            cockpit.location.replace([]);
    }, [path]);

    const runCheck = useCallback(() => {
        const inv = inventoryRef.current;
        if (!inv)
            return;
        const mine = ++checkSeq.current;
        setUpdates(s => ({ ...s, checking: true, error: null }));
        checkUpdates(inv.units)
                .then(report => {
                    if (mine === checkSeq.current)
                        setUpdates(s => ({ ...s, report, checking: false }));
                })
                .catch(e => {
                    if (mine === checkSeq.current)
                        setUpdates(s => ({ ...s, checking: false, error: errorMessage(e) }));
                });
    }, []);

    // The registries are checked when there is no report yet, or it is a day old, and again when the local
    // images no longer match the report (pulled, tagged or removed outside Cockpit, or a quadlet added since).
    // That happens once per difference, so one a check can't settle (a registry that is down) doesn't repeat.
    useEffect(() => {
        if (!inventory || !updates.loaded || updates.checking)
            return;
        const age = updates.report ? Date.now() - new Date(updates.report.checkedAt).getTime() : Infinity;
        if (age > STALE_MS && !autoChecked.current) {
            autoChecked.current = true;
            runCheck();
            return;
        }
        const stale = staleRefs(updates.report, inventory)
                .map(ref => `${ref}=${inventory.imageIds?.[ref]}`)
                .join("\n");
        if (stale && stale !== staleChecked.current) {
            staleChecked.current = stale;
            runCheck();
        }
    }, [inventory, updates, runCheck]);

    const [updateMap, classified] = useMemo(
        () => inventory ? updateIndex(updates.report, inventory) : [new Map(), null] as const,
        [inventory, updates.report]);
    const restartPendingSet = useMemo(
        () => new Set((classified?.restartPending ?? []).map(r => r.unit.rel)),
        [classified]);
    const stacks = useMemo(
        () => inventory ? buildStacks(inventory, updateMap, restartPendingSet) : [],
        [inventory, updateMap, restartPendingSet]);

    let content;
    if (loadError && !inventory)
        content = <EmptyStatePanel title="Could not read quadlets" paragraph={loadError} />;
    else if (!inventory)
        content = <EmptyStatePanel loading title="Loading quadlets…" />;
    else if (path[0] === "stack" && path.length >= 2) {
        const name = stackFromKey(path[1]);
        const stack = stacks.find(s => s.name === name);
        const unit = path[2] ? stack?.units.find(u => u.file === path[2]) : undefined;
        if (!stack)
            content = <NotFound what={`Stack ${stackLabel(name)}`} crumbs={[{ label: "Quadlets", href: [] }, { label: stackLabel(name) }]} />;
        else if (path[2] && !unit)
            content = <NotFound what={path[2]} crumbs={[{ label: "Quadlets", href: [] }, { label: stackLabel(name), href: ["stack", path[1]] }, { label: path[2] }]} />;
        else if (unit)
            content = (
                <ServicePage key={unit.rel} unit={unit} stack={stack} inventory={inventory} update={updateMap.get(unit.rel)}
                             initialTab={typeof options.tab === "string" ? options.tab : undefined} />
            );
        else
            content = <StackPage key={stack.name} stack={stack} inventory={inventory} updates={updateMap} />;
    } else if (path[0] === "unmanaged")
        content = <Unmanaged inventory={inventory} />;
    else
        content = <Overview inventory={inventory} stacks={stacks} updates={updateMap} updatesState={updates} onCheckUpdates={runCheck} />;

    const app = useMemo(() => ({ inventory, rev, refresh, toast, checkUpdates: runCheck, checkingUpdates: updates.checking, ready: classified?.ready ?? [] }),
                        [inventory, rev, refresh, toast, runCheck, updates.checking, classified]);

    return (
        <AppContext.Provider value={app}>
            <WithDialogs>
                <Page id="quadlets" className="pf-m-no-sidebar">
                    <PageSection hasBodyWrapper={false} className="quadlet-page">
                        {loadError && inventory && (
                            <Alert variant="warning" isInline
                                   title={`Could not refresh quadlets${loadedAt ? ` · showing data from ${timeformat.time(loadedAt)}` : ""}`}>
                                {loadError}
                            </Alert>
                        )}
                        {content}
                    </PageSection>
                </Page>
                {toasts}
            </WithDialogs>
        </AppContext.Provider>
    );
};
