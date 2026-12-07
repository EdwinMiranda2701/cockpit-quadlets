/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * Read-only file views: plain content, and a backup shown as a diff against the current file.
 */

import React, { useEffect, useId, useMemo, useRef, useState } from 'react';

import { Alert } from "@patternfly/react-core/dist/esm/components/Alert";
import { Button } from "@patternfly/react-core/dist/esm/components/Button";
import { Modal, ModalBody, ModalHeader } from "@patternfly/react-core/dist/esm/components/Modal";
import { Spinner } from "@patternfly/react-core/dist/esm/components/Spinner";
import { Switch } from "@patternfly/react-core/dist/esm/components/Switch";
import { ToggleGroup, ToggleGroupItem } from "@patternfly/react-core/dist/esm/components/ToggleGroup";
import { Tooltip } from "@patternfly/react-core/dist/esm/components/Tooltip";
import { Flex } from "@patternfly/react-core/dist/esm/layouts/Flex";
import { Stack } from "@patternfly/react-core/dist/esm/layouts/Stack";

import cockpit from 'cockpit';
import * as timeformat from 'timeformat';

import { errorMessage, readFile } from '../lib/backend';
import { diffLines, withContext } from '../lib/diff';
import { fileKind, maskLine } from '../lib/secrets';
import type { FileKind } from '../lib/secrets';
import type { Backup } from '../lib/types';

import { useApp } from './common';

export interface Loaded { value?: string | null; error?: string }

/* Loads again when key changes (synchronously returning loading so old text never flashes under new masking rules)
 * or quietly when rev bumps or reloadMs ticks. */
export function useText(load: () => Promise<string | null>, key: string, reloadMs?: number, rev?: number): Loaded {
    const [state, setState] = useState<Loaded & { key: string }>({ key });
    const latest = useRef(load);
    latest.current = load;
    useEffect(() => {
        let live = true;
        let seq = 0;
        const run = () => {
            const mine = ++seq;
            latest.current().then(
                value => live && mine === seq && setState(s => s.key === key && s.value === value && !s.error ? s : { key, value }),
                // a reload that fails keeps what is shown for the same key
                e => live && mine === seq && setState(s => s.key === key && s.value !== undefined ? s : { key, error: errorMessage(e) }));
        };
        run();
        const timer = reloadMs ? window.setInterval(() => { if (!document.hidden && !cockpit.hidden) run(); }, reloadMs) : null;
        return () => {
            live = false;
            if (timer !== null)
                window.clearInterval(timer);
        };
    // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [key, reloadMs, rev]);
    return state.key === key ? state : {};
}

export const Text = ({ state, empty, follow }: { state: Loaded, empty?: string, follow?: boolean }) => {
    const preRef = useRef<HTMLPreElement>(null);
    const pinned = useRef(true);
    useEffect(() => {
        const el = preRef.current;
        if (follow && pinned.current && el)
            el.scrollTop = el.scrollHeight;
    }, [follow, state.value]);
    if (state.error)
        return <Alert variant="warning" isInline title={state.error} />;
    if (state.value === undefined)
        return <div className="quadlet-loading"><Spinner size="lg" /></div>;
    if (!state.value && empty)
        return <p className="quadlet-subtle">{empty}</p>;
    return (
        <pre ref={preRef} className="quadlet-pre"
             onScroll={follow
                 ? () => {
                     const el = preRef.current;
                     if (el)
                         pinned.current = el.scrollHeight - el.scrollTop - el.clientHeight < 24;
                 }
                 : undefined}>
            {state.value ?? ""}
        </pre>
    );
};

/* Unit and env files: section headers and comments styled, secret values masked until revealed */
export const MaskedText = ({ text, kind }: { text: string, kind: FileKind }) => {
    const [reveal, setReveal] = useState(false);
    const id = useId();
    const lines = text.replace(/\n$/, "").split("\n")
            .map(l => ({ text: l, masked: maskLine(l, kind) }));
    const anyMasked = lines.some(l => l.masked !== null);
    if (kind === "plain")
        return <pre className="quadlet-pre">{text}</pre>;
    return (
        <Stack hasGutter>
            {anyMasked &&
                <Switch id={id} label="Show secret values" isChecked={reveal}
                        onChange={(_ev, v) => setReveal(v)} className="quadlet-small" />}
            <pre className="quadlet-pre quadlet-source">
                {lines.map((l, i) => {
                    const t = l.text.trim();
                    const cls = l.masked !== null ? "secret" : /^\[.+\]$/.test(t) ? "section" : /^[#;]/.test(t) ? "comment" : undefined;
                    return <div key={i} className={cls}>{(l.masked !== null && !reveal ? l.masked : l.text) || " "}</div>;
                })}
            </pre>
        </Stack>
    );
};

export const FileView = ({ path }: { path: string }) => {
    const { rev } = useApp();
    const state = useText(() => readFile(path), path, undefined, rev);
    if (state.error || state.value === undefined || !state.value)
        return <Text state={state} />;
    return <MaskedText text={state.value} kind={fileKind(path)} />;
};

export const backupLabel = (b: Backup) =>
    `${b.label}${b.timestamp ? " · " + timeformat.dateTime(new Date(b.timestamp)) : ""}`;

/* Line diff; secret values are masked (unit and env files) unless `reveal` */
export const Diff = ({ oldText, newText, kind = "plain", reveal = true, same = "Identical to the current file." }: {
    oldText: string, newText: string, kind?: FileKind, reveal?: boolean, same?: string,
}) => {
    const lines = useMemo(() => withContext(diffLines(oldText, newText)), [oldText, newText]);
    if (!lines.some(l => l && l.kind !== "same"))
        return <p className="quadlet-subtle">{same}</p>;
    const show = (text: string) => reveal ? text : maskLine(text, kind) ?? text;
    return (
        <pre className="quadlet-pre quadlet-diff">
            {lines.map((l, i) => l === null
                ? <div key={i} className="gap">⋯</div>
                : <div key={i} className={l.kind}>{l.kind === "add" ? "+ " : l.kind === "del" ? "- " : "  "}{show(l.text)}</div>)}
        </pre>
    );
};

/* Diff with a "Show secret values" switch when anything in it is masked */
export const MaskedDiff = ({ oldText, newText, kind, same }: { oldText: string, newText: string, kind: FileKind, same?: string }) => {
    const [reveal, setReveal] = useState(false);
    const id = useId();
    const anyMasked = kind !== "plain" && [...oldText.split("\n"), ...newText.split("\n")].some(l => maskLine(l, kind) !== null);
    return (
        <Stack hasGutter>
            {anyMasked && <Switch id={id} label="Show secret values" isChecked={reveal} onChange={(_ev, v) => setReveal(v)} className="quadlet-small" />}
            <Diff oldText={oldText} newText={newText} kind={kind} reveal={reveal || !anyMasked} {...same && { same }} />
        </Stack>
    );
};

export const BackupView = ({ backup, current, onRestore }: { backup: string, current: string, onRestore?: () => void }) => {
    const { rev } = useApp();
    const [mode, setMode] = useState<"diff" | "full">("diff");
    const state = useText(() => Promise.all([readFile(backup), readFile(current)]).then(([a, b]) => JSON.stringify([a, b])),
                          backup + current, undefined, rev);
    let body;
    let disabledReason: string | null = null;
    if (state.error || state.value === undefined)
        body = <Text state={state} />;
    else {
        const [a, b] = JSON.parse(state.value!) as [string | null, string | null];
        if (a === null)
            disabledReason = "Backup file no longer exists";
        else if (b === null)
            disabledReason = "Current file no longer exists";
        else if (a === b)
            disabledReason = "Backup is identical to the current file";
        body = mode === "diff" ? <MaskedDiff oldText={a ?? ""} newText={b ?? ""} kind={fileKind(current)} /> : <MaskedText text={a ?? ""} kind={fileKind(current)} />;
    }
    const restoreBtn = onRestore && state.value !== undefined && !state.error && (
        <Button variant="secondary" size="sm" isAriaDisabled={!!disabledReason} onClick={disabledReason ? undefined : onRestore}>
            Restore…
        </Button>
    );
    return (
        <Stack hasGutter>
            <Flex alignItems={{ default: "alignItemsCenter" }} justifyContent={{ default: "justifyContentSpaceBetween" }}>
                <ToggleGroup aria-label="Backup view" isCompact>
                    <ToggleGroupItem text="Changes since this backup" isSelected={mode === "diff"} onChange={() => setMode("diff")} />
                    <ToggleGroupItem text="Backup content" isSelected={mode === "full"} onChange={() => setMode("full")} />
                </ToggleGroup>
                {restoreBtn && (disabledReason ? <Tooltip content={disabledReason}>{restoreBtn}</Tooltip> : restoreBtn)}
            </Flex>
            {body}
        </Stack>
    );
};

/* A file opened from a list: plain view, or a diff when it is a backup of another file */
export interface OpenFile { path: string; title: string; backupOf?: string | null; onEdit?: () => void; onRestore?: () => void }

export const FileModal = ({ file, onClose }: { file: OpenFile | null, onClose: () => void }) => (
    <Modal isOpen={!!file} onClose={onClose} variant="large" aria-label={file?.title ?? "File"}>
        {file && (
            <ModalHeader title={file.title} description={<span className="quadlet-mono">{file.path}</span>}
                         help={file.onEdit && (
                             <Button variant="secondary" size="sm" onClick={() => { const edit = file.onEdit!; onClose(); edit() }}>
                                 Edit file
                             </Button>
                         )} />
        )}
        <ModalBody>
            {file && (file.backupOf
                ? (
                    <BackupView backup={file.path} current={file.backupOf}
                        {...file.onRestore && { onRestore: () => { const restore = file.onRestore!; onClose(); restore() } }} />
                )
                : <FileView path={file.path} />)}
        </ModalBody>
    </Modal>
);
