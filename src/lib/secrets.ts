/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * Which variables hold secrets (same rule as the plaintext-secret lint in helper.py), and masking them
 * in unit and environment files before they are shown.
 */

export const SECRET_RE = /(^|_)(PASS|PASSWD|PASSWORD|PASSPHRASE|SECRET|SECRET_KEY|TOKEN|API_?KEY|ACCESS_KEY|PRIVATE_KEY|CREDENTIALS?|DSN|DATABASE_URL|AUTH_KEY|SALT)(_|$)/i;
const EXEMPT_RE = /_(FILE|PATH|DIR|LENGTH|MIN_LENGTH|POLICY|METHOD|HASH_ALGO)$/i;

export const isSecretKey = (key: string) => SECRET_RE.test(key) && !EXEMPT_RE.test(key);

export const MASK = "••••••••";

export type FileKind = "unit" | "env" | "plain";

export function fileKind(path: string): FileKind {
    const name = path.split("/").pop() ?? "";
    if (/\.(container|pod|network|volume|kube|image|build|artifact|conf)$/.test(name) || /\.(container|pod|network|volume|kube|image|build)\./.test(name))
        return "unit";
    if (/(^|\.)env($|\.)/.test(name))
        return "env";
    return "plain";
}

/* Returns the line with secret values replaced, or null when it holds no secret */
export function maskLine(line: string, kind: FileKind): string | null {
    if (kind === "unit") {
        const m = line.match(/^(\s*Environment\s*=\s*)(.*)$/);
        if (!m)
            return null;
        let masked = false;
        // Tokens are KEY=value or "KEY=value with spaces"
        const rest = m[2].replace(/"([A-Za-z_][A-Za-z0-9_.]*)=([^"]*)"|([A-Za-z_][A-Za-z0-9_.]*)=(\S*)/g,
                                  (all, qkey, _qval, key) => {
                                      const k = qkey ?? key;
                                      if (!isSecretKey(k))
                                          return all;
                                      masked = true;
                                      return qkey ? `"${k}=${MASK}"` : `${k}=${MASK}`;
                                  });
        return masked ? m[1] + rest : null;
    }
    if (kind === "env") {
        const m = line.match(/^(\s*(?:export\s+)?)([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$/);
        return m && isSecretKey(m[2]) && m[3].trim() ? `${m[1]}${m[2]}=${MASK}` : null;
    }
    return null;
}
