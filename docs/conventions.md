# Conventions

**Principle:** the plugin should *feel native to Cockpit*: same styling, same shared components, same dark theme. But it is **not** a copy of cockpit-podman's UI. Its job is different: show your quadlets and everything related to them (stacks, networks, volumes, files, generator errors, the generated units), show what updates exist and what changed, and make updating and restarting easy. Its layout follows that job.

We study **cockpit-podman** mainly for **how it talks to podman and systemd**. It has years of fixes for edge cases, and we want to reuse that behavior and avoid repeating its bugs.

## Taken from Cockpit / cockpit-podman

| Area | What | Why |
|---|---|---|
| Build | starter-kit `Makefile` and cockpit-podman's `build.js` (SASS, rsync, compress). `pkg/lib`, `test/common` and `tools/node-modules` are vendored at **cockpit-podman's `COCKPIT_REPO_COMMIT`** (`124d811c`). | Standard Cockpit packaging. The `RSYNC_DEVEL` dev loop and `make devel-install` work as in every Cockpit project. |
| Styling | `patternfly-6-cockpit.scss`, `cockpit-dark-theme`, `page.scss`, `ct-card.scss`, `branding.css`, `ct-page-fill` | Looks native, and follows the shell's theme |
| Components | `pkg/lib`: `ListingTable`, `ListingPanel`, `EmptyStatePanel`, `WithDialogs`/`useDialogs`, `usePageLocation`, `python.ts` | Native behavior and accessibility for free. We use them where they fit and are free to use plain PatternFly where they don't. |
| Cockpit API | `import cockpit from 'cockpit'` with the official `pkg/lib/cockpit.d.ts` | Single source of truth |
| State badges | `Badge isRead` + `ct-badge-*` classes (running = info color, as in cockpit-podman) | The same state reads the same way in both pages |
| Host access | Helpers run through `pkg/lib/python.ts` (finds platform-python too); systemd `Manager.Reloading` subscription on the user bus, as in cockpit-podman's `subscribeDaemonReload` | Proven approach |
| Lint style | cockpit-podman's eslint and stylelint rules (4-space indent, logical CSS properties) | Code reads like the rest of Cockpit |

## Our own choices

- **English only.** No gettext, no `po/` and no po plugin; strings are plain. `src/lib/format.ts` has a small `plural()` helper.
- **React 19.3.1.** Cockpit core and cockpit-podman pin React 18. cockpit-podman's dependabot comment says "PF6 doesn't support React 19 yet", but that comment is stale: PatternFly 6.7.0 declares `react: ^17 || ^18 || ^19`. `pkg/lib` uses no API that React 19 removed; `propTypes` is just ignored. Each Cockpit page bundles its own React, so there is no conflict with the shell. Tested on the VM.
- **TypeScript 6.0.3, not 7.** This is the one real constraint: `typescript-eslint` 8.72 requires `typescript >=4.8.4 <6.1.0`. TypeScript 7 is the Go rewrite, and the lint tooling doesn't support it yet. Revisit when typescript-eslint does.
- **eslint 8.57.1 for now.** This is legacy: it's end-of-life, and Cockpit is stuck on it because `eslint-config-standard` never moved to flat config. Optional upgrade: eslint 10 flat config with typescript-eslint and the react plugins, porting the handful of style rules we care about.
- `tsconfig.json` sets `skipLibCheck: true`, because PatternFly's `.d.ts` files fail under `exactOptionalPropertyTypes`.
- **Live state** listens to more than `Reloading`: also `JobRemoved`, unit `ActiveState` changes and podman `health_status` events. This page is about live service state; cockpit-podman gets its state from podman events instead.
- **Layout.** The page is organized around stacks, updates and actions, not around mirroring the Podman containers page. **Current design (2026-11-23)**, merged from two concepts; it replaces Concept A (2026-11-04). The mockups for both were removed once the design was built; the code is the reference. **Since 2026-12-02 there are no tabs**: the stack list is the first view, updates and checks are done per stack on the stack's page (nothing updates or fixes several stacks at once), and Unmanaged is reached from under the list. Only what is waiting for something gets colour, and a line under its row with the reason and the action. Each stack shows its memory and CPU as plain figures. Stack rows don't highlight on hover and aren't clickable as a whole; names are links, and each row offers the one likely action. Networks and volumes are attributes of the services that use them, not rows. The detail pages keep Cockpit's list → detail pattern with breadcrumbs.

## Still to do

- `test/check-application` using cockpit's testlib against our VM. Prepare the VM the way `test/browser/browser.sh` does: an `admin`/`foobar` user and the bots key. Blocked on root access to the VM: testlib drives the machine as root over SSH, and `user` has no passwordless sudo.
- System scope: a second connection with `superuser: "require"`, following cockpit-podman's user and system connections.
