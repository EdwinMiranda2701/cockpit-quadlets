/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * Shape of the JSON printed by helper.py.
 */

export const QUADLET_TYPES = ["container", "pod", "kube", "network", "volume", "image", "build", "artifact"] as const;
export type QuadletType = typeof QUADLET_TYPES[number];

export interface SystemdState {
  LoadState: string | null; // loaded | not-found | error | masked
  ActiveState: string | null; // active | inactive | failed | activating | deactivating
  SubState: string | null; // running | exited | dead | auto-restart | start ...
  Result: string | null;
  UnitFileState: string | null; // generated | static | ...
  Description: string | null;
  ActiveEnterTimestamp: string | null; // in the host's time zone: for display only
  ActiveEnterEpoch: number | null; // the same in seconds since the epoch
  StateChangeEpoch: number | null; // when it entered its current state (failed, stopped, ...)
  NRestarts: string | null;
  SourcePath: string | null;
  Requires: string | null;
  After: string | null;
}

export interface ContainerInfo {
  name: string; id: string; state: string; status: string;
  image: string; imageId: string; created: number;
  unit: string | null; // PODMAN_SYSTEMD_UNIT label
  compose: string | null; // compose project label, if any
  pod: string | null;
  networks: string[]; volumes: string[]; // volumes mounted by the container
  anonymousVolumes?: { name: string; destination: string }[]; // anonymous volumes currently mounted
}

// Resolved [Unit] dependencies from the generator's dry-run output (service names, implicit ones removed)
export interface Deps {
  requires: string[]; requisite: string[]; bindsTo: string[]; partOf: string[]; wants: string[]; after: string[];
}

export type LintSeverity = "danger" | "warning" | "info";
export interface Lint {
  id: "unknown-key" | "misplaced-key" | "plaintext-secret" | "env-file-readable" | "selinux-relabel"
    | "notify-without-health" | "no-healthcheck" | "data-in-quadlet-dir" | "short-name";
  severity: LintSeverity;
  title: string;
  detail: string | null;
  key: string | null; // the unit key it is about
  fix: Record<string, unknown> | null; // machine-readable fix, applied once editing exists
}

export interface Backup { path: string; name: string; label: string; timestamp: string | null }

export interface RefFile {
  path: string | null;
  kind: "dropin" | "env" | "mount" | "config";
  key: string | null; // EnvironmentFile, Volume, Mount, Yaml, ...
  exists: boolean; isDir: boolean; size: number | null; mode: number | null;
  target?: string | null; readOnly?: boolean; // mounts: path inside the container
  backups: Backup[];
}

/* A Volume=/Mount= entry as podman resolves it (quadlet.py classify_source) */
export interface Mount {
  key: "Volume" | "Mount";
  raw: string; // the value as written (continuations joined)
  kind: "bind" | "named" | "volume-unit" | "anonymous" | "image" | "invalid" | "other";
  path: string | null; // bind: the host path
  name: string | null; // named / volume-unit / image
  unit?: string; // volume-unit: the .volume file as written
  pattern: string | null; // a regex when a specifier can't be resolved exactly (%H, a glob, ...)
  spelling: "absolute" | "%h" | "relative" | "specifier" | null;
  start: number; end: number; // the source inside raw (-1: can't be rewritten in place)
  target: string | null; options: string[]; readOnly: boolean;
  origin: string; // the file the entry comes from: the unit or a drop-in
  originScope: "unit" | "own" | "shared"; // own: <name>.d/; shared: template, prefix or type drop-in
  line: number; continued: boolean;
}

export interface KeyOrigin { origin: string; scope: "unit" | "own" | "shared"; value: string; continued: boolean; writable: boolean }

export interface Dropin {
  path: string;
  scope: "own" | "template" | "prefix" | "type" | "orphan";
  appliesTo: string[]; // unit paths, disabled and shadowed units included
  masked: boolean;
  parseError: string | null;
  writable: boolean;
}

export interface Unit {
  path: string; rel: string; stack: string; file: string; type: QuadletType; name: string;
  service: string;
  // enabled; error: podman can't load it; dropped: a sibling can't be loaded, so podman skips its directory;
  // shadowed: a file with the same name earlier in podman's search order is used instead
  state: "enabled" | "error" | "dropped" | "shadowed";
  shadowedBy: string | null;
  // does podman's own reading of the merged unit (the generated [X-...] section) match this page's?
  crossCheck: "matched" | "mismatch" | "unverified";
  dropins: string[]; // drop-in files that apply, in merge order
  dropinErrors: { path: string; message: string }[];
  sourceSections: Record<string, Record<string, string[]>>; // the unit file alone
  mounts: Mount[];
  origins: Record<"Pull" | "Image", KeyOrigin[]>; // every assignment in merge order, resets included
  writable: boolean;
  description: string | null;
  image: string | null; pull: string | null; autoUpdate: string | null; containerName: string | null;
  network: string[]; volume: string[]; pod: string | null; publishPort: string[];
  healthCmd: string | null;
  logDriver: string | null;
  resourceName?: string; // .network / .volume: the podman object name it creates
  requires: string[]; wants: string[]; after: string[]; wantedBy: string[];
  hasDropins: boolean;
  sections: Record<string, Record<string, string[]>>; // effective: unit file and drop-ins, resets applied
  deps: Deps | null; // null when the generator produced no service
  backups: Backup[]; // backup copies of the unit file itself
  files: RefFile[];
  lints: Lint[];
  generatorErrors: string[];
  systemd: SystemdState | null;
  container: ContainerInfo | null;
  // a template (web@.service): the instances systemd knows (F9)
  instances?: { service: string; activeState: string; container: string | null }[];
  readError?: string;
}

export interface OtherFile { path: string; name: string; kind: "disabled" | "masked" | "backup" | "env" | "config" }

export interface Unmanaged {
  containers: ContainerInfo[];
  networks: { name: string; driver: string; created: string | null; usedBy: string[] }[];
  volumes: { name: string; anonymous: boolean; created: string | null; mountpoint: string | null; usedBy: string[] }[];
  images: { id: string; names: string[]; dangling: boolean; size: number | null; created: number | null; usedBy: string[] }[];
}

export interface Inventory {
  scope: "user" | "system";
  user: string; home: string; quadletDir: string; exists: boolean;
  selinux: "enforcing" | "permissive" | "disabled";
  units: Unit[];
  otherFiles: OtherFile[];
  dataDirs: string[];
  unreadable: string[];
  generator: { path: string | null; ok: boolean; noise: number; noiseDirs: string[]; failure: string | null };
  provisional: boolean; // the user manager's environment couldn't be read; roots are a guess
  generatorErrorsUnmatched: Record<string, string[]>;
  unmanaged: Unmanaged;
  containerStatus: Record<string, string>; // every container, quadlet or not: id (12 chars) -> "Up 2 hours (healthy)"
  // Image= as written -> the local image (12 chars) podman resolves it to now; null: not present. Absent in
  // an inventory from an older helper
  imageIds?: Record<string, string | null>;
  dropins: Dropin[];
  kubeUnits: string[]; // every .kube source (enabled, disabled, shadowed, masked); their YAML is never read
  stopEdges: Record<string, string[]>; // unit -> units systemd stops when it stops (live)
  externalUnits: Record<string, string>; // units outside the inventory in stopEdges -> ActiveState
  externalDependents: string[]; // active ones
  scanNotes: string[];
  otherRoots: string[]; // other quadlet directories podman reads (runtime, /etc/containers/systemd/users)
  refs: {
    complete: { volumes: boolean; networks: boolean; images: boolean };
    problems: { volumes: string[]; networks: string[]; images: string[] };
    notes: string[]; // directories owned by another UID that podman can't read either
  };
  live: {
    pendingUnloads: { service: string; active: boolean; source: string; cause: string; consequence: string }[];
    pendingSwitches: { service: string; from: string; to: string; consequence: string }[];
    pendingExternal: { service: string; source: string }[];
    error: string | null;
  };
}

export type Health = "running" | "exited" | "starting" | "failed" | "stopped" | "not-generated" | "masked" | "unknown";

/* ---------- Update checker (updates.py) ---------- */

// How a version string was found. "digest-tag" = the image digest matched a versioned tag in the registry.
export type VersionSource = "oci-label" | "env" | "vendor-label" | "digest-tag";

export interface VersionInfo {
  version: string; // normalized display version, e.g. "8.4.11", "v1.21.2"
  source: VersionSource;
  detail: string | null; // e.g. "MYSQL_VERSION", "com.clickhouse.build.version", the matched tag
  rejectedLabel: string | null; // OCI version label that was ignored as implausible, e.g. "24.04"
}

export type TagKind = "latest" | "floating" | "exact" | "digest" | "other";
export type UpdateStatus =
  | "update" // remote digest differs and resolves to a newer version
  | "rebuild" // remote digest differs, same version (base image rebuilt)
  | "changed" // remote digest differs, version unknown on one side
  | "pin-update" // exact pin; a newer tag within the same major exists (needs Image= rewrite)
  | "up-to-date"
  | "skipped" // localhost/, digest-pinned, no tag, not pullable
  | "error";
export type Bump = "major" | "minor" | "patch" | "rebuild" | "unknown";

export interface ImageUpdate {
  ref: string; // exactly as written in Image=
  name: string; // fully qualified, e.g. docker.io/louislam/uptime-kuma:2
  registry: string; // docker.io, ghcr.io, codeberg.org, ...
  repository: string; // library/postgres
  tag: string | null;
  tagKind: TagKind;
  units: string[]; // Unit.rel of every quadlet using this ref
  status: UpdateStatus;
  bump: Bump | null;
  local: {
    imageId: string | null; // 12 chars; compare with Unit.container.imageId to spot "pulled, not restarted"
    digests: string[]; // RepoDigests digests (index + platform)
    created: string | null;
    version: VersionInfo | null;
  } | null; // null: image not present locally
  remote: {
    digest: string; // index (or single-manifest) digest of the tag
    created: string | null;
    version: VersionInfo | null;
  } | null;
  current: string | null; // display version running locally
  available: string | null; // display version an update brings (floating: remote version; exact: newest tag in major)
  availableTag: string | null; // pin-update: the tag to rewrite Image= to
  newerMajors: { major: number; newest: string }[]; // newest tag per newer major, ascending, at most 3
  isDatabase: boolean;
  links: { source: string | null; releases: string | null };
  message: string | null; // skip reason or error text
}

export interface UpdatesReport {
  checkedAt: string; // ISO 8601 UTC
  durationMs: number;
  arch: string; // host GOARCH-style: amd64, arm64
  images: ImageUpdate[];
  errors: string[]; // registry-level problems, e.g. "docker.io: rate limited (429)"
}
