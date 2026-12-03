/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * Runs the host-side Python. The scripts are bundled as text and concatenated (quadlet.py + refs.py + ...);
 * python.spawn would pass them in one argv element, which Linux limits to 128 KiB, so a small bootstrap
 * reads the program from stdin instead (length-prefixed, UTF-8), and the rest of stdin is the request.
 */

import * as python from 'python';

const BOOT = [
    "import io, sys",
    "raw = sys.stdin.buffer",
    "n = int(raw.readline())",
    "src = raw.read(n).decode('utf-8')",
    "sys.stdin = io.TextIOWrapper(raw, encoding='utf-8')",
    "exec(compile(src, 'cockpit-quadlets', 'exec'), {'__name__': '__main__', '__builtins__': __builtins__})",
].join("\n");

export function spawnScript(pieces: string[], input = "") {
    const src = pieces.join("\n");
    const bytes = new TextEncoder().encode(src).length;
    const proc = python.spawn(BOOT, [], { err: "message" });
    proc.input(`${bytes}\n${src}${input}`);
    return proc;
}
