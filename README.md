# cockpit-quadlets

A Cockpit plugin for managing rootless Podman quadlets: `.container`, `.pod`, `.network`, `.volume`, `.kube`, `.image`, and `.build` units under `~/.config/containers/systemd/` and the other systemd user quadlet search directories.

`cockpit-podman` manages containers that already exist. `cockpit-quadlets` manages the unit files they come from, the systemd services generated from those files, and image updates.

## What it does

- **Stacks and services.** Each subdirectory under `~/.config/containers/systemd/<stack>/` is a stack. The plugin shows services in dependency start order, their live systemd state, logs, generated units, and cgroup memory and CPU usage.
- **Validation and editing.** Shows quadlet-generator errors inline and checks for common problems: unknown or misplaced keys, plaintext secrets, bind mounts missing `:Z`, short image names, and readable env files. Every edit or fix runs through `podman-user-generator` and `systemd-analyze verify` on a copy before writing to the real files, and leaves a timestamped backup next to each changed file.
- **Image updates.** Checks digests directly against registries using the host's `~/.config/containers/auth.json`, so units do not need `AutoUpdate=`. Handles `:latest`, floating majors like `:16-alpine`, and exact pins like `v1.56.1`. Applies updates by pulling everything first, restarting running services in `Requires=` order, and watching health checks. There is no automatic rollback because it cannot undo a data migration; the result prints the command to point the tag back at the previous image.
- **Holds, disabling, and clean-up.** Units with `Pull=never` are held from updates. Units renamed to `*.disabled` count as disabled. Unmanaged containers, networks, volumes, and images are listed on a separate page for clean-up. While any `.kube` unit is present, volume and image pruning is refused because `.kube` YAML is not parsed.

## Requirements and scope

- `cockpit-bridge` and Podman 4.4 or newer with `podman-user-generator`.
- User scope only. Each logged-in Cockpit user sees their own quadlets, assuming rootless Podman with linger enabled and no passwordless sudo.
- English only.
- Creating a new stack, renaming a stack directory, and moving app data directories out of a stack are done by hand on the host; the page picks up the changes.

## Installing

On EL9 (Rocky, Alma, RHEL 9), build and install the RPM:

```sh
git tag -a 1.3 -m 1.3     # optional: version comes from `git describe`
make rpm-el9              # builds cockpit-quadlets-<version>-1.el9.noarch.rpm in a Rocky 9 container
scp cockpit-quadlets-*.el9.noarch.rpm server:/tmp/
ssh -t server sudo dnf install /tmp/cockpit-quadlets-<version>-1.el9.noarch.rpm
```

Log out of Cockpit and back in so it picks up the new manifest. **Quadlets** appears in the sidebar for every user. Upgrade with the same `dnf install` command, or remove with `sudo dnf remove cockpit-quadlets`.

## Development

Built on Cockpit's [starter-kit](https://github.com/cockpit-project/starter-kit) and styled with Cockpit's `pkg/lib` components. See `docs/conventions.md` for project conventions.

```sh
npm install
make                                  # fetches pinned pkg/lib + test/common from cockpit and builds dist/
npm run typecheck && npm run eslint && npm run stylelint
make unit-check                       # unit tests in test/unit/ (python3 + node --test, no VM needed)
RSYNC_DEVEL=user@test-vm make watch   # rebuild on change and rsync to ~/.local/share/cockpit/quadlets on a VM
make devel-install                    # symlink dist/ into local ~/.local/share/cockpit/quadlets
```

After the first install, log out of Cockpit and back in; later rebuilds only need a page reload. Test on an EL9 or EL10 VM with Podman, `cockpit-ws`, linger enabled for a test user, and SELinux Enforcing so missing `:Z` labels show up.
