/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * Image reference helpers for applying updates. No imports, so test/unit can run them with plain node.
 */

export const withTag = (name: string, tag: string) => name.replace(/:[^:/@]+$/, "") + ":" + tag;

export const isShortImage = (name: string): boolean => {
    if (!name || name.startsWith("$") || /\.(image|build)$/.test(name))
        return false;
    const n = name.split("@")[0];
    const first = n.split("/")[0];
    return !n.includes("/") || !(first.includes(".") || first.includes(":") || first === "localhost");
};

/* Fully qualified the way short-name resolution usually ends up (docker.io), as refs.py normalize_image */
export function normalizeImage(name: string): string {
    if (!name || name.startsWith("$") || /\.(image|build)$/.test(name))
        return name;
    let n = name.split("@")[0];
    if (isShortImage(n))
        n = "docker.io/" + n;
    if (n.startsWith("docker.io/") && n.split("/").length === 2)
        n = "docker.io/library/" + n.slice("docker.io/".length);
    if (!n.slice(n.lastIndexOf("/") + 1).includes(":"))
        n += ":latest";
    return n;
}
