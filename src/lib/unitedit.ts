/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * Line-wise editing of unit file text. Changes touch single lines in place; comments, blank lines, key
 * order, unknown keys and everything else stay exactly as they were. Nothing is ever regenerated from a
 * model.
 */

export interface Entry {
    section: string | null;
    key: string;
    value: string;
    start: number; // first line index
    end: number; // last line index (continuation lines with a trailing backslash)
    rev?: number; // how many edits the text had when this entry was read (see UnitText.resolve)
}

const KEY_RE = /^[A-Za-z][A-Za-z0-9_-]*$/;

/* Values that would let a change smuggle in extra lines or keys are refused outright */
export function checkValue(value: string): string {
    if (/[\r\n]/.test(value))
        throw new Error("Values can't contain line breaks");
    if (/\\$/.test(value))
        throw new Error("Values can't end with a backslash (it continues the line)");
    return value;
}

export function checkKey(key: string): string {
    if (!KEY_RE.test(key))
        throw new Error(`Invalid key name "${key}"`);
    return key;
}

/* Entries carry line indexes, and an edit can change the number of lines (setValue folds continuation
 * lines into one, insert and remove add or drop lines). Every edit is recorded, and an entry is mapped
 * through the edits made since it was read before it is used, so callers may edit several entries in any
 * order. Using an entry whose own lines were already replaced is a bug and throws. */
export class UnitText {
    lines: string[];
    private edits: { at: number; removed: number; added: number }[] = [];

    constructor(text: string) {
        const body = text.endsWith("\n") ? text.slice(0, -1) : text;
        this.lines = text === "" ? [] : body.split("\n");
    }

    private splice(at: number, removed: number, ...added: string[]) {
        this.lines.splice(at, removed, ...added);
        this.edits.push({ at, removed, added: added.length });
    }

    /* The entry's current line indexes */
    resolve(e: Entry): Entry {
        let { start, end } = e;
        for (const ed of this.edits.slice(e.rev ?? this.edits.length)) {
            if (start >= ed.at + ed.removed) {
                start += ed.added - ed.removed;
                end += ed.added - ed.removed;
            } else if (end >= ed.at) {
                throw new Error(`Internal error: ${e.key}= was already changed`);
            }
        }
        return { ...e, start, end, rev: this.edits.length };
    }

    toString(): string {
        return this.lines.length ? this.lines.join("\n") + "\n" : "";
    }

    entries(): Entry[] {
        const out: Entry[] = [];
        let section: string | null = null;
        for (let i = 0; i < this.lines.length; i++) {
            const t = this.lines[i].trim();
            if (!t || t.startsWith("#") || t.startsWith(";"))
                continue;
            if (t.startsWith("[") && t.endsWith("]")) {
                section = t.slice(1, -1);
                continue;
            }
            const start = i;
            let joined = t;
            while (joined.endsWith("\\") && i + 1 < this.lines.length)
                joined = joined.slice(0, -1) + " " + this.lines[++i].trim();
            const eq = joined.indexOf("=");
            if (eq < 0)
                continue;
            out.push({ section, key: joined.slice(0, eq).trim(), value: joined.slice(eq + 1).trim(), start, end: i, rev: this.edits.length });
        }
        return out;
    }

    find(section: string, key: string): Entry[] {
        return this.entries().filter(e => e.section === section && e.key === key);
    }

    sections(): { name: string; header: number; end: number }[] {
        const out: { name: string; header: number; end: number }[] = [];
        this.lines.forEach((l, i) => {
            const t = l.trim();
            if (t.startsWith("[") && t.endsWith("]")) {
                if (out.length)
                    out[out.length - 1].end = i;
                out.push({ name: t.slice(1, -1), header: i, end: this.lines.length });
            }
        });
        return out;
    }

    // "  Key = value" keeps its indentation and spacing around "="
    private formatLike(e: Entry, key: string, value: string): string {
        const m = this.lines[e.start].match(/^(\s*)[^=\s]+(\s*=\s*)/);
        return `${m ? m[1] : ""}${key}${m ? m[2] : "="}${value}`;
    }

    /* Returns the entry as it is now: one line */
    setValue(entry: Entry, value: string): Entry {
        const e = this.resolve(entry);
        this.splice(e.start, e.end - e.start + 1, this.formatLike(e, e.key, checkValue(value)));
        return { ...e, value, end: e.start, rev: this.edits.length };
    }

    renameKey(entry: Entry, key: string): Entry {
        const e = this.resolve(entry);
        this.splice(e.start, e.end - e.start + 1, this.formatLike(e, checkKey(key), e.value));
        return { ...e, key, end: e.start, rev: this.edits.length };
    }

    remove(entry: Entry) {
        const e = this.resolve(entry);
        this.splice(e.start, e.end - e.start + 1);
    }

    /* Insert Key=value after a given entry, else after the last entry of the section (creating the section,
     * before [Install] when there is one, if it doesn't exist). Returns the new line's index. */
    insert(section: string, key: string, value: string, after?: Entry): number {
        const line = `${checkKey(key)}=${checkValue(value)}`;
        if (after) {
            const a = this.resolve(after);
            this.splice(a.end + 1, 0, line);
            return a.end + 1;
        }
        const sec = this.sections().find(s => s.name === section);
        if (!sec) {
            const install = this.sections().find(s => s.name === "Install");
            if (install) {
                this.splice(install.header, 0, `[${section}]`, line, "");
                return install.header + 1;
            }
            const blank = this.lines.length && this.lines[this.lines.length - 1].trim() !== "" ? [""] : [];
            this.splice(this.lines.length, 0, ...blank, `[${section}]`, line);
            return this.lines.length - 1;
        }
        const inSection = this.entries().filter(e => e.section === section && e.start > sec.header && e.start < sec.end);
        const at = inSection.length ? inSection[inSection.length - 1].end + 1 : sec.header + 1;
        this.splice(at, 0, line);
        return at;
    }
}

/* ---------- Environment= values ---------- */

export interface EnvToken {
    raw: string;
    start: number;
    end: number;
    key: string;
    val: string;
    unbalanced: boolean;
}

/* systemd splits Environment= like extract_first_word(EXTRACT_UNQUOTE): quotes (' or ") may appear
 * anywhere inside a word (e.g. KEY="a b", "KEY=a b", 'KEY=a b'), and backslash escapes the next char.
 * Note: C-style escapes (\n, \t, \xNN) are not expanded here; secretProblem() refuses any token whose raw
 * text contains a backslash so automated secret migration never misinterprets escaped values. */
export function envTokens(value: string): EnvToken[] {
    const out: EnvToken[] = [];
    let i = 0;
    const len = value.length;
    while (i < len) {
        while (i < len && /\s/.test(value[i]))
            i++;
        if (i >= len)
            break;
        const start = i;
        let cur = "";
        let q: string | null = null;
        while (i < len) {
            const c = value[i];
            if (q) {
                if (c === "\\" && i + 1 < len) {
                    cur += value[i + 1];
                    i += 2;
                    continue;
                }
                if (c === q)
                    q = null;
                else
                    cur += c;
            } else if (c === '"' || c === "'") {
                q = c;
            } else if (c === "\\" && i + 1 < len) {
                cur += value[i + 1];
                i += 2;
                continue;
            } else if (/\s/.test(c)) {
                break;
            } else {
                cur += c;
            }
            i++;
        }
        const end = i;
        const eq = cur.indexOf("=");
        out.push({
            raw: value.slice(start, end),
            start,
            end,
            key: eq > 0 ? cur.slice(0, eq) : "",
            val: eq > 0 ? cur.slice(eq + 1) : "",
            unbalanced: q !== null,
        });
    }
    return out;
}

/* ---------- paths ---------- */

// The subset of systemd specifiers quadlet paths use; relative paths are relative to the unit file
export function expandPath(value: string, unitDir: string, home: string): string | null {
    const v = value.replace(/%h/g, home);
    if (v.startsWith("%") || v.startsWith("~"))
        return null;
    const abs = v.startsWith("/") ? v : unitDir + "/" + v;
    const parts: string[] = [];
    for (const p of abs.split("/")) {
        if (p === "" || p === ".")
            continue;
        if (p === "..")
            parts.pop();
        else
            parts.push(p);
    }
    return "/" + parts.join("/");
}
