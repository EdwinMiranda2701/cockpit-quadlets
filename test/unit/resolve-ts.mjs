// SPDX-License-Identifier: LGPL-2.1-or-later
// node --import: resolve the extensionless relative imports of src/lib (esbuild's style) to their .ts file, so
// test/unit runs the page's own modules with plain node (type stripping).
import { registerHooks } from 'node:module';

registerHooks({
    resolve(specifier, context, next) {
        if (/^\.\.?\//.test(specifier) && !/\.(m?[jt]s|json|py)$/.test(specifier)) {
            try {
                return next(specifier + ".ts", context);
            } catch {
                // not a .ts module: resolve it as written
            }
        }
        return next(specifier, context);
    },
});
