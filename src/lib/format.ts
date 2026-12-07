/* SPDX-License-Identifier: LGPL-2.1-or-later */

// English only (no gettext): "1 quadlet", "3 quadlets"
export const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

// Boundary-safe home shortening: "/home/ed/x" -> "~/x", but "/home/edward/x" stays untouched
export function tildify(path: string, home: string): string {
    const base = home.replace(/\/+$/, "");
    if (!base)
        return path;
    if (path === base)
        return "~";
    return path.startsWith(base + "/") ? "~" + path.slice(base.length) : path;
}
