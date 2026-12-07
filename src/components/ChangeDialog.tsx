/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * The one way files get changed: an optional form step, then a review of exactly what will happen (diffs
 * with secrets masked, renames, secrets, chmods, which services stop/restart/start) and the result of a
 * generator dry-run on a copy of the quadlet tree. Apply is only possible when the dry-run found no new
 * problems.
 */

import React, { useEffect, useRef, useState } from 'react';

import { Alert } from "@patternfly/react-core/dist/esm/components/Alert";
import { Button } from "@patternfly/react-core/dist/esm/components/Button";
import { Checkbox } from "@patternfly/react-core/dist/esm/components/Checkbox";
import { ExpandableSection } from "@patternfly/react-core/dist/esm/components/ExpandableSection";
import { Modal, ModalBody, ModalFooter, ModalHeader } from "@patternfly/react-core/dist/esm/components/Modal";
import { Spinner } from "@patternfly/react-core/dist/esm/components/Spinner";
import { Flex } from "@patternfly/react-core/dist/esm/layouts/Flex";
import { Stack } from "@patternfly/react-core/dist/esm/layouts/Stack";
import { useDialogs } from "dialogs.jsx";

import { errorMessage } from '../lib/backend';
import { EditError, applyChange, validateChange } from '../lib/edit';
import type { ApplyResult, Change, Validation } from '../lib/edit';
import { tildify } from '../lib/format';
import type { Plan } from '../lib/plans';
import { fileKind } from '../lib/secrets';
import type { Inventory } from '../lib/types';

import { MaskedDiff } from './FileViews';
import { useApp } from './common';

interface Err { message: string; detail?: string | null }
const toErr = (e: unknown): Err => ({ message: errorMessage(e), detail: e instanceof EditError ? e.detail : null });

export const ErrorAlert = ({ error, title }: { error: Err, title?: string }) => (
    <Alert variant="danger" isInline title={title ?? error.message}>
        {title && <div>{error.message}</div>}
        {error.detail && <pre className="quadlet-pre quadlet-small">{error.detail}</pre>}
    </Alert>
);

const shortPath = (p: string, quadletDir: string, home: string) =>
    quadletDir && p.startsWith(quadletDir + "/")
        ? p.slice(quadletDir.length + 1)
        : tildify(p, home);

/* Non-diff operations only (stops, secrets, renames, chmods, unlinks); file edits speak for themselves in the diff */
const ChangeSummary = ({ change, quadletDir, home }: { change: Change, quadletDir: string, home: string }) => {
    const ops: React.ReactNode[] = [];
    if (change.stop?.length)
        ops.push(<>Stop <span className="quadlet-mono">{change.stop.join(", ")}</span></>);
    for (const s of change.secrets ?? [])
        ops.push(<>Create podman secret <span className="quadlet-mono">{s.name}</span>{s.from && ` (value of ${s.from})`}</>);
    for (const r of change.renames ?? [])
        ops.push(<>Rename <span className="quadlet-mono">{shortPath(r.from, quadletDir, home)}</span> to <span className="quadlet-mono">{shortPath(r.to, quadletDir, home)}</span></>);
    for (const c of change.chmods ?? [])
        ops.push(<>chmod {c.oldMode ? `${c.oldMode} → ` : ""}{c.mode} <span className="quadlet-mono">{shortPath(c.path, quadletDir, home)}</span></>);
    for (const u of change.unlinks ?? [])
        ops.push(<>Remove mask symlink <span className="quadlet-mono">{shortPath(u, quadletDir, home)}</span></>);
    if (!ops.length)
        return null;
    return <ol className="quadlet-plan">{ops.map((o, i) => <li key={i}>{o}</li>)}</ol>;
};

const ProblemLine = ({ p }: { p: { file: string | null; message: string } }) =>
    <div className="quadlet-mono">{p.file ? `${p.file}: ` : ""}{p.message}</div>;

const ValidationResult = ({ v }: { v: Validation }) => {
    const extraCount = (v.pendingExternal.length ? 1 : 0) + v.existing.length;
    const hasContent = v.errors.length > 0 || v.fixed.length > 0 || v.viaDropins.length > 0 ||
        v.restored.length > 0 || v.notGenerated.length > 0 || v.warnings.length > 0 || extraCount > 0;
    if (!hasContent)
        return null;
    return (
        <Stack hasGutter>
            {v.errors.length > 0 &&
                <Alert variant="danger" isInline title="The change doesn't pass validation, so it can't be applied">
                    {v.errors.map((e, i) => <ProblemLine key={i} p={e} />)}
                </Alert>}
            {v.errors.length === 0 && (v.fixed.length > 0 || v.viaDropins.length > 0) &&
                <Alert variant="success" isInline isPlain title={v.fixed.length > 0 ? `Fixes: ${v.fixed.map(e => `${e.file}: ${e.message}`).join("; ")}` : `Changes through the drop-in: ${v.viaDropins.join(", ")}`} />}
            {v.restored.length > 0 &&
                <Alert variant="info" isInline isPlain
                       title={`Generated again after this change: ${v.restored.map(r => r.service).join(", ")}`}>
                    They were skipped because of a problem this change fixes.
                </Alert>}
            {v.notGenerated.length > 0 &&
                <Alert variant="warning" isInline isPlain title={`No service is generated from ${v.notGenerated.join(", ")}`} />}
            {v.warnings.map(w => <Alert key={w} variant="warning" isInline isPlain title={w} />)}
            {extraCount > 0 &&
                <ExpandableSection toggleText={`${extraCount} other reload ${extraCount === 1 ? "note" : "notes"}`}>
                    <Stack hasGutter>
                        {v.pendingExternal.length > 0 &&
                            <div className="quadlet-small quadlet-subtle">
                                Also loads changes made outside Cockpit to <span className="quadlet-mono">{v.pendingExternal.map(p => p.service).join(", ")}</span> (not restarted).
                            </div>}
                        {v.existing.length > 0 &&
                            <div className="quadlet-small quadlet-subtle">
                                <div>Existing problems in other quadlet files (unchanged):</div>
                                {v.existing.map((e, i) => <ProblemLine key={i} p={e} />)}
                            </div>}
                    </Stack>
                </ExpandableSection>}
        </Stack>
    );
};

/* A reload also unloads services whose files broke outside Cockpit since the last reload, or switches them
 * to another copy. That's what the next reload by anyone does too, so it doesn't block, but it has to be
 * acknowledged by name. */
const PendingReload = ({ v, acked, setAcked, busy }: { v: Validation, acked: boolean, setAcked: (b: boolean) => void, busy: boolean }) => {
    const items = [...v.pendingUnloads, ...v.pendingSwitches];
    if (!items.length)
        return null;
    const names = items.map(p => p.service);
    return (
        <Alert variant="warning" isInline title="Applying reloads systemd, which will also:">
            <ul className="quadlet-plan-sub">
                {v.pendingUnloads.map(p => (
                    <li key={p.service}>
                        <span className="quadlet-mono">{p.service}</span> {p.consequence}{" "}
                        <span className="quadlet-subtle">({p.source}: {p.cause})</span>
                    </li>
                ))}
                {v.pendingSwitches.map(p => (
                    <li key={p.service}><span className="quadlet-mono">{p.service}</span> {p.consequence}</li>
                ))}
            </ul>
            <Checkbox id="ack-pending" isChecked={acked} isDisabled={busy} onChange={(_ev, c) => setAcked(c)}
                      label={`I understand that ${names.join(", ")} will be affected`} />
        </Alert>
    );
};

export const ChangeDialog = ({ title, build, form, formValid = true, reviewLabel = "Review", variant = "large" }: {
    title: string,
    build: (inventory: Inventory) => Promise<Plan>, // gets the live inventory, as it is when the review starts
    form?: React.ReactNode, // shown first; "Review" builds the plan from it
    formValid?: boolean,
    reviewLabel?: string,
    variant?: "medium" | "large",
}) => {
    const Dialogs = useDialogs();
    const { refresh, toast, inventory } = useApp();
    const home = inventory?.home ?? "";
    const quadletDir = inventory?.quadletDir ?? "";
    const [step, setStep] = useState<"form" | "review" | "done">(form ? "form" : "review");
    const [plan, setPlan] = useState<Plan | null>(null);
    const [validation, setValidation] = useState<Validation | null>(null);
    const [checked, setChecked] = useState<Record<string, boolean>>({});
    const [error, setError] = useState<Err | null>(null);
    const [applyFailed, setApplyFailed] = useState(false);
    const [retrying, setRetrying] = useState(false);
    const [progress, setProgress] = useState<string | null>(null);
    const [result, setResult] = useState<ApplyResult | null>(null);
    const [acked, setAcked] = useState(false);
    const reviewSeq = useRef(0);

    const review = (inv: Inventory | null = inventory) => {
        if (!inv)
            return;
        const mine = ++reviewSeq.current;
        setStep("review");
        setError(null);
        setApplyFailed(false);
        setRetrying(false);
        setPlan(null);
        setValidation(null);
        setAcked(false);
        build(inv)
                .then(p => {
                    if (mine !== reviewSeq.current)
                        return null;
                    setPlan(p);
                    setChecked(Object.fromEntries(p.actions.map(a => [a.service + a.verb, a.checked])));
                    return validateChange(p.change);
                })
                .then(v => {
                    if (v && mine === reviewSeq.current)
                        setValidation(v);
                })
                .catch(e => {
                    if (mine === reviewSeq.current)
                        setError(toErr(e));
                });
    };
    const reviewAgain = () => {
        const mine = ++reviewSeq.current;
        setRetrying(true);
        setError(null);
        refresh(true).then(inv => {
            if (mine !== reviewSeq.current)
                return;
            if (!inv) {
                setRetrying(false);
                setError({ message: "Could not refresh quadlets before re-reviewing" });
                return;
            }
            review(inv);
        });
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
    useEffect(() => { if (!form) review(); }, []);

    // Every service the tree generates after the change, not only those of touched files: a dependent that
    // stops with a changed unit (Requires=) must still be offered "start again"
    const generated = new Set([...validation?.generated ?? [], ...Object.values(validation?.services ?? {})]);
    // Services the change makes generate again are offered, unchecked: they were down, and starting them is
    // a decision of its own
    const restoredActions = (validation?.restored ?? [])
            .filter(r => !r.active && !(plan?.actions ?? []).some(a => a.service === r.service))
            .map(r => ({ service: r.service, verb: "start" as const, checked: false, label: `Start ${r.service} (generated again: ${r.source})` }));
    const actions = [...(plan?.actions ?? []).filter(a => !a.needsService || generated.has(a.service)), ...restoredActions];
    const needsAck = (validation?.pendingUnloads.length ?? 0) + (validation?.pendingSwitches.length ?? 0) > 0;

    const apply = () => {
        if (!plan || !validation)
            return;
        const change: Change = {
            ...plan.change,
            fingerprint: validation.fingerprint,
            ack: {
                unloads: validation.pendingUnloads.map(p => p.service),
                switches: validation.pendingSwitches.map(p => p.service),
            },
            restart: actions.filter(a => a.verb === "restart" && checked[a.service + a.verb]).map(a => a.service),
            start: actions.filter(a => a.verb === "start" && checked[a.service + a.verb]).map(a => a.service),
        };
        setError(null);
        setProgress("Starting…");
        applyChange(change, setProgress)
                .then(res => {
                    refresh(true);
                    setProgress(null);
                    if (res.restartError) {
                        setResult(res);
                        setStep("done");
                        return;
                    }
                    Dialogs.close();
                    toast(plan.successText, "success",
                          res.backups.length > 0
                              ? (
                                  <>
                                      {plan.change.label === "secrets" ? "Backup (0600; holds old plaintext values until deleted): " : "Backup: "}
                                      <span className="quadlet-mono">{res.backups.map(b => b.replace(/^.*\//, "")).join(", ")}</span>
                                  </>
                              )
                              : undefined);
                    plan.after?.();
                })
                .catch(e => {
                    refresh(true);
                    setProgress(null);
                    setApplyFailed(true);
                    setError(toErr(e));
                });
    };

    const busy = progress !== null;
    let body;
    let footer;
    if (step === "form") {
        body = form;
        footer = (
            <>
                <Button variant="primary" onClick={() => review()} isDisabled={!formValid}>{reviewLabel}</Button>
                <Button variant="link" onClick={() => Dialogs.close()}>Cancel</Button>
            </>
        );
    } else if (step === "done" && result) {
        body = (
            <Stack hasGutter>
                <Alert variant="warning" isInline title="The change was saved, but a service didn't come up">
                    <div>{result.restartError!.message}</div>
                    {result.restartError!.detail && <pre className="quadlet-pre quadlet-small">{result.restartError!.detail}</pre>}
                    <div>The unit's Logs tab usually says why. The previous file is kept as a backup (History tab).</div>
                </Alert>
            </Stack>
        );
        footer = <Button variant="secondary" onClick={() => { Dialogs.close(); plan?.after?.() }}>Close</Button>;
    } else {
        body = (
            <Stack hasGutter>
                {error && <ErrorAlert error={error} />}
                {!plan && !error && <Flex spaceItems={{ default: "spaceItemsSm" }}><Spinner size="md" /><span>Preparing the change…</span></Flex>}
                {plan &&
                    <>
                        {plan.summary && !plan.change.files.some(f => f.content !== null || f.original !== null) && <p>{plan.summary}</p>}
                        {plan.notes.map(n => <Alert key={n} variant="info" isInline isPlain title={n} />)}
                        <ChangeSummary change={plan.change} quadletDir={quadletDir} home={home} />
                        {plan.change.files.filter(f => f.content !== null || f.original !== null).map(f => {
                            const created = f.original === null;
                            const removed = f.content === null;
                            const same = created ? "Empty file." : removed ? "Empty file removed." : "No change.";
                            return (
                                <div key={f.path}>
                                    <div className="quadlet-diff-title">
                                        {shortPath(f.path, quadletDir, home)}
                                        {created && <span className="quadlet-subtle"> (new file)</span>}
                                        {removed && <span className="quadlet-subtle"> (removed)</span>}
                                    </div>
                                    <MaskedDiff oldText={f.original ?? ""} newText={f.content ?? ""} kind={fileKind(f.path)} same={same} />
                                </div>
                            );
                        })}
                        {!validation && !error && <Flex spaceItems={{ default: "spaceItemsSm" }}><Spinner size="md" /><span>Validating…</span></Flex>}
                        {validation && <ValidationResult v={validation} />}
                        {validation?.ok && <PendingReload v={validation} acked={acked} setAcked={setAcked} busy={busy} />}
                        {busy && <Flex spaceItems={{ default: "spaceItemsSm" }}><Spinner size="md" /><span>{progress}</span></Flex>}
                        {validation?.ok && actions.length > 0 &&
                            <Stack>
                                {actions.map(a => (
                                    <Checkbox key={a.service + a.verb} id={`action-${a.verb}-${a.service}`} label={a.label}
                                              isChecked={!!checked[a.service + a.verb]} isDisabled={busy}
                                              onChange={(_ev, v) => setChecked(c => ({ ...c, [a.service + a.verb]: v }))} />
                                ))}
                            </Stack>}
                    </>}
            </Stack>
        );
        footer = (
            <>
                {applyFailed
                    ? <Button variant="primary" onClick={reviewAgain} isLoading={retrying} isDisabled={busy || retrying}>Review again</Button>
                    : (
                        <Button variant="primary" onClick={apply} isLoading={busy}
                                isDisabled={busy || !plan || !validation?.ok || (needsAck && !acked)}>
                            {busy ? "Applying…" : plan?.applyLabel ?? "Apply"}
                        </Button>
                    )}
                {form && <Button variant="secondary" onClick={() => { reviewSeq.current++; setRetrying(false); setStep("form") }} isDisabled={busy}>Back</Button>}
                <Button variant="link" onClick={() => Dialogs.close()} isDisabled={busy}>Cancel</Button>
            </>
        );
    }

    return (
        <Modal isOpen variant={variant} onClose={busy ? undefined : () => Dialogs.close()} aria-label={title}>
            <ModalHeader title={plan?.title ?? title} />
            <ModalBody>{body}</ModalBody>
            <ModalFooter>{footer}</ModalFooter>
        </Modal>
    );
};
