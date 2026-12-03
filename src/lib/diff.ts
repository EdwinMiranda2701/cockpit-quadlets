/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * Line diff (LCS) for comparing a backup with the current file. Unit and config files are small, so
 * O(n·m) is fine; larger inputs fall back to a plain "everything changed" diff.
 */

export type DiffLine = { kind: "same" | "add" | "del"; text: string; oldNo: number | null; newNo: number | null };

const MAX_CELLS = 4_000_000;

export function diffLines(oldText: string, newText: string): DiffLine[] {
    const a = oldText.replace(/\n$/, "").split("\n");
    const b = newText.replace(/\n$/, "").split("\n");
    if (a.length * b.length > MAX_CELLS)
        return [
            ...a.map((text, i) => ({ kind: "del" as const, text, oldNo: i + 1, newNo: null })),
            ...b.map((text, i) => ({ kind: "add" as const, text, oldNo: null, newNo: i + 1 })),
        ];
    // lcs[i][j] = length of the LCS of a[i..] and b[j..]
    const lcs = Array.from({ length: a.length + 1 }, () => new Uint32Array(b.length + 1));
    for (let i = a.length - 1; i >= 0; i--)
        for (let j = b.length - 1; j >= 0; j--)
            lcs[i][j] = a[i] === b[j] ? lcs[i + 1][j + 1] + 1 : Math.max(lcs[i + 1][j], lcs[i][j + 1]);
    const out: DiffLine[] = [];
    let i = 0;
    let j = 0;
    while (i < a.length || j < b.length) {
        if (i < a.length && j < b.length && a[i] === b[j]) {
            out.push({ kind: "same", text: a[i], oldNo: i + 1, newNo: j + 1 });
            i++;
            j++;
        } else if (i < a.length && (j === b.length || lcs[i + 1][j] >= lcs[i][j + 1])) {
            out.push({ kind: "del", text: a[i], oldNo: i + 1, newNo: null });
            i++;
        } else {
            out.push({ kind: "add", text: b[j], oldNo: null, newNo: j + 1 });
            j++;
        }
    }
    return out;
}

// Keep `context` unchanged lines around each change; collapse the rest into a gap marker (null)
export function withContext(lines: DiffLine[], context = 3): (DiffLine | null)[] {
    const keep = lines.map(() => false);
    lines.forEach((l, idx) => {
        if (l.kind !== "same")
            for (let k = Math.max(0, idx - context); k <= Math.min(lines.length - 1, idx + context); k++)
                keep[k] = true;
    });
    const out: (DiffLine | null)[] = [];
    lines.forEach((l, idx) => {
        if (keep[idx])
            out.push(l);
        else if (out.length === 0 || out[out.length - 1] !== null)
            out.push(null);
    });
    return out;
}
