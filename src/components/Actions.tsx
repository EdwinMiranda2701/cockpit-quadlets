/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * Dialogs behind every action that changes something: they collect input where needed and hand a plan to
 * ChangeDialog, which validates and applies it. useActions() opens them.
 */

import React, { useEffect, useMemo, useState } from 'react';

import { Alert } from "@patternfly/react-core/dist/esm/components/Alert";
import { Button } from "@patternfly/react-core/dist/esm/components/Button";
import { Checkbox } from "@patternfly/react-core/dist/esm/components/Checkbox";
import { Form, FormGroup, FormHelperText } from "@patternfly/react-core/dist/esm/components/Form";
import { HelperText, HelperTextItem } from "@patternfly/react-core/dist/esm/components/HelperText";
import { Modal, ModalBody, ModalFooter, ModalHeader } from "@patternfly/react-core/dist/esm/components/Modal";
import { Spinner } from "@patternfly/react-core/dist/esm/components/Spinner";
import { TextArea } from "@patternfly/react-core/dist/esm/components/TextArea";
import { TextInput } from "@patternfly/react-core/dist/esm/components/TextInput";
import { Stack } from "@patternfly/react-core/dist/esm/layouts/Stack";
import { useDialogs } from "dialogs.jsx";

import cockpit from 'cockpit';

import { errorMessage, readFile } from '../lib/backend';
import { cleanupObjects } from '../lib/edit';
import type { CleanupItem } from '../lib/edit';
import { stackHref } from '../lib/model';
import { kubeBlock } from '../lib/planlogic';
import {
    disablePlan, editPlan, enablePlan, findSecrets, holdPlan, lintFixPlan, reloadPlan,
    restorePlan, secretProblem, secretsPlan, unmaskPlan, NAME_RE
} from '../lib/plans';
import type { SecretChoice } from '../lib/plans';
import { maskLine } from '../lib/secrets';
import type { Inventory, Lint, OtherFile, Unit } from '../lib/types';
import type { UpdateEntry } from '../lib/updates';

import { ChangeDialog, ErrorAlert } from './ChangeDialog';
import { UpdateDialog } from './UpdateDialog';
import { useApp } from './common';

const Helper = ({ error, hint }: { error?: string | undefined, hint?: string | undefined }) => (error || hint)
    ? <FormHelperText><HelperText><HelperTextItem variant={error ? "error" : "default"}>{error ?? hint}</HelperTextItem></HelperText></FormHelperText>
    : null;

/* ---------- edit the unit file ---------- */

// A unit file, or a drop-in with the units it applies to
const EditDialog = ({ path, unitsOf }: { path: string, unitsOf: (inventory: Inventory) => Unit[] }) => {
    const [original, setOriginal] = useState<string | null>(null);
    const [text, setText] = useState("");
    const [error, setError] = useState<string | null>(null);
    const name = path.slice(path.lastIndexOf("/") + 1);
    useEffect(() => {
        readFile(path)
                .then(t => { setOriginal(t ?? ""); setText(t ?? "") })
                .catch(e => setError(errorMessage(e)));
    }, [path]);
    const hasSecrets = (original ?? "").split("\n").some(l => maskLine(l, "unit") !== null);
    const form = (
        <Stack hasGutter>
            {error && <Alert variant="danger" isInline title={error} />}
            {original === null && !error && <Spinner size="lg" />}
            {original !== null &&
                <>
                    {hasSecrets && <Alert variant="info" isInline isPlain title="This file has passwords in plain text; they are visible while you edit it." />}
                    <TextArea aria-label={`Contents of ${name}`} value={text} onChange={(_ev, v) => setText(v)}
                              className="quadlet-editor" rows={Math.min(32, Math.max(14, text.split("\n").length + 2))}
                              resizeOrientation="vertical" spellCheck={false} />
                    <span className="quadlet-subtle quadlet-small">
                        Review shows the diff and runs the quadlet generator on a copy of your quadlets before anything is written.
                    </span>
                </>}
        </Stack>
    );
    return (
        <ChangeDialog title={`Edit ${name}`} form={form} formValid={original !== null && text !== original}
                      build={inv => Promise.resolve(editPlan(path, unitsOf(inv), original!, text.endsWith("\n") || !text ? text : text + "\n"))} />
    );
};

/* ---------- plaintext secrets → podman secrets ---------- */

// The plan is built from the live inventory ChangeDialog passes in at review time
const SecretsDialog = ({ units }: { units: Unit[] }) => {
    const [choices, setChoices] = useState<SecretChoice[] | null>(null);
    const [error, setError] = useState<string | null>(null);
    useEffect(() => { findSecrets(units).then(setChoices, e => setError(errorMessage(e))) }, [units]);
    const usable = (choices ?? []).filter(c => !secretProblem(c.value, c));
    const nameError = (c: SecretChoice) => !NAME_RE.test(c.name)
        ? "Letters, digits, - _ . only"
        : (choices ?? []).some(o => o.name === c.name && o.value !== c.value) ? "Used for a different value" : undefined;
    const setName = (i: number, name: string) => setChoices(cs => cs!.map((c, j) => j === i ? { ...c, name } : c));
    const form = (
        <Stack hasGutter>
            {error && <Alert variant="danger" isInline title={error} />}
            {!choices && !error && <Spinner size="lg" />}
            {choices &&
                <>
                    <p>Each value goes into a podman secret (stored in podman's secret store, readable only by you). The unit then refers to it with <code>Secret=</code>, and the container gets the same variable.</p>
                    <Form onSubmit={ev => ev.preventDefault()}>
                        {choices.map((c, i) => (
                            <FormGroup key={c.unit.rel + c.variable} label={`${c.unit.name} · ${c.variable}`} fieldId={`secret-${i}`}>
                                <TextInput id={`secret-${i}`} value={c.name} onChange={(_ev, v) => setName(i, v)}
                                           isDisabled={!!secretProblem(c.value, c)}
                                           validated={nameError(c) ? "error" : "default"} />
                                <Helper error={secretProblem(c.value, c) ? `Skipped: the value ${secretProblem(c.value, c)}` : nameError(c)}
                                        hint={choices.some((o, j) => j !== i && o.name === c.name)
                                            ? `Same value as ${choices.filter((o, j) => j !== i && o.name === c.name).map(o => `${o.unit.name} ${o.variable}`)
                                                    .join(", ")}: one secret`
                                            : undefined} />
                            </FormGroup>
                        ))}
                    </Form>
                </>}
        </Stack>
    );
    return (
        <ChangeDialog title="Move passwords to podman secrets" form={form}
                      formValid={usable.length > 0 && !usable.some(nameError)}
                      build={inv => secretsPlan(usable, inv)} />
    );
};

/* ---------- unmanaged clean-up ---------- */

// The clean-up key of an image, shared with the Unmanaged tab so its selection and the dialog's match. An
// image without an ID goes by its names; one with neither can't be named to podman at all.
export const imageKey = (i: { id: string; names: string[] }) =>
    i.id ? "i:" + i.id : i.names.length ? "i:names:" + i.names.join(",") : null;

export interface CleanItem { key: string; kind: "container" | "volume" | "network" | "image"; label: string; item: CleanupItem; note: string | null; checked: boolean; disabled?: boolean }

export function cleanItems(inv: Inventory): CleanItem[] {
    const { containers, networks, volumes, images } = inv.unmanaged;
    // .kube units: their YAML isn't read, so no volume or image can be shown to be unused (edit.py refuses too)
    const kube = kubeBlock(inv, "removing volumes and images");
    const all: CleanItem[] = [
        ...containers.map(c => ({
            key: "c:" + c.id,
            kind: "container" as const,
            label: c.name,
            item: { kind: "container" as const, name: c.id, label: c.name, force: c.state === "running", key: "c:" + c.id },
            note: c.state === "running" ? "running: stopped and removed" : c.status,
            checked: c.state !== "running",
        })),
        ...volumes.map(v => ({
            key: "v:" + v.name,
            kind: "volume" as const,
            label: v.anonymous ? `${v.name.slice(0, 12)} (anonymous)` : v.name,
            item: { kind: "volume" as const, name: v.name, label: v.name, key: "v:" + v.name },
            note: v.usedBy.length ? `used by ${v.usedBy.join(", ")}` : "unused; its data is deleted",
            checked: !v.usedBy.length && !kube,
            disabled: !!kube,
        })),
        ...networks.map(n => ({
            key: "n:" + n.name,
            kind: "network" as const,
            label: n.name,
            item: { kind: "network" as const, name: n.name, label: n.name, key: "n:" + n.name },
            note: n.usedBy.length ? `used by ${n.usedBy.join(", ")}` : "unused",
            checked: !n.usedBy.length,
        })),
        ...images.map((i, n) => {
            const key = imageKey(i);
            return {
                key: key ?? `i:#${n}`,
                kind: "image" as const,
                label: i.names.length ? i.names.join(", ") : `<none> ${i.id}`,
                // By name, so an image with several tags only loses these; dangling ones by ID
                item: { kind: "image" as const, name: i.id || i.names[0] || "", names: i.names, label: i.names.join(", ") || i.id, key: key ?? `i:#${n}` },
                note: key
                    ? [
                        i.usedBy.length ? `used by ${i.usedBy.join(", ")}` : i.dangling ? "dangling" : "unused",
                        i.size ? cockpit.format_bytes(i.size) : null,
                    ].filter(Boolean).join(" · ")
                    : "podman reports neither an ID nor a name",
                checked: !!key && !i.usedBy.length && !kube,
                disabled: !!kube || !key,
            };
        }),
    ];
    // podman can list one object twice (an image under two storage roots): it is still one thing to remove
    return [...new Map(all.map(i => [i.key, i])).values()];
}

const KIND_TITLE = { container: "Containers", volume: "Volumes", network: "Networks", image: "Images" };

// preselect: the keys chosen on the Unmanaged tab; without it, everything unused starts selected
const CleanupDialog = ({ inventory: initial, preselect }: { inventory: Inventory, preselect?: string[] }) => {
    const Dialogs = useDialogs();
    const { inventory: live, refresh, toast } = useApp();
    // The live inventory, so a refresh after a run shows what is still there
    const inventory = live ?? initial;
    // Removed during this dialog: gone at once, without waiting for the refresh to land
    const [gone, setGone] = useState<ReadonlySet<string>>(() => new Set());
    const items = useMemo(() => cleanItems(inventory).filter(i => !gone.has(i.key)), [inventory, gone]);
    // Only the items there at open get a starting value: one a refresh brings in starts unchecked
    const [checked, setChecked] = useState<Record<string, boolean>>(() => Object.fromEntries(cleanItems(initial).map(i => [i.key, preselect ? preselect.includes(i.key) && !i.disabled : i.checked])));
    const [busy, setBusy] = useState<string | null>(null);
    const [failures, setFailures] = useState<{ label: string; message: string }[]>([]);
    const [removedCount, setRemovedCount] = useState(0);
    const selected = items.filter(i => !i.disabled && checked[i.key]);

    // Containers first, so the volumes, networks and images they held are free. edit.py checks each one
    // again on the host, under the same lock as edits and updates, right before removing it: a quadlet file
    // (stopped, disabled or a drop-in) or a container that uses it keeps it.
    const run = async () => {
        const order = ["container", "volume", "network", "image"];
        const items = [...selected].sort((a, b) => order.indexOf(a.kind) - order.indexOf(b.kind)).map(i => i.item);
        setFailures([]);
        setBusy("Removing…");
        let fails: { label: string; message: string }[];
        let removedKeys: string[] = [];
        try {
            const res = await cleanupObjects(items, setBusy);
            fails = res.failed;
            removedKeys = res.removedKeys ?? [];
        } catch (e) {
            fails = [{ label: "Clean-up", message: errorMessage(e) }];
        }
        const removed = removedKeys.length;
        if (removed) {
            setGone(g => new Set([...g, ...removedKeys]));
            setChecked(c => Object.fromEntries(Object.entries(c).filter(([k]) => !removedKeys.includes(k))));
        }
        setBusy(null);
        refresh();
        const what = `${removed} podman ${removed === 1 ? "object" : "objects"}`;
        if (fails.length) {
            setFailures(fails);
            setRemovedCount(removed);
            if (removed)
                toast(`Removed ${what}`);
        } else {
            Dialogs.close();
            toast(`Removed ${what}`);
        }
    };

    return (
        <Modal isOpen variant="medium" onClose={busy ? undefined : () => Dialogs.close()} aria-label="Clean up">
            <ModalHeader title="Clean up unmanaged podman objects" />
            <ModalBody>
                <Stack hasGutter>
                    {failures.length > 0 &&
                        <Alert variant="danger" isInline
                               title={`${failures.length} could not be removed` + (removedCount ? `; ${removedCount} ${removedCount === 1 ? "was" : "were"} removed` : "")}>
                            {failures.map(f => <div key={f.label}><strong>{f.label}</strong>: <span className="quadlet-mono">{f.message}</span></div>)}
                        </Alert>}
                    <p>This can't be undone — removed volumes lose their data. Each object is re-checked against all quadlets before removal.</p>
                    {(["volumes", "networks", "images"] as const).filter(c => !inventory.refs.complete[c]).map(c => (
                        <Alert key={c} variant="warning" isInline isPlain title={`No ${c} can be removed: not every quadlet file could be checked`}>
                            {inventory.refs.problems[c].slice(0, 5).map(p => <div key={p} className="quadlet-mono">{p}</div>)}
                        </Alert>
                    ))}
                    {kubeBlock(inventory, "removing volumes and images") &&
                        <Alert variant="info" isInline isPlain title="Volumes and images can't be removed here">
                            {kubeBlock(inventory, "removing volumes and images")}
                        </Alert>}
                    {inventory.refs.notes.map(n => <Alert key={n} variant="info" isInline isPlain title={n} />)}
                    {(["container", "volume", "network", "image"] as const).filter(k => items.some(i => i.kind === k)).map(k => (
                        <div key={k}>
                            <h3 className="quadlet-section-title">{KIND_TITLE[k]}</h3>
                            {items.filter(i => i.kind === k).map(i => (
                                <Checkbox key={i.key} id={`clean-${i.key}`} isChecked={!!checked[i.key]} isDisabled={!!busy || i.disabled}
                                          onChange={(_ev, v) => setChecked(c => ({ ...c, [i.key]: v }))}
                                          label={<span className="quadlet-mono">{i.label}</span>}
                                          description={i.note ?? undefined} />
                            ))}
                        </div>
                    ))}
                    {busy && <span><Spinner size="sm" /> {busy}</span>}
                </Stack>
            </ModalBody>
            <ModalFooter>
                <Button variant="danger" onClick={run} isDisabled={!selected.length || !!busy} isLoading={!!busy}>
                    Remove {selected.length}
                </Button>
                <Button variant="link" onClick={() => Dialogs.close()} isDisabled={!!busy}>{failures.length ? "Close" : "Cancel"}</Button>
            </ModalFooter>
        </Modal>
    );
};

/* ---------- systemd mask (systemctl --user mask) ---------- */

const SystemdUnmaskDialog = ({ unit }: { unit: Unit }) => {
    const Dialogs = useDialogs();
    const { refresh, toast } = useApp();
    const [error, setError] = useState<string | null>(null);
    const [busy, setBusy] = useState(false);
    const go = () => {
        setError(null);
        setBusy(true);
        cockpit.spawn(["systemctl", "--user", "unmask", "--", unit.service], { err: "message" })
                .then(() => { refresh(); Dialogs.close(); toast(`${unit.service} is unmasked`) })
                .catch(e => { setBusy(false); setError(errorMessage(e)) });
    };
    return (
        <Modal isOpen variant="small" onClose={busy ? undefined : () => Dialogs.close()} aria-label="Unmask">
            <ModalHeader title={`Unmask ${unit.service}`} />
            <ModalBody>
                <Stack hasGutter>
                    {error && <ErrorAlert error={{ message: error }} />}
                    <p>{unit.service} is masked in systemd (<code>systemctl --user mask</code>), so it can't start. Unmasking removes that symlink; the unit file isn't touched.</p>
                </Stack>
            </ModalBody>
            <ModalFooter>
                <Button variant="primary" onClick={go} isLoading={busy} isDisabled={busy}>Unmask</Button>
                <Button variant="link" onClick={() => Dialogs.close()} isDisabled={busy}>Cancel</Button>
            </ModalFooter>
        </Modal>
    );
};

/* ---------- entry points ---------- */

// The unit as the live inventory has it now (the one a dialog was opened with may be older)
const current = (inv: Inventory, unit: Unit) => inv.units.find(u => u.path === unit.path) ?? unit;

export function useActions() {
    const Dialogs = useDialogs();
    const { inventory, ready } = useApp();
    const show = (node: React.ReactNode) => { if (!Dialogs.isActive()) Dialogs.show(node); };
    const plan = (title: string, build: Parameters<typeof ChangeDialog>[0]["build"], variant: "medium" | "large" = "large") =>
        show(<ChangeDialog title={title} build={build} variant={variant} />);
    return {
        edit: (unit: Unit) => show(<EditDialog path={unit.path} unitsOf={inv => [current(inv, unit)]} />),
        // A drop-in: the review checks every unit it applies to (as the inventory has them at review time)
        editDropin: (path: string) => show(<EditDialog path={path}
                                                       unitsOf={inv => inv.units.filter(u => inv.dropins.find(d => d.path === path)?.appliesTo.includes(u.path))} />),
        restore: (backupPath: string, targetPath: string, unitsOf: (inv: Inventory) => Unit[], labelText: string) =>
            plan(`Restore ${targetPath.slice(targetPath.lastIndexOf("/") + 1)}`,
                 inv => restorePlan(backupPath, targetPath, unitsOf(inv), labelText)),
        hold: (unit: Unit, hold: boolean) => plan(hold ? `Hold ${unit.name}` : `Unhold ${unit.name}`, () => holdPlan(unit, hold)),
        disable: (unit: Unit) => plan(`Disable ${unit.file}`, inv => Promise.resolve({
            ...disablePlan(current(inv, unit), inv),
            after: () => cockpit.location.go(stackHref(unit.stack)),
        }), "medium"),
        enable: (file: OtherFile) => plan(`Enable ${file.name}`, () => Promise.resolve(enablePlan(file)), "medium"),
        unmask: (file: OtherFile) => plan(`Unmask ${file.name}`, () => Promise.resolve(unmaskPlan(file)), "medium"),
        systemdUnmask: (unit: Unit) => show(<SystemdUnmaskDialog unit={unit} />),
        fix: (id: string, pairs: { unit: Unit; lint: Lint }[]) => {
            const units = [...new Set(pairs.map(p => p.unit))];
            if (id === "plaintext-secret")
                show(<SecretsDialog units={units} />);
            else
                plan("Fix", inv => lintFixPlan(id, pairs.map(p => ({ ...p, unit: current(inv, p.unit) })), inv));
        },
        reload: () => plan("Review and reload", () => Promise.resolve(reloadPlan()), "medium"),
        cleanup: (preselect?: string[]) => show(<CleanupDialog inventory={inventory!} {...preselect && { preselect }} />),
        // Ready updates that touch these units (all of them when no units are given)
        updatesFor: (units?: Unit[]) => ready.filter(e => !units || e.units.some(u => units.includes(u))),
        update: (entries: UpdateEntry[], preselect?: string[]) =>
            show(<UpdateDialog entries={entries} {...preselect && { preselect }} />),
    };
}
