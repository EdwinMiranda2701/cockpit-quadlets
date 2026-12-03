/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * Review and apply image updates: choose images, see
 * the plan (pulls, pin edits, restart order from Requires=, how each service is watched), then watch it run.
 * The result shows each image (previous → new, and how to go back by hand) and each restarted service's
 * state. There is no automatic rollback.
 */

import React, { useEffect, useMemo, useRef, useState } from 'react';

import { Alert } from "@patternfly/react-core/dist/esm/components/Alert";
import { Button } from "@patternfly/react-core/dist/esm/components/Button";
import { Checkbox } from "@patternfly/react-core/dist/esm/components/Checkbox";
import { ClipboardCopy } from "@patternfly/react-core/dist/esm/components/ClipboardCopy";
import { ExpandableSection } from "@patternfly/react-core/dist/esm/components/ExpandableSection";
import { Label } from "@patternfly/react-core/dist/esm/components/Label";
import { Modal, ModalBody, ModalFooter, ModalHeader } from "@patternfly/react-core/dist/esm/components/Modal";
import { Spinner } from "@patternfly/react-core/dist/esm/components/Spinner";
import { Flex } from "@patternfly/react-core/dist/esm/layouts/Flex";
import { Stack } from "@patternfly/react-core/dist/esm/layouts/Stack";
import { ExternalLinkAltIcon } from '@patternfly/react-icons/dist/esm/icons/external-link-alt-icon';
import { useDialogs } from "dialogs.jsx";

import cockpit from 'cockpit';

import { applyUpdate, mergeEntries, pinChange, planImage, planUpdate } from '../lib/apply';
import type { HealthMode, ImageResult, ImageState, PlannedImage, ServiceState, UpdateResult } from '../lib/apply';
import { errorMessage } from '../lib/backend';
import { EditError, validateChange } from '../lib/edit';
import type { Change, Validation } from '../lib/edit';
import { plural } from '../lib/format';
import { normalizeImage } from '../lib/imageref';
import { unitHref } from '../lib/model';
import { fileKind } from '../lib/secrets';
import type { Inventory, Unit } from '../lib/types';
import type { UpdateEntry } from '../lib/updates';
import { releaseLink, shortImage } from '../lib/updates';

import { ErrorAlert } from './ChangeDialog';
import { MaskedDiff } from './FileViews';
import { useApp } from './common';

const WATCH_SECONDS = 15;

type Color = "blue" | "green" | "grey" | "red" | "orange";

const target = (e: UpdateEntry) => e.image.status === "pin-update" ? e.image.availableTag ?? e.image.available : e.image.available;

const STATE_TEXT: Record<ImageState, [string, Color]> = {
    pending: ["waiting", "grey"],
    pulling: ["pulling", "blue"],
    pulled: ["pulled", "blue"],
    restarting: ["restarting", "blue"],
    checking: ["watching", "blue"],
    updated: ["updated", "green"],
    "service-failing": ["service failing", "orange"],
    "up-to-date": ["up to date", "grey"],
    "not-restarted": ["pulled, not restarted", "orange"],
    failed: ["failed", "red"],
};

const SERVICE_TEXT: Record<ServiceState, [string, Color]> = {
    healthy: ["healthy", "green"],
    running: ["running", "green"],
    restarting: ["crash-looping", "red"],
    failed: ["failed", "red"],
    "not-restarted": ["not running", "grey"],
};

const shortId = (id: string | null) => id ? id.slice(0, 12) : "unknown";

/* Each image during and after the run */
const ImageRows = ({ rows, states, running, planned, showCommands, watchStartedAt, now, health }: {
    rows: ImageResult[],
    states: Record<string, { state: ImageState; detail: string | null }>,
    running: boolean,
    planned: PlannedImage[],
    showCommands: boolean,
    watchStartedAt: Record<string, number>,
    now: number,
    health: Map<Unit, HealthMode>,
}) => (
    <ul className="quadlet-update-progress">
        {rows.map(r => {
            const st = running ? states[r.ref]?.state ?? r.state : r.state;
            const detail = running ? states[r.ref]?.detail ?? r.detail : r.detail;
            const p = planned.find(p => p.ref === r.ref);
            const hasHealthCheck = (p?.running ?? []).some(u => health.get(u) && health.get(u) !== "none");
            const started = watchStartedAt[r.ref];
            const elapsed = started !== undefined ? Math.max(0, Math.floor((now - started) / 1000)) : null;
            const watchText = running && st === "checking" && elapsed !== null
                ? (hasHealthCheck
                    ? `waiting for health check (${elapsed} s)`
                    : `checking stability (${Math.min(elapsed, WATCH_SECONDS)} / ${WATCH_SECONDS} s)`)
                : null;
            return (
                <li key={r.ref}>
                    <Flex spaceItems={{ default: "spaceItemsSm" }} alignItems={{ default: "alignItemsCenter" }}>
                        {running && !["updated", "service-failing", "up-to-date", "not-restarted", "failed"].includes(st) && <Spinner size="sm" />}
                        <strong>{p?.entry.units.map(u => u.name).join(", ")}</strong>
                        <span className="quadlet-mono quadlet-subtle">{shortImage(p?.pull ?? r.ref)}</span>
                        <Label isCompact color={STATE_TEXT[st][1]}>{STATE_TEXT[st][0]}</Label>
                        {watchText && <span className="quadlet-small quadlet-subtle">{watchText}</span>}
                    </Flex>
                    {detail && st !== "pulling" && <div className="quadlet-small quadlet-subtle">{detail}</div>}
                    {!running && r.newId && r.oldId !== r.newId &&
                        <div className="quadlet-small quadlet-subtle quadlet-mono">
                            {shortId(r.oldId)} → {shortId(r.newId)}
                        </div>}
                    {!running && showCommands && r.command &&
                        <div className="quadlet-update-command">
                            <ClipboardCopy isReadOnly isCode hoverTip="Copy" clickTip="Copied">
                                {r.command}
                            </ClipboardCopy>
                        </div>}
                </li>
            );
        })}
    </ul>
);

const ServiceRows = ({ result, inventory, onOpenLogs }: {
    result: UpdateResult, inventory: Inventory | null, onOpenLogs: (unit: Unit) => void,
}) => (
    <ul className="quadlet-update-progress">
        {result.services.map(s => {
            const unit = inventory?.units.find(u => u.service === s.service);
            return (
                <li key={s.service}>
                    <Flex spaceItems={{ default: "spaceItemsSm" }} alignItems={{ default: "alignItemsCenter" }}>
                        <span className="quadlet-mono">{s.service}</span>
                        <Label isCompact color={SERVICE_TEXT[s.state][1]}>{SERVICE_TEXT[s.state][0]}</Label>
                        {s.detail && <span className="quadlet-small quadlet-subtle">{s.detail}</span>}
                    </Flex>
                    {(s.state === "failed" || s.state === "restarting") &&
                        <div className="quadlet-small quadlet-subtle">
                            {unit
                                ? <><Button variant="link" isInline onClick={() => onOpenLogs(unit)}>Open logs</Button>{" · "}</>
                                : "Its Logs tab says why, or "}
                            <span className="quadlet-mono">journalctl _SYSTEMD_USER_UNIT={s.service} -n 50</span>
                        </div>}
                </li>
            );
        })}
    </ul>
);

export const UpdateDialog = ({ entries, preselect }: { entries: UpdateEntry[], preselect?: string[] }) => {
    const Dialogs = useDialogs();
    const { inventory, refresh, checkUpdates, ready, toast } = useApp();
    const mounted = useRef(true);
    useEffect(() => () => { mounted.current = false }, []);
    const [phase, setPhase] = useState<"plan" | "running" | "done">("plan");
    // Resolve live entries from ready + inventory while in the plan phase so "Back to plan" or concurrent edits stay fresh
    const initialRefs = useMemo(() => new Set(entries.map(e => normalizeImage(e.image.name))), [entries]);
    const liveEntries = useMemo(() => {
        if (phase !== "plan" || !inventory)
            return entries;
        const byPath = new Map(inventory.units.map(u => [u.path, u]));
        return ready
                .filter(e => initialRefs.has(normalizeImage(e.image.name)))
                .map(e => {
                    const units = e.units.map(u => byPath.get(u.path)).filter((u): u is Unit => !!u);
                    return { ...e, units, held: units.length > 0 && units.every(u => u.pull === "never") };
                })
                .filter(e => e.units.length > 0);
    }, [phase, inventory, ready, entries, initialRefs]);
    const planned = useMemo(() => mergeEntries(liveEntries).map(e => planImage(e, inventory!)), [liveEntries, inventory]);
    // A database moving to a new version is opt-in; a rebuild of the same version isn't
    const byDefault = (p: PlannedImage) => preselect ? preselect.includes(p.ref) : !(p.entry.image.isDatabase && p.entry.image.bump !== "rebuild");
    const [selected, setSelected] = useState<Set<string>>(() => new Set(planned.filter(p => !p.blocked && byDefault(p))
            .map(p => p.ref)));
    const [states, setStates] = useState<Record<string, { state: ImageState; detail: string | null }>>({});
    const [watchStartedAt, setWatchStartedAt] = useState<Record<string, number>>({});
    const [now, setNow] = useState(() => Date.now());
    const [log, setLog] = useState<string[]>([]);
    const [result, setResult] = useState<UpdateResult | null>(null);
    const [error, setError] = useState<{ message: string; detail?: string | null } | null>(null);
    // The reviewed Image= change for the chosen pins (key: which pins), passed to update.py as it was validated
    const [pin, setPin] = useState<{ key: string; change: Change | null; validation: Validation | null; error: string | null }>({ key: "", change: null, validation: null, error: null });
    // Bumped on "Back to plan": the files may have changed in the failed run, so the pin change is built again
    const [round, setRound] = useState(0);

    const chosen = planned.filter(p => selected.has(p.ref) && !p.blocked);
    const chosenKey = chosen.map(c => `${c.ref}:${c.pull}:${c.entry.units.map(u => u.path).join(",")}`).join("|");
    const plan = useMemo(() => planUpdate(chosen, inventory!), [chosenKey, inventory]); // eslint-disable-line react-hooks/exhaustive-deps
    const pins = chosen.filter(p => p.pin);
    const pinKey = pins.map(p => `${p.ref}:${p.pull}:${p.entry.units.map(u => u.path).join(",")}`).join("|");

    // Image= rewrites go through the same generator validation as every other edit
    useEffect(() => {
        let live = true;
        setPin({ key: pinKey, change: null, validation: null, error: null });
        if (!pins.length)
            return;
        pinChange(pins)
                .then(change => change ? validateChange(change).then(validation => live && setPin({ key: pinKey, change, validation, error: null })) : null)
                .catch(e => live && setPin({ key: pinKey, change: null, validation: null, error: errorMessage(e) }));
        return () => { live = false };
    }, [pinKey, round]); // eslint-disable-line react-hooks/exhaustive-deps

    const toggle = (ref: string, on: boolean) => setSelected(s => { const n = new Set(s); if (on) n.add(ref); else n.delete(ref); return n });
    const pending = pin.validation ? [...pin.validation.pendingUnloads, ...pin.validation.pendingSwitches] : [];
    // An acknowledgement holds only for the pins and the pending services it was given for (L4)
    const ackKey = `${pin.key}|${pinKey}|${pending.map(p => p.service).sort()
            .join()}`;
    const [ackedFor, setAckedFor] = useState<string | null>(null);
    const acked = ackedFor === ackKey;
    const pinsReady = !pins.length || (pin.key === pinKey && !!pin.change && (pin.validation?.ok ?? false) && (!pending.length || acked));

    const anyWatching = Object.keys(watchStartedAt).length > 0;
    useEffect(() => {
        if (phase !== "running" || !anyWatching)
            return;
        setNow(Date.now());
        const timer = window.setInterval(() => setNow(Date.now()), 1000);
        return () => window.clearInterval(timer);
    }, [phase, anyWatching]);

    const start = () => {
        setError(null);
        setResult(null);
        setLog([]);
        setWatchStartedAt({});
        setPhase("running");
        setStates(Object.fromEntries(chosen.map(c => [c.ref, { state: "pending" as ImageState, detail: null }])));
        const reviewed = pins.length && pin.change && pin.validation
            ? {
                ...pin.change,
                fingerprint: pin.validation.fingerprint,
                ack: { unloads: pin.validation.pendingUnloads.map(p => p.service), switches: pin.validation.pendingSwitches.map(p => p.service) },
            }
            : null;
        applyUpdate(plan, { watchSeconds: WATCH_SECONDS, pinChange: reviewed }, line => {
            if (typeof line.image === "string") {
                const ref = line.image as string;
                if (line.state === "checking")
                    setWatchStartedAt(t => ref in t ? t : { ...t, [ref]: Date.now() });
                setStates(s => ({ ...s, [ref]: { state: line.state as ImageState, detail: (line.detail as string | null) ?? null } }));
            }
            if (line.progress !== undefined)
                setLog(l => [...l, line.progress!]);
        })
                .then(res => {
                    setResult(res);
                    setPhase("done");
                    refresh(true).then(() => checkUpdates());
                    const n = res.images.filter(i => i.state === "updated" || i.state === "service-failing").length;
                    const bad = res.services.filter(s => s.state === "failed" || s.state === "restarting").length;
                    if (res.error) {
                        if (!mounted.current)
                            toast("Update failed", "danger", res.error.message);
                    } else if (bad) {
                        toast(`${plural(n, "image", "images")} updated; ${plural(bad, "service isn't", "services aren't")} running properly`, "warning");
                    } else {
                        toast(`${plural(n, "image", "images")} updated`, "success");
                    }
                })
                .catch(e => {
                    const msg = errorMessage(e);
                    setError({ message: msg, detail: e instanceof EditError ? e.detail : null });
                    setPhase("done");
                    refresh(true);
                    if (!mounted.current)
                        toast("Update failed", "danger", msg);
                });
    };

    let body;
    if (phase === "plan") {
        const outside = [...new Set(plan.destinations.flatMap(d => d.consumers.filter(c => !chosen.some(im => im.entry.units.some(u => u.path === c.unit)))
                .map(c => c.service)))];
        const relPath = (p: string) => inventory?.quadletDir && p.startsWith(inventory.quadletDir + "/")
            ? p.slice(inventory.quadletDir.length + 1)
            : p.replace(inventory!.home, "~");
        body = (
            <Stack hasGutter>
                {!planned.length && <Alert variant="info" isInline isPlain title="These updates are no longer pending." />}
                <Stack hasGutter>
                    {planned.map(p => {
                        const notes = releaseLink(p.entry.image);
                        return (
                            <Flex key={p.ref} alignItems={{ default: "alignItemsFlexStart" }} justifyContent={{ default: "justifyContentSpaceBetween" }}
                                  spaceItems={{ default: "spaceItemsMd" }}>
                                <Checkbox id={`upd-${p.ref}`} isChecked={selected.has(p.ref) && !p.blocked} isDisabled={!!p.blocked}
                                          onChange={(_ev, v) => toggle(p.ref, v)}
                                          label={<>
                                              <strong>{p.entry.units.map(u => u.name).join(", ")}</strong>{" "}
                                              <span className="quadlet-mono">{p.entry.image.current ?? "?"} → {target(p.entry) ?? "?"}</span>{" "}
                                              {p.entry.image.bump && <Label isCompact color="blue">{p.entry.image.bump}</Label>}
                                          </>}
                                          description={p.blocked ?? <span className="quadlet-mono">{shortImage(p.entry.image.name)}{p.entry.image.status === "pin-update" && p.entry.image.availableTag && ` → :${p.entry.image.availableTag}`}</span>} />
                                {notes && (
                                    <a href={notes.href} target="_blank" rel="noopener noreferrer" className="quadlet-small quadlet-nowrap-text">
                                        {notes.label} <ExternalLinkAltIcon className="quadlet-ext-icon" />
                                    </a>
                                )}
                            </Flex>
                        );
                    })}
                </Stack>
                {chosen.length > 0 && (plan.cascadeOnly.length > 0 || outside.length > 0) &&
                    <div className="quadlet-small quadlet-subtle">
                        {plan.cascadeOnly.length > 0 && (
                            <div>
                                Also restarts (dependency): <span className="quadlet-mono">{plan.cascadeOnly.map(u => u.name).join(", ")}</span>
                            </div>
                        )}
                        {outside.length > 0 && (
                            <div>
                                Also restarts (shared tag): <span className="quadlet-mono">{outside.join(", ")}</span>
                            </div>
                        )}
                    </div>}
                {pins.length > 0 && pin.change?.files.map(f => (
                    <div key={f.path}>
                        <div className="quadlet-diff-title">{relPath(f.path)}</div>
                        <MaskedDiff oldText={f.original ?? ""} newText={f.content ?? ""} kind={fileKind(f.path)} />
                    </div>
                ))}
                {pins.length > 0 && !pin.validation && !pin.error && <Flex spaceItems={{ default: "spaceItemsSm" }}><Spinner size="md" /><span>Validating…</span></Flex>}
                {pin.error && <Alert variant="danger" isInline title={pin.error} />}
                {pin.validation && !pin.validation.ok &&
                    <Alert variant="danger" isInline title="The Image= change doesn't pass validation">
                        {pin.validation.errors.map((e, i) => <div key={i} className="quadlet-mono">{e.file ? `${e.file}: ` : ""}{e.message}</div>)}
                    </Alert>}
                {pin.validation?.ok && pending.length > 0 &&
                    <Alert variant="warning" isInline title="Changing Image= reloads systemd, which will also:">
                        <ul className="quadlet-plan-sub">
                            {pending.map(p => <li key={p.service}><span className="quadlet-mono">{p.service}</span> {p.consequence}</li>)}
                        </ul>
                        <Checkbox id="upd-ack" isChecked={acked} onChange={(_ev, c) => setAckedFor(c ? ackKey : null)}
                                  label={`I understand that ${pending.map(p => p.service).join(", ")} will be affected`} />
                    </Alert>}
                {plan.blockers.length > 0 &&
                    <Alert variant="danger" isInline title="These updates can't be applied together">
                        {plan.blockers.map(b => <div key={b}>{b}</div>)}
                    </Alert>}
                {chosen.length > 0 && plan.kube && <Alert variant="warning" isInline isPlain title={plan.kube} />}
                {chosen.length > 0 && plan.notes.map(n => <Alert key={n} variant="info" isInline isPlain title={n} />)}
                {chosen.some(c => c.entry.image.isDatabase) &&
                    <Alert variant="info" isInline isPlain title="Includes a database — check the release notes before upgrading." />}
            </Stack>
        );
    } else {
        const rows: ImageResult[] = result?.images ?? chosen.map(c => ({ ref: c.ref, pull: c.pull, pin: c.pin, state: "pending", detail: null, oldId: null, newId: null, command: null }));
        const hasFailure = !!error || !!result?.error || !!result?.restartError ||
            (result?.services.some(s => s.state === "failed" || s.state === "restarting") ?? false) ||
            (result?.images.some(i => i.state === "failed" || i.state === "service-failing") ?? false);
        const commands = (result?.images ?? []).filter(i => i.command);
        const imageHasDetail = rows.some(r => r.state === "failed" && r.detail);
        body = (
            <Stack hasGutter>
                {error && <ErrorAlert error={error} title="The update stopped" />}
                {result?.error && (imageHasDetail
                    ? <Alert variant="danger" isInline title={result.error.message} />
                    : <ErrorAlert error={result.error} title="The update failed" />)}
                {result?.restartError && <Alert variant="danger" isInline title="systemctl reported an error while restarting"><span className="quadlet-mono">{result.restartError}</span></Alert>}
                <ImageRows rows={rows} states={states} running={phase === "running"} planned={planned} showCommands={hasFailure}
                           watchStartedAt={watchStartedAt} now={now} health={plan.health} />
                {result && result.services.length > 0 &&
                    <div>
                        <div className="quadlet-update-heading">Services</div>
                        <ServiceRows result={result} inventory={inventory}
                                     onOpenLogs={u => { Dialogs.close(); cockpit.location.go(unitHref(u), { tab: "logs" }) }} />
                    </div>}
                {result?.notes.map(n => <Alert key={n} variant="info" isInline isPlain title={n} />)}
                {phase === "done" && !hasFailure && commands.length > 0 &&
                    <ExpandableSection toggleText={commands.length === 1 ? "Rollback command" : `Rollback commands (${commands.length})`}>
                        <Stack hasGutter>
                            {commands.map(r => (
                                <ClipboardCopy key={r.ref} isReadOnly isCode hoverTip="Copy" clickTip="Copied">
                                    {r.command!}
                                </ClipboardCopy>
                            ))}
                            <div className="quadlet-small quadlet-subtle">Only switches the image back; doesn't undo data migrations.</div>
                        </Stack>
                    </ExpandableSection>}
                {phase === "done" && log.length > 0 && (hasFailure
                    ? (log.length > 1 && <pre className="quadlet-pre quadlet-small quadlet-update-log">{log.join("\n")}</pre>)
                    : (
                        <ExpandableSection toggleText="Update log">
                            <pre className="quadlet-pre quadlet-small quadlet-update-log">{log.join("\n")}</pre>
                        </ExpandableSection>
                    ))}
            </Stack>
        );
    }

    const running = phase === "running";
    const canClose = !running || anyWatching;
    // Failed before anything was restarted: the selection can be changed and the update tried again
    const canRetry = phase === "done" && (!!error || !!result?.error);
    const backToPlan = () => {
        setError(null);
        setResult(null);
        setLog([]);
        setStates({});
        setAckedFor(null);
        setRound(r => r + 1);
        setPhase("plan");
    };
    const failed = phase === "done" && (!!error || !!result?.error);
    return (
        <Modal isOpen variant="large" onClose={canClose ? () => Dialogs.close() : undefined} aria-label="Update">
            <ModalHeader title={phase === "plan" ? `Update ${plural(chosen.length, "image", "images")}` : running ? "Updating…" : failed ? "Update failed" : "Update finished"} />
            <ModalBody>{body}</ModalBody>
            <ModalFooter>
                {phase === "plan" &&
                    <>
                        <Button variant="primary" onClick={start} isDisabled={!chosen.length || !pinsReady || plan.blockers.length > 0}>Update &amp; restart</Button>
                        <Button variant="link" onClick={() => Dialogs.close()}>Cancel</Button>
                        <span className="quadlet-subtle quadlet-small">
                            {plural(plan.affected.length, "service restarts", "services restart")}
                            {plan.cascadeOnly.length > 0 && ` · ${plan.cascadeOnly.map(u => u.name).join(", ")} ${plan.cascadeOnly.length === 1 ? "is" : "are"} briefly down while ${plan.cascadeOnly.length === 1 ? "its" : "their"} dependency restarts`}
                        </span>
                    </>}
                {canRetry && <Button variant="primary" onClick={backToPlan}>Back to plan</Button>}
                {phase !== "plan" && <Button variant="secondary" onClick={() => Dialogs.close()} isDisabled={!canClose}>Close</Button>}
            </ModalFooter>
        </Modal>
    );
};
