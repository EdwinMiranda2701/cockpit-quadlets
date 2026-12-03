# cockpit-quadlets

A Cockpit plugin for managing Podman **quadlets**: the `.container`, `.pod`, `.network`, `.volume`, `.kube`, `.image` and `.build` units under `~/.config/containers/systemd/` (user) or `/etc/containers/systemd/` (system).

cockpit-podman manages containers that already exist. This plugin manages the unit files they come from, the services systemd generates from those files, and what those services are doing right now.

## Goals

- **List and detail views.** Show each quadlet → its generated `.service` → its live state. Show quadlet-generator errors inline. Show the source file next to the generated unit. Show the `Requires=`/`Network=`/`Volume=` dependency graph.
- **Updates.** For each container, show what changed: the version it moves to, and a link to the project's releases page. Each quadlet gets a hold policy, so you can update the app but leave its database alone.
- **Honest apply.** Pull everything first and restart nothing if a pull fails, restart in `Requires=` order, then report each service's health and how to go back to the previous image. No automatic rollback: it can't undo a data migration.

## Design decisions so far

Taken from surveying real rootless quadlet hosts.

- User scope (rootless) is the main case. Assume no passwordless sudo, and linger enabled.
- A **stack is a directory** under `~/.config/containers/systemd/<stack>/`. Pods aren't used.
- Three tag styles need different update logic:
  - `:latest`: watch for a new digest.
  - A floating major like `:15`, `:8` or `:16-alpine`: watch for a new digest, and separately notify about newer majors.
  - An exact pin like `v1.56.1`: an update means rewriting `Image=`.
- `podman auto-update` can't be relied on: units often don't use `AutoUpdate=`. The plugin compares digests against the registry itself.
- `Pull=never` in a unit file means held. Units named `*.container.disabled` count as disabled.
- Version resolution, in order:
  1. The OCI version label, but only if it looks like the tag. Some images leak the base image's label, e.g. `24.04`.
  2. Env vars in the image (`PG_VERSION`, `MYSQL_VERSION`).
  3. Vendor labels (`com.clickhouse.build.version`).
  4. Matching the digest to a tag in the registry.
- Private registries are queried with the host's own podman login (`~/.config/containers/auth.json`).

## Layout

- `src/`: the plugin. `pkg/`, `test/common/` and `tools/` are vendored from cockpit by `make` and gitignored.
- `docs/`: `conventions.md` (what we take from Cockpit and what we don't).
- `packaging/`: RPM spec and Arch PKGBUILD templates; `make dist` / `make rpm` build the tarball and a noarch RPM (`org.cockpit_project.quadlets.metainfo.xml` is the AppStream file).

## Test environment

Test on a VM, never on a production host. An EL9 or EL10 VM (Rocky, Alma) with podman, cockpit-ws and linger enabled for a test user is enough; keep SELinux Enforcing so missing `:Z` labels show up.

## Installing on a server

On EL9 (Rocky, Alma, RHEL 9), install the RPM. It needs `cockpit-bridge` and podman 4.4 or newer.

```sh
git tag -a 1.1 -m 1.1     # each release needs a new tag; the version comes from `git describe`
make rpm-el9              # builds cockpit-quadlets-<version>-1.el9.noarch.rpm in a Rocky 9 container (needs podman)
scp cockpit-quadlets-*.el9.noarch.rpm server:/tmp/
ssh -t server sudo dnf install /tmp/cockpit-quadlets-<version>-1.el9.noarch.rpm   # the same command upgrades
```

Then log out of Cockpit and back in. **Quadlets** appears for every user, and each user sees their own quadlets. `sudo dnf remove cockpit-quadlets` takes it off. Without a new tag, a build after the tag gets a version like `1.0.3.gabc1234`, which dnf also sees as newer.

## Development

The project is built on Cockpit's [starter-kit](https://github.com/cockpit-project/starter-kit) and uses Cockpit's own styling and `pkg/lib` components, so it feels native. Its UI and features are its own. [cockpit-podman](https://github.com/cockpit-project/cockpit-podman) is the reference for how to talk to podman and systemd. See `docs/conventions.md`.

```sh
npm install
make                      # fetches pkg/lib + test/common from cockpit (pinned in the Makefile), builds dist/
npm run typecheck && npm run eslint && npm run stylelint
make unit-check           # pure-logic regression tests in test/unit/ (python3 stdlib + node --test, no VM; Node >= 22.18 or >= 23.6 strips the types)
RSYNC_DEVEL=user@test-vm make watch   # rebuild on change and rsync into ~/.local/share/cockpit/quadlets on the VM
make devel-install        # or: symlink dist/ into your own ~/.local/share/cockpit
```

After the first install, log out of Cockpit and back in; it reads package manifests at login. Later builds only need a page reload.

### How the plugin works (v0.4)

- `src/lib/helper.py` is bundled as text and run through `pkg/lib/python.ts` (`python.spawn`) as the logged-in user, the same way cockpit-podman runs `detect-quadlets.py`. It uses only the Python stdlib; Cockpit's bridge is Python, so python3 or platform-python is always present. It prints one JSON inventory containing:
  - each quadlet file, parsed;
  - its generated service name and resolved dependencies, parsed from the dry-run's stdout (`---name.service---` blocks; `Network=x.network` already appears there as `Requires=x-network.service`);
  - generator errors and permission-denied noise from the dry-run's stderr;
  - lints: unknown keys with a suggested fix (key table from podman 5.8.2's `podman-systemd.unit(5)`), plaintext secrets, bind mounts without `:Z`, missing `HealthCmd=`, app data inside the quadlet dir, short image names;
  - referenced files (drop-ins, `EnvironmentFile=`, bind mounts, `Yaml=`, …) with `%h`/relative paths resolved, and the backups of each;
  - `systemctl --user show` state (including masked units);
  - the podman container, matched by its `PODMAN_SYSTEMD_UNIT` label;
  - the local image each `Image=` resolves to now (`podman image inspect`, the lookup the update check uses, so short names resolve as podman runs them). The update report's own record of local images dates from its check; this is how the page notices images pulled, tagged or removed outside Cockpit;
  - unmanaged containers, networks, volumes and images (not created by any quadlet; networks and volumes carry no labels, so they are matched by name). Anything a quadlet file names counts as managed, including `Volume=name:/x` and `Network=name` without a `.volume`/`.network` unit, names with specifiers (`VolumeName=%N-data`, expanded in the creating and the using unit's context; one that can't be expanded blocks whatever it could match), volumes and networks in `PodmanArgs=`/`GlobalArgs=` (`-v`, `--volume`, `--mount`, `--network`, `--net`; anything unreadable there blocks removing any volume or network), disabled `*.disabled` units and drop-ins (`refs.py`, which is put in front of `helper.py`, `edit.py` and `update.py`): a stopped quadlet has no container, since they run with `--rm`.

  It takes about 0.2 s.
- **`.kube` units** are listed, started, stopped, edited and disabled like any other unit, and the references in the `.kube` file's own keys (`Network=`, `PublishPort=`, …) count normally. The YAML their `Yaml=` (and `ConfigMap=`) names is never read: without a YAML parser the plugin can't prove what a pod uses. So while any `.kube` source exists (enabled, `.kube.disabled`, shadowed or masked, in any search root), removing volumes and images is refused with "Kube units are present (…). Their YAML isn't inspected, so … can't be proven safe." (in the UI and again on the host). Image updates go ahead with a warning: a pod that uses one of the pulled images isn't restarted, so restart it yourself. One **Needs attention** item lists them.
- **Reading the tree** (`src/lib/quadlet.py`, in front of every host-side script). A port of podman 5.8.2's search: the roots come from the user manager's environment (`systemctl --user show-environment`: `$XDG_RUNTIME_DIR/containers/systemd`, `~/.config/containers/systemd`, `/etc/containers/systemd/users`, `/etc/containers/systemd/users/$UID`, or `QUADLET_UNIT_DIRS`), each walked depth-first in byte order with symlinks resolved and `*.d` directories skipped; unit files claim their name in search order (a file that fails to parse claims nothing and drops every unit of its directory); drop-ins are merged by specificity (`x.container.d`, template, dash prefixes, `container.d`), first file name wins. Each unit's merged reading is cross-checked against the generator's `[X-<Type>]` section; units podman reads differently are shown but no automated change (hold, pin, data move, rename, update) touches them. Directories owned by another UID that can't be read (sub-UID container data) are notes; anything else unreadable makes clean-up refuse that resource class.
- **Editing** (`src/lib/unitedit.ts`, `plans.ts`, `planlogic.ts`, `edit.py`, `components/ChangeDialog.tsx`). Every action that changes a file builds a *plan*: the new text of each file, computed line-wise from the current text (comments, key order, unknown keys and drop-ins stay; values with line breaks are refused), plus renames (only `x.container` ↔ `x.container.disabled`), chmods, podman secrets and which services to stop, restart or start. One review dialog shows it all (diffs with secrets masked) and runs `edit.py validate`, which copies every search root (unit and drop-in files, no data; symlinked files as regular files, so nothing written there reaches a link's target) to a temp dir, applies the plan there and runs the generator with `QUADLET_UNIT_DIRS` on the copies before and after the change. A change may not make anything worse: no service lost or generated from another file, no new generator error, no service whose generated unit changes unless the change's own file operations explain it (a drop-in the change writes, creates or removes touches every unit it applies to, before and after, and each of them is checked and listed in the review); errors the tree already has are listed with what they cost, and services the change makes generate again are offered to start (unchecked). Hold, unhold and pin edit only the unit file itself: when the effective `Pull=` or `Image=` comes from any drop-in (own, prefix, type or template), they are refused with the drop-in's name, in the UI and again on the host, and the drop-in is changed by hand. They are also checked for their result (`Pull=never`, the new `Image=`) in the generated unit. If the reload would also unload or switch services whose files changed outside Cockpit since the last reload, the review names them and Apply waits for an acknowledgement ("Review and reload" does the same with no file change). Then `systemd-analyze --user verify` on the services the plan touches, before and after, with a canary unit that proves it parsed them. Validation fails closed: if the generator or `systemd-analyze` can't run, times out, fails without naming a file, or exits 1 with any line that is about no unit or file, there is no result and no Apply. podman's errors about directories nothing in use can be in (another UID's app data inside a stack, a looping or unreadable link among app data) are listed as notes, not as problems the files have. Files that are symlinks are refused. `edit.py apply` takes the host lock (`$XDG_RUNTIME_DIR/cockpit-quadlets/lock`, shared by edits, updates and clean-up, so a second Cockpit session gets "another change is in progress"), refuses if the quadlet files changed since the review (a fingerprint of every unit, drop-in and their modes, and of the directories that hold them; app data churn in a stack doesn't count) or if stopping the plan's services would also stop something the plan doesn't list, or if what the reload would do to the live manager no longer matches the acknowledgement (projected on copies before anything is stopped or written), then stops services, creates secrets (`podman secret create NAME -`, value on stdin), renames, writes each file atomically next to a backup `<file>.before-<label>-<UTC timestamp>`, chmods, runs the generator on the real tree once more with the same comparison, runs `daemon-reload`, and undoes all of it if any step fails (files go back with their old mtime), starting again what was running. It reloads systemd while recovering only if its own reload already ran, and never when that reload would unload or switch a service nobody acknowledged (then it says so); it says "Everything was put back as it was" only when every undo, the reload and the restarts worked. Then it restarts only the services that were running (lesson 7) in one `systemctl` call, so systemd orders them.
  - `systemd-analyze --user verify` starts a test manager that binds `$XDG_RUNTIME_DIR/systemd/private` and replaces the real user manager's socket (afterwards `systemctl --user` says "Connection refused" until `daemon-reexec`). `edit.py` runs it with a private `XDG_RUNTIME_DIR`.
- `src/lib/updates.py` is the update checker, a stdlib-only registry v2 client run the same way. It only runs when the page loads with no report or a report older than a day, when the local images no longer match the report (once for each difference, so one a check can't settle doesn't repeat), or on **Check updates**. It HEADs each tag (free on Docker Hub) and only GETs manifests and configs when the digest changed. An image without a version label is named by the tag that has its digest: the remote one among the newest 8 tags of its family, the local one (possibly pulled long ago) among the newest 64, once, since the tag a digest was found under is cached by digest. Configs and those tags are cached by digest and the last report is kept in `~/.cache/cockpit-quadlets/`. It reads credentials from the host's `auth.json` but not from credential helpers.
- **Applying updates** (`src/lib/apply.ts`, `update.py`, `components/UpdateDialog.tsx`), from a stack's page ("Update…") or a service's update box. It does what you would do by hand (`podman pull`, then restart), checked and in order. **There is no automatic rollback and no data backup**: a new version may migrate its data, and putting the old image back can't undo that. If something breaks, you fix it; the result says how to go back to the previous image. The review lists the images (held ones and images shared with a held unit can't be chosen; database version bumps start unselected, rebuilds selected), then the plan: pulls, pin edits with their diff, the restart order computed from `Requires=`/`BindsTo=`/`PartOf=` (services that restart only because of the cascade are highlighted), how each service is watched, and notes: a running container that doesn't run its tag's current image (pulled but not restarted), `.kube` units (their pods aren't restarted), databases. `update.py` runs as one script with `refs.py` and `edit.py` in front of it, under the host lock, and:
  1. refuses, with nothing changed, if a held unit (`Pull=never`, also from a drop-in, also a broken or shadowed unit) uses a tag it would pull (a pin pulls its new tag), a unit that runs one of the moved tags isn't part of the review (a template's running instances included), a quadlet file can't be read, restarting the batch would also restart a running service the review doesn't list, or the pin's reload no longer matches the acknowledgement;
  2. notes each image's current ID (a lookup error only means "previous image unknown"), and pulls every destination once, two at a time. If any pull fails, nothing is restarted; the result says which pulls worked, and that their tags already point at the new image, so the services using them run it at their next restart;
  3. rewrites `Image=` of exact pins through `edit.py`'s apply (the same generator validation as any edit, a backup of the unit file, atomic write, daemon-reload). If that fails, nothing is restarted;
  4. restarts the running services whose image changed, plus what restarts with them (systemd's live dependencies), in one `systemctl --user restart`, so systemd orders the jobs (and waits for `Notify=healthy` units). Stopped services and inactive template instances aren't started;
  5. watches them and reports each one: **healthy** (its health check passes, 5 min limit), **running** (no health check, up for 60 s), **crash-looping** (auto-restart or a growing `NRestarts`) or **failed**, with where to read its log. Nothing is undone.

  Each image ends as **updated** (or **updated, service not running properly**), **up to date** (the pull brought the image that was already here), **pulled, not restarted** or **failed**, and shows its previous and new image ID with a copyable command that goes back by hand: `podman tag <old-id> <image> && systemctl --user restart <services>` (the image named in full, as podman resolved it: `podman tag <id> postgres:16` would create `localhost/postgres:16`, which then wins every short-name lookup and keeps the unit on the old image), or for a pin, the unit file's backup copied back, `daemon-reload` and a restart. podman keeps the previous image until it is pruned (it shows as dangling in Clean-up). The command only changes the image; it doesn't undo data changes the new version made. The request is built by `updateplan.ts`, which `test/unit` runs on helper.py's real inventory and feeds to update.py. Each destination is pulled once however it is spelled; digests are never pulled; short names go to podman as written (when podman can't resolve one without asking, as with short-name enforcing and no TTY, the pull fails and the message says to write `Image=` fully qualified). The Image= change is exactly the one shown in the review: a file changed since then stops the update. The update check runs again afterwards.
- **Live updates.** A reload is triggered (debounced 1 s) by:
  - systemd user-bus D-Bus signals: `Manager.Reloading`, as cockpit-podman uses, plus `JobRemoved` and unit `ActiveState` changes;
  - `podman events --filter event=health_status`. podman prints one for every run of every health check, so only an event whose status differs from what the page shows for that container reloads.

  A 60 s refresh is only a safety net. Nothing reloads while the page is hidden (another browser tab or another Cockpit page); it reloads once when it shows again. The Logs tab reads its last lines again every 5 s while it is open.
- **UI (English only)**. No tabs: the stack list is the first view, and updates and checks are done per stack, on the stack's own page. Nothing updates or fixes several stacks at once.
  - `#/` the stack list: host-level notices (files changed outside Cockpit, the generator not running, `.kube` units) as a strip, then one row per stack: its name (with a warning icon when its files have warnings, which leads to the stack's checks), a line per service (status dot, name, version, what an update would bring), and the stack's memory and CPU. A stack that is waiting for something comes first, with the reason and its action on a line under it: a failed service (Logs, Restart), a file that isn't turned into a service (Fix… or Show), a pulled image waiting for its restart (Restart). A failed network or volume counts as well. Then stacks with updates, the rest, and stopped ones, by name within each (the top-level files last). Filters: All, Attention, Updates, Warnings, Stopped. Under the list, "Outside quadlets" leads to Unmanaged.
  - `#/unmanaged` **Unmanaged**: podman objects no quadlet creates, as one table with the kind as a column; what is selected is what the clean-up review starts with.
  - `#/stack/<stack>`: the networks and volumes the stack creates as a strip, a banner when updates are ready (Update… opens the review for this stack), then the services as a table in start order, each indented under what it needs (the number is its start step), with state, image, memory, CPU, ports and Restart; its files with backups (opened in a dialog, backups as a diff), and its checks with their fixes.
  - **Memory and CPU** (`src/lib/usage.ts`): `systemctl --user show -p MemoryCurrent -p CPUUsageNSec` for the services on the page, every 5 s while it is visible. Memory is the service's cgroup (container, conmon and page cache, so a little above `podman stats`); CPU is the CPU time used between two samples, 100% being one core. A stack is the sum of its services; a template is the sum of its instances.
  - `#/stack/<stack>/<file>`: one unit. Three panels (State, Image, Wiring) and its checks, then tabs for the unit file (source or generated), logs, environment (secrets masked), referenced files and history. A failed service opens on Logs; `?tab=logs` does too.
  - Start, stop and restart (`systemctl --user`); edit a unit file or a drop-in (Files tab); hold/unhold (`Pull=never`); disable/enable (`.disabled` rename), unmask; fixes for checks (unsupported or misplaced keys, plaintext passwords → podman secrets, `:Z`, short image names, private env files); clean up unmanaged objects.
  - The update check runs on load when there's no report or it's a day old, when images changed outside Cockpit since the last one, and on **Check updates** (stack list). Its errors show above the list.
- **Not in this version** (the host refuses them too, whatever the page sends): moving app data out of the quadlet directory (the check stays, as information: move the directory and change the `Volume=` lines by hand) and renaming a stack directory. There is also no way to create a stack from the page: add the directory and its unit files by hand, and the page picks them up. Hold, unhold and pin never write a drop-in.
- **Positioning.** cockpit-podman's own page already lists generated quadlet *containers and pods*, read from the generator output directory. This plugin covers everything around the files instead:
  - networks and volumes;
  - generator errors;
  - stacks;
  - the source vs generated unit;
  - updates, and later editing.
- Known noise: Cockpit 356's own shell throws a minified page error (`ee`) on every page, built-in ones included. It isn't ours.
