#!/usr/bin/python3
# cockpit-quadlets data helper: read-only.
# Runs on the managed host as the logged-in user (via cockpit.spawn) and prints one JSON document
# describing every quadlet: parsed source, generated service and its resolved dependencies, generator
# errors, lints, referenced files and their backups, systemd state, the podman container behind it, and
# the podman objects no quadlet manages. Python 3.6+ stdlib only (cockpit-bridge itself is Python).
# backend.ts runs it with quadlet.py and refs.py in front (scan, parse_generator, quadlet_references).

import difflib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

BACKUP_RE = re.compile(r"(\.before-|\.bak$|\.orig$|\.old$|~$|\.backup|\.save$|\.dpkg-old$|\.rpmsave$)", re.I)
BACKUP_TS_RE = re.compile(r"(\d{8}T\d{6}Z?|\d{8}-\d{6}|\d{4}-\d{2}-\d{2}T\d{2}[:-]?\d{2}[:-]?\d{2}Z?)")
SHOW_PROPS = ("Id", "LoadState", "ActiveState", "SubState", "Result", "UnitFileState",
              "Description", "ActiveEnterTimestamp", "StateChangeTimestamp", "NRestarts", "SourcePath", "Requires", "After",
              "NeedDaemonReload", "FragmentPath",
              "RequiredBy", "RequisiteOf", "BoundBy", "ConsistsOf", "PropagatesStopTo")
STOP_EDGES = ("RequiredBy", "RequisiteOf", "BoundBy", "ConsistsOf", "PropagatesStopTo")
DEP_KEYS = ("Requires", "Requisite", "BindsTo", "PartOf", "Wants", "After")
# Implicit dependencies every generated unit gets; they add nothing to the graph.
IMPLICIT_DEPS = {"podman-user-wait-network-online.service", "network-online.target",
                 "network.target", "default.target"}
MAX_VIEW_SIZE = 256 * 1024

# Keys per quadlet section, from podman-systemd.unit(5) of podman 5.8.2. Only used to suggest a
# replacement when the generator rejects a key; the generator itself is the authority on validity.
KNOWN_KEYS = {
    "Container": set("""
        AddCapability AddDevice AddHost Annotation AppArmor AutoUpdate CgroupsMode ContainerName
        ContainersConfModule DNS DNSOption DNSSearch DropCapability Entrypoint Environment
        EnvironmentFile EnvironmentHost Exec ExposeHostPort GIDMap GlobalArgs Group GroupAdd
        HealthCmd HealthInterval HealthLogDestination HealthMaxLogCount HealthMaxLogSize
        HealthOnFailure HealthRetries HealthStartPeriod HealthStartupCmd HealthStartupInterval
        HealthStartupRetries HealthStartupSuccess HealthStartupTimeout HealthTimeout HostName
        HttpProxy Image IP IP6 Label LogDriver LogOpt Mask Memory Mount Network NetworkAlias
        NoNewPrivileges Notify PidsLimit Pod PodmanArgs PublishPort Pull ReadOnly ReadOnlyTmpfs
        ReloadCmd ReloadSignal Retry RetryDelay Rootfs RunInit SeccompProfile Secret
        SecurityLabelDisable SecurityLabelFileType SecurityLabelLevel SecurityLabelNested
        SecurityLabelType ShmSize StartWithPod StopSignal StopTimeout SubGIDMap SubUIDMap Sysctl
        Timezone Tmpfs UIDMap Ulimit Unmask User UserNS Volume WorkingDir
    """.split()),
    "Pod": set("""
        AddHost ContainersConfModule DNS DNSOption DNSSearch ExitPolicy GIDMap GlobalArgs HostName
        IP IP6 Label Network NetworkAlias PodmanArgs PodName PublishPort ServiceName ShmSize
        StopTimeout SubGIDMap SubUIDMap UIDMap UserNS Volume
    """.split()),
    "Kube": set("""
        AutoUpdate ConfigMap ContainersConfModule ExitCodePropagation GlobalArgs KubeDownForce
        LogDriver Network PodmanArgs PublishPort SetWorkingDirectory UserNS Yaml
    """.split()),
    "Network": set("""
        ContainersConfModule DisableDNS DNS Driver Gateway GlobalArgs InterfaceName Internal
        IPAMDriver IPRange IPv6 Label NetworkDeleteOnStop NetworkName Options PodmanArgs Subnet
    """.split()),
    "Volume": set("""
        ContainersConfModule Copy Device Driver GlobalArgs Group Image Label Options PodmanArgs Type
        User VolumeName
    """.split()),
    "Build": set("""
        Annotation Arch AuthFile BuildArg ContainersConfModule DNS DNSOption DNSSearch Environment
        File ForceRM GlobalArgs GroupAdd IgnoreFile ImageTag Label Network PodmanArgs Pull Retry
        RetryDelay Secret SetWorkingDirectory Target TLSVerify Variant Volume
    """.split()),
    "Image": set("""
        AllTags Arch AuthFile CertDir ContainersConfModule Creds DecryptionKey GlobalArgs Image
        ImageTag OS PodmanArgs Policy Retry RetryDelay TLSVerify Variant
    """.split()),
    "Artifact": set("""
        Artifact AuthFile CertDir ContainersConfModule Creds DecryptionKey GlobalArgs PodmanArgs
        Quiet Retry RetryDelay ServiceName TLSVerify
    """.split()),
}
# docker-compose / docker run spellings people carry over; difflib wouldn't find most of these.
KEY_ALIASES = {"Ports": "PublishPort", "Port": "PublishPort", "Publish": "PublishPort",
               "Volumes": "Volume", "Mounts": "Mount", "Networks": "Network", "Env": "Environment",
               "EnvFile": "EnvironmentFile", "Name": "ContainerName", "Hostname": "HostName",
               "Command": "Exec", "Cmd": "Exec", "Labels": "Label", "Secrets": "Secret",
               "CapAdd": "AddCapability", "CapDrop": "DropCapability", "Devices": "AddDevice",
               "Healthcheck": "HealthCmd", "WorkDir": "WorkingDir", "Workdir": "WorkingDir"}
# Keys that belong to systemd's own sections, often misplaced into [Container].
SYSTEMD_KEYS = {"Restart": "Service", "RestartSec": "Service", "TimeoutStartSec": "Service",
                "TimeoutStopSec": "Service", "ExecStartPre": "Service", "ExecStartPost": "Service",
                "Description": "Unit", "Requires": "Unit", "After": "Unit", "Wants": "Unit",
                "WantedBy": "Install"}
SECRET_KEY_RE = re.compile(
    r"(^|_)(PASS|PASSWD|PASSWORD|PASSPHRASE|SECRET|SECRET_KEY|TOKEN|API_?KEY|ACCESS_KEY|PRIVATE_KEY|"
    r"CREDENTIALS?|DSN|DATABASE_URL|AUTH_KEY|SALT)(_|$)", re.I)
SECRET_KEY_EXEMPT_RE = re.compile(r"_(FILE|PATH|DIR|LENGTH|MIN_LENGTH|POLICY|METHOD|HASH_ALGO)$", re.I)
# Bind-mount sources that must never be relabeled with :Z/:z (system locations, sockets, devices)
NO_RELABEL_PREFIXES = ("/etc", "/usr", "/run", "/var/run", "/dev", "/sys", "/proc", "/boot", "/lib", "/root",
                       "/var/lib/containers", "/tmp/.X11-unix")
# Keys whose value is a host file the unit reads (cf. extension-podman-quadlet's QUADLET_FILES_PATHS)
FILE_KEYS = {"container": ("EnvironmentFile", "SeccompProfile", "ContainersConfModule"),
             "pod": ("ContainersConfModule",), "network": ("ContainersConfModule",),
             "volume": ("ContainersConfModule",),
             "kube": ("Yaml", "ConfigMap", "ContainersConfModule"),
             "build": ("File", "AuthFile", "IgnoreFile", "ContainersConfModule"),
             "image": ("AuthFile", "ContainersConfModule"), "artifact": ("AuthFile", "ContainersConfModule")}


def run(argv, timeout=60):
    try:
        p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, "", str(e)


def run_json(argv, default):
    rc, out, _ = run(argv)
    if rc != 0:
        return default
    try:
        return json.loads(out or "null") or default
    except ValueError:
        return default


def parse_unit(text):
    """systemd unit syntax: [Section], Key=Value (repeatable), #/; comments, trailing-backslash continuation.
    Returns {section: {key: [values]}} and the keys in file order."""
    sections, order, cur, buf = {}, [], None, ""
    for raw in text.splitlines():
        line = buf + raw.strip() if buf else raw.strip()
        buf = ""
        if line.endswith("\\"):
            buf = line[:-1] + " "
            continue
        if not line or line[0] in "#;":
            continue
        if line.startswith("[") and line.endswith("]"):
            cur = line[1:-1]
            sections.setdefault(cur, {})
            continue
        if cur is None or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        sections[cur].setdefault(k, []).append(v)
        order.append([cur, k])
    return sections, order


def first(sections, sec, key):
    v = sections.get(sec, {}).get(key)
    return v[-1] if v else None


def words(sections, sec, key):
    out = []
    for v in sections.get(sec, {}).get(key, []):
        out.extend(v.split())
    return out


def is_masked(path):
    return os.path.islink(path) and os.path.realpath(path) == "/dev/null"


def classify_other(path, name):
    if is_masked(path):
        return "masked"
    if name.endswith(".disabled"):
        stem = name[: -len(".disabled")]
        if stem.rsplit(".", 1)[-1] in QUADLET_EXTS:
            return "disabled"
    if BACKUP_RE.search(name):
        return "backup"
    if name == ".env" or name.endswith(".env"):
        return "env"
    return "config"


def walk(qdir):
    """Find quadlet files like the generator does (recursively), without failing on unreadable data dirs."""
    units, others, datadirs, unreadable = [], [], [], []

    def onerror(e):
        unreadable.append(getattr(e, "filename", str(e)))

    for root, dirs, files in os.walk(qdir, onerror=onerror):
        dirs.sort()
        rel_root = os.path.relpath(root, qdir)
        depth = 0 if rel_root == "." else rel_root.count(os.sep) + 1
        for f in sorted(files):
            ext = f.rsplit(".", 1)[-1] if "." in f else ""
            path = os.path.join(root, f)
            if ext in QUADLET_EXTS and not f.startswith(".") and not is_masked(path):
                units.append(path)
            elif depth <= 1:  # only report loose files at the quadlet root or directly in a stack dir
                others.append({"path": path, "name": f, "kind": classify_other(path, f)})
        # Subdirs of a stack dir that hold no units are app data living inside the quadlet tree
        if depth == 1:
            for d in dirs:
                if not d.endswith(".d"):
                    datadirs.append(os.path.join(root, d))
    # drop "data dirs" that turned out to contain units
    datadirs = [d for d in datadirs if not any(u.startswith(d + os.sep) for u in units)]
    return units, others, datadirs, unreadable


def generator_dryrun(menv):
    """The real tree's generation, as the manager would produce it on the next reload."""
    empty = {"path": None, "errors": {}, "noise": 0, "noiseDirs": [], "ok": False, "services": {},
             "failure": None, "skipped": {}}
    try:
        gen = find_generator()
    except Failure as e:
        return dict(empty, failure=str(e))
    args = [gen, "--dryrun"] if gen.endswith("podman-user-generator") else [gen, "--user", "--dryrun"]
    rc, out, err = _qrun(args, timeout=60, env=generator_env(menv))
    try:
        parsed = parse_generator(rc, err)
    except Failure as e:
        return dict(empty, path=gen, failure="%s%s" % (e, ": " + e.detail if e.detail else ""))
    # Conversion errors name the unit (only the one that claims a name is converted); load errors are kept
    # by path (L2): a healthy x.container elsewhere must not show another directory's broken x.container
    errors = {}
    for name, msg in parsed["convertErrors"]:
        errors.setdefault(name, []).append(msg)
    noise_dirs = sorted(set(d for d, _ in parsed["unreadable"]))
    return {"path": gen, "rc": rc, "errors": errors, "noise": len(parsed["unreadable"]) + len(parsed["dropinDirErrors"]),
            "noiseDirs": noise_dirs, "ok": rc == 0, "services": parse_dryrun(out), "failure": None,
            "loadErrors": parsed["loadErrors"], "blocks": parse_dryrun_blocks(out)}


def parse_dryrun(out):
    """stdout is a series of `---name.service---` headers, each followed by the generated unit.
    Returns {SourcePath: {service, deps}} with the dependencies quadlet resolved
    (Network=x.network becomes Requires=x-network.service, Requires=a.container becomes a.service, ...)."""
    services = {}
    for m in re.finditer(r"^---(.+?)---\n(.*?)(?=^---.+?---$|\Z)", out, re.M | re.S):
        name, body = m.group(1), m.group(2)
        sections, _ = parse_unit(body)
        src = first(sections, "Unit", "SourcePath")
        if not src:
            continue
        deps = {}
        for key in DEP_KEYS:
            vals = [w for w in words(sections, "Unit", key) if w not in IMPLICIT_DEPS and w != name]
            deps[key[0].lower() + key[1:]] = sorted(set(vals))
        services[src] = {"service": name, "deps": deps}
    return services


def systemd_show(names):
    if not names:
        return {}
    rc, out, _ = run(["systemctl", "--user", "show", "--property=" + ",".join(SHOW_PROPS)] + names)
    result, cur = {}, {}
    for line in out.splitlines() + [""]:
        if not line:
            if cur.get("Id"):
                result[cur["Id"]] = cur
            cur = {}
            continue
        k, _, v = line.partition("=")
        cur[k] = v
    return result


def timestamp_epoch(ts):
    """systemctl prints timestamps in this host's time zone ("Wed 2026-11-04 11:47:11 CST"); the browser may
    be in another one. Seconds since the epoch, or None (never active: "n/a" or empty)."""
    m = re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", ts or "")
    if not m:
        return None
    try:
        return int(time.mktime(time.strptime(m.group(0), "%Y-%m-%d %H:%M:%S")))
    except (ValueError, OverflowError):
        return None


def podman_state():
    """Containers (ps for status text, inspect for volume mounts), images, networks, volumes."""
    ps = run_json(["podman", "ps", "-a", "--format", "json"], [])
    vols_by_ctr = {}
    vol_mounts_by_ctr = {}
    if ps:
        _, out, _ = run(["podman", "container", "inspect", "--format",
                         '{{.Id}}\t{{json .Mounts}}']
                        + [c.get("Id", "") for c in ps])
        for line in out.splitlines():
            cid, sep, raw = line.partition("\t")
            if not sep or not raw:
                continue
            try:
                mounts = json.loads(raw) or []
            except ValueError:
                continue
            vols, vmounts = [], []
            for m in mounts:
                if isinstance(m, dict) and m.get("Type") == "volume" and m.get("Name"):
                    vols.append(m["Name"])
                    vmounts.append({"name": m["Name"], "destination": m.get("Destination") or ""})
            vols_by_ctr[cid] = vols
            vol_mounts_by_ctr[cid] = vmounts
    images = run_json(["podman", "images", "-a", "--format", "json"], [])
    networks = run_json(["podman", "network", "ls", "--format", "json"], [])
    volumes = run_json(["podman", "volume", "ls", "--format", "json"], [])
    anon_volumes = {v.get("Name") for v in volumes if v.get("Anonymous") and v.get("Name")}
    containers = []
    for c in ps:
        labels = c.get("Labels") or {}
        cid = c.get("Id", "")
        containers.append({
            "name": (c.get("Names") or [""])[0], "id": cid[:12],
            "state": c.get("State"), "status": c.get("Status"), "image": c.get("Image"),
            "imageId": (c.get("ImageID") or "")[:12], "created": c.get("Created"),
            "unit": labels.get("PODMAN_SYSTEMD_UNIT"),
            "compose": labels.get("com.docker.compose.project") or labels.get("io.podman.compose.project"),
            "pod": c.get("PodName") or None,
            "networks": c.get("Networks") or [],
            "volumes": vols_by_ctr.get(cid, []),
            "anonymousVolumes": [m for m in vol_mounts_by_ctr.get(cid, []) if m["name"] in anon_volumes],
        })
    return containers, images, networks, volumes


def local_image_ids(refs, images):
    """Image= as written -> the 12-char ID of the local image podman resolves it to now, or None when there is
    none. The same lookup as updates.py (podman image inspect: short names resolve as podman runs them,
    localhost/ first), so the page can tell when the update report's view of local images is out of date.
    One missing name fails a batched inspect, so `podman images` first drops refs that can't be present."""
    names = set(n for img in images for n in img.get("Names") or ())

    def maybe_present(ref):
        if "@" in ref:
            return True
        short = ref if ":" in ref.rsplit("/", 1)[-1] else ref + ":latest"
        return normalize_image(ref) in names or any(n == short or n.endswith("/" + short) for n in names)
    out = dict((r, None) for r in refs)
    present = [r for r in refs if maybe_present(r)]
    if not present:
        return out
    rc, raw, _ = run(["podman", "image", "inspect", "--format", "{{.Id}}", "--"] + present)
    ids = raw.split() if rc == 0 else []
    if len(ids) == len(present):
        out.update(zip(present, (i[:12] for i in ids)))
        return out
    for r in present:  # a name the listing promised that podman doesn't resolve: one at a time
        rc, raw, _ = run(["podman", "image", "inspect", "--format", "{{.Id}}", "--", r])
        out[r] = raw.split()[0][:12] if rc == 0 and raw.split() else None
    return out


def dedupe_images(entries):
    """podman can list one image more than once (several storage roots, or one entry per tag): one entry per
    non-empty ID, with the names and users of all of them. Entries without an ID are kept as they are."""
    out, by_id = [], {}
    for e in entries:
        m = by_id.get(e["id"]) if e["id"] else None
        if m is None:
            e = dict(e, names=list(e["names"]), usedBy=list(e["usedBy"]))
            out.append(e)
            if e["id"]:
                by_id[e["id"]] = e
            continue
        m["names"] += [n for n in e["names"] if n not in m["names"]]
        m["usedBy"] += [u for u in e["usedBy"] if u not in m["usedBy"]]
        m["dangling"] = not m["names"] or (m["dangling"] and e["dangling"])
        m["intermediate"] = not m["names"] and m["intermediate"] and e["intermediate"]
        for k in ("size", "created"):
            if m.get(k) is None:
                m[k] = e.get(k)
    return out


def selinux_mode():
    try:
        with open("/sys/fs/selinux/enforce") as f:
            return "enforcing" if f.read().strip() == "1" else "permissive"
    except OSError:
        return "disabled"


def selinux_label(path):
    try:
        return os.getxattr(path, "security.selinux").decode("utf-8", "replace").rstrip("\0")
    except (OSError, AttributeError):
        return None


def expand(value, unit_dir, ctx):
    """A file path from a unit (EnvironmentFile=, Yaml=, ...): specifiers expanded, relative to the unit's
    directory. None when it can't be known exactly (a host specifier)."""
    v, exact = expand_specifiers(value, ctx)
    if not exact or v.startswith("~"):
        return None
    if not v.startswith("/"):
        v = os.path.join(unit_dir, v)
    return os.path.normpath(v)


def lint_mounts(u):
    """Bind mounts in the shape the lints and referenced files use."""
    out = []
    for m in u["mounts"]:
        if m["kind"] == "bind" and m["path"] and not m["pattern"]:
            out.append({"raw": m["raw"], "source": m["path"], "target": m["target"], "options": m["options"],
                        "key": m["key"], "origin": m["origin"]})
    return out


def file_entry(path, kind, key):
    entry = {"path": path, "kind": kind, "key": key, "exists": False, "isDir": False,
             "size": None, "mode": None, "backups": []}
    if path is None:
        return entry
    try:
        st = os.stat(path)
        entry.update(exists=True, isDir=os.path.isdir(path), size=st.st_size, mode=st.st_mode & 0o777)
    except PermissionError:
        entry.update(exists=True)
    except OSError:
        pass
    return entry


def backups_of(path, siblings):
    """Backup copies of `path` in its directory: same name plus a backup-looking suffix."""
    base = os.path.basename(path)
    found = []
    for name in siblings:
        if name == base or not name.startswith(base) or not BACKUP_RE.search(name[len(base):]):
            continue
        full = os.path.join(os.path.dirname(path), name)
        suffix = name[len(base):]
        label = re.sub(r"^[.~-]+", "", BACKUP_TS_RE.sub("", suffix)).strip(".-_") or "backup"
        label = label.replace("before-", "before ").replace("-", " ")
        m = BACKUP_TS_RE.search(suffix)
        ts = None
        if m:
            digits = re.sub(r"\D", "", m.group(1))
            try:
                ts = datetime.strptime(digits[:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).isoformat()
            except ValueError:
                ts = None
        if ts is None:
            try:
                ts = datetime.fromtimestamp(os.lstat(full).st_mtime, timezone.utc).isoformat()
            except OSError:
                pass
        found.append({"path": full, "name": name, "label": label, "timestamp": ts})
    found.sort(key=lambda b: b["timestamp"] or "", reverse=True)
    return found


def env_file_keys(path):
    keys = []
    try:
        if os.path.getsize(path) > MAX_VIEW_SIZE:
            return keys
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    keys.append((line.split("=", 1)[0].replace("export ", "").strip(), line.split("=", 1)[1]))
    except OSError:
        pass
    return keys


def is_secret_key(key, value):
    return bool(SECRET_KEY_RE.search(key)) and not SECRET_KEY_EXEMPT_RE.search(key) \
        and value.strip() not in ("", '""', "''") and not value.strip().startswith("${")


def lints_for(u, sections, sec, mounts, files, ctx):
    """Problems worth pointing out. Each: {id, severity: danger|warning|info, title, detail, key, fix}."""
    out = []

    def add(id_, severity, title, detail=None, key=None, fix=None):
        out.append({"id": id_, "severity": severity, "title": title, "detail": detail, "key": key, "fix": fix})

    # Unsupported keys the generator rejected: suggest what was meant
    for err in u["generatorErrors"]:
        m = re.search(r"unsupported key '([^']+)' in group '([^']+)'", err)
        if not m:
            continue
        key, group = m.group(1), m.group(2)
        known = KNOWN_KEYS.get(group, set())
        suggestion = KEY_ALIASES.get(key) if KEY_ALIASES.get(key) in known else None
        if not suggestion:
            close = difflib.get_close_matches(key, sorted(known), n=1, cutoff=0.75)
            suggestion = close[0] if close else None
        if suggestion:
            add("unknown-key", "danger", "%s= is not a [%s] key; did you mean %s=?" % (key, group, suggestion),
                "Quadlet refuses the whole file because of this key, so no service is generated.",
                key, {"replaceKey": key, "with": suggestion, "section": group})
        elif key in SYSTEMD_KEYS:
            add("misplaced-key", "danger", "%s= belongs in [%s], not [%s]" % (key, SYSTEMD_KEYS[key], group),
                "Quadlet refuses the whole file because of this key, so no service is generated.",
                key, {"moveKey": key, "from": group, "to": SYSTEMD_KEYS[key]})

    if u["type"] != "container":
        return out

    # Plaintext secrets
    secret_keys = []
    for v in sections.get(sec, {}).get("Environment", []):
        for item in re.findall(r'"[^"]*"|\S+', v):
            item = item.strip('"')
            if "=" in item:
                k, val = item.split("=", 1)
                if is_secret_key(k, val):
                    secret_keys.append(k)
    if secret_keys:
        add("plaintext-secret", "warning",
            "Secrets in plain Environment= lines: " + ", ".join(sorted(set(secret_keys))),
            "Anyone who can read the unit file, `systemctl --user cat` or `podman inspect` sees them. "
            "Store them with `podman secret create` and reference them with Secret=NAME,type=env,target=VAR.",
            "Environment", {"toSecret": sorted(set(secret_keys))})
    for f in files:
        if f["kind"] != "env" or not f["exists"] or f["isDir"]:
            continue
        keys = [k for k, val in env_file_keys(f["path"]) if is_secret_key(k, val)]
        if keys and f["mode"] is not None and f["mode"] & 0o044:
            add("env-file-readable", "warning",
                "%s holds secrets (%s) and is readable by others" % (os.path.basename(f["path"]), ", ".join(keys[:4])),
                "File mode is %o. chmod 600 keeps it private to you." % f["mode"], "EnvironmentFile",
                {"chmod": f["path"], "mode": "600"})

    # SELinux relabeling of bind mounts
    if ctx["selinux"] != "disabled" and first(sections, sec, "SecurityLabelDisable") != "true":
        for mnt in mounts:
            src = mnt["source"]
            if not src or "z" in mnt["options"] or "Z" in mnt["options"]:
                continue
            if src == ctx["home"] or src.startswith(NO_RELABEL_PREFIXES):
                continue
            label = selinux_label(src)
            labelled = bool(label and ":container_file_t:" in label)
            if ctx["selinux"] == "enforcing" and labelled:
                sev, why = "info", "It works only because the directory was relabeled by hand (container_file_t). " \
                                   "A restore from backup or a fresh copy loses that label."
            elif ctx["selinux"] == "enforcing":
                sev, why = "warning", "SELinux is enforcing, so the container is probably denied access."
            else:
                sev, why = "warning", "This works only because SELinux is permissive on this host; " \
                                      "it breaks on an enforcing host."
            add("selinux-relabel", sev, "Bind mount without :Z — " + os.path.relpath(src, ctx["home"]) if
                src.startswith(ctx["home"] + "/") else "Bind mount without :Z — " + src,
                why + " Add :Z (private to this container) or :z (shared).", mnt["key"],
                {"addOption": mnt["raw"], "option": "Z"})

    # Health checks
    notify = first(sections, sec, "Notify")
    if not first(sections, sec, "HealthCmd"):
        if notify == "healthy":
            add("notify-without-health", "warning", "Notify=healthy without HealthCmd=",
                "The service waits for a health status that never comes, unless the image defines a HEALTHCHECK.",
                "Notify")
        else:
            add("no-healthcheck", "info", "No HealthCmd=",
                "Only a crash can be detected. Updates can't confirm the new version works before moving on.",
                "HealthCmd")

    # App data inside the quadlet directory
    qdir = ctx["quadletDir"]
    # Read-only mounts are config, and a directory holding units is a stack dir, not data
    inside = sorted({m["source"] for m in mounts if m["source"] and m["source"].startswith(qdir + "/")
                     and "ro" not in m["options"] and os.path.isdir(m["source"])
                     and not any(p.startswith(m["source"] + "/") for p in ctx["unitPaths"])})
    if inside:
        noisy = [d for d in inside if any(n == d or n.startswith(d + "/") for n in ctx["noiseDirs"])]
        # A layout some keep on purpose: it costs log noise and reload time, nothing breaks
        add("data-in-quadlet-dir", "info",
            "App data inside the quadlet directory: " + ", ".join(os.path.relpath(d, qdir) for d in inside),
            "The quadlet generator scans every directory under %s on each daemon-reload%s. Config backups and "
            "copies of the stack also pick up the data. Consider ~/.local/share/%s/ instead; this page doesn't "
            "move data for now: stop the services, move the directory and change the Volume= lines by hand."
            % (qdir.replace(ctx["home"], "~"),
               " and logs \"permission denied\" for files owned by container sub-UIDs" if noisy else "",
               u["stack"] or u["name"]),
            "Volume")

    # Short image names depend on registries.conf
    image = first(sections, sec, "Image")
    if image and not image.endswith((".image", ".build")):
        head = image.split("/", 1)[0]
        if "/" not in image or not ("." in head or ":" in head or head == "localhost"):
            add("short-name", "info", "Short image name " + image,
                "It is resolved through registries.conf (short-name aliases or a prompt). "
                "Write it fully qualified, e.g. " + normalize_image(image).rsplit(":latest", 1)[0] + ".",
                "Image", {"replaceValue": image, "with": normalize_image(image) if ":" in image.rsplit("/", 1)[-1]
                          else normalize_image(image).rsplit(":latest", 1)[0]})
    return out


def referenced_files(u, sections, sec, mounts, unit_dir, home, listing):
    """Files the unit reads from the host: drop-ins, EnvironmentFile=, bind mounts, Kube Yaml=, ..."""
    files = []
    for p in u["dropinPaths"]:
        files.append(file_entry(p, "dropin", None))
    for key in FILE_KEYS.get(u["type"], ()):
        for v in sections.get(sec, {}).get(key, []):
            if u["type"] == "build" and key == "File" and "://" in v:
                continue  # Containerfile from a URL
            # A leading "-" (EnvironmentFile=-/path) means "ignore if missing"
            files.append(file_entry(expand(v[1:] if v.startswith("-") else v, unit_dir, home),
                                    "env" if key == "EnvironmentFile" else "config", key))
    for mnt in mounts:
        if mnt["source"] and mnt["source"] not in [f["path"] for f in files]:
            entry = file_entry(mnt["source"], "mount", mnt["key"])
            entry["target"] = mnt["target"]
            entry["readOnly"] = "ro" in mnt["options"]
            files.append(entry)
    for f in files:
        if f["path"] and not f["isDir"]:
            f["backups"] = backups_of(f["path"], listing(os.path.dirname(f["path"])))
    return files


def effective_sections(entries):
    """{section: {key: [values]}} after resets, in the shape the page uses."""
    out = {}
    for e in entries:
        sec = out.setdefault(e["section"], {})
        if e["value"] == "":
            sec[e["key"]] = []
        else:
            sec.setdefault(e["key"], []).append(e["value"])
    return {k: {kk: vv for kk, vv in v.items() if vv} for k, v in out.items()}


def scalar(entries, sec, key):
    v = effective(entries, sec, key, scalar=True)
    return v if v else None


def eff_words(entries, sec, key):
    out = []
    for v in effective(entries, sec, key):
        out.extend(v.split())
    return out


def dropin_scope(info, units_by_path):
    d = os.path.basename(info["dir"])
    if not info["appliesTo"]:
        return "orphan"
    if d[:-2] in (os.path.basename(p) for p in info["appliesTo"]) and len(info["appliesTo"]) == 1:
        return "own"
    if "@." in d:
        return "template"
    if d.split(".")[0].endswith("-"):
        return "prefix"
    return "type"


def writable(path, qdir):
    if not (path == qdir or path.startswith(qdir + "/")):
        return False
    rel = os.path.relpath(os.path.dirname(path), qdir)
    cur = qdir
    for part in ([] if rel == "." else rel.split(os.sep)):
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            return False
    return not os.path.islink(path) and os.access(os.path.dirname(path), os.W_OK)


def stop_graph(services, show):
    """Who stops with whom, from systemd: {unit: [units that stop when it stops]}, and the state of every
    unit outside our own services that appears in it."""
    edges, external = {}, {}
    queue = sorted(services)
    seen = set(queue)
    while queue:
        props = show_units(queue, ("Id", "ActiveState") + STOP_EDGES) if queue != sorted(services) else \
            {n: show.get(n, {}) for n in queue}
        queue = []
        for unit, st in (props or {}).items():
            deps = []
            for k in STOP_EDGES:
                deps += (st.get(k) or "").split()
            edges[unit] = sorted(set(deps))
            if unit not in services:
                external[unit] = st.get("ActiveState")
            for d in deps:
                if d not in seen:
                    seen.add(d)
                    queue.append(d)
    return edges, external


def main():
    home = os.path.expanduser("~")
    qdir = os.environ.get("QUADLET_DIR") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"), "containers", "systemd")
    _, others, datadirs, unreadable = walk(qdir) if os.path.isdir(qdir) else ([], [], [], [])

    dir_cache = {}

    def listing(d):
        if d not in dir_cache:
            try:
                dir_cache[d] = os.listdir(d)
            except OSError:
                dir_cache[d] = []
        return dir_cache[d]

    try:
        menv, provisional = manager_env(), False
    except Failure:
        menv, provisional = dict(os.environ), True  # read-only: shown, marked provisional
    sc = full_scan(menv)
    roots = sc["roots"]
    gen = generator_dryrun(menv)
    blocks = gen.get("blocks", {})
    by_source = {}
    for svc, text in blocks.items():
        sp = source_path(text)
        if sp:
            by_source[sp] = (svc, text)
    load_errors = {p: m for p, m in gen.get("loadErrors", [])}

    shown = [u for u in sc["units"] if u["state"] != "disabled" and not u["masked"] and
             (u["logical"] == qdir or u["logical"].startswith(qdir + "/"))]
    ctx = {"selinux": selinux_mode(), "home": home, "quadletDir": qdir, "noiseDirs": gen["noiseDirs"],
           "unitPaths": [u["logical"] for u in shown]}
    path_of = {u["path"]: u["logical"] for u in sc["units"]}

    units = []
    for su in shown:
        path = su["logical"]
        rel = os.path.relpath(path, qdir)
        parts = rel.split(os.sep)
        stack = parts[0] if len(parts) > 1 else ""
        fname, ext, stem = su["name"], su["ext"], su["stem"]
        sec = SECTION_FOR[ext]
        entries = su["entries"] if not su["loadError"] else su.get("tolerant", [])
        sections = effective_sections(entries)
        generated = by_source.get(su["path"])
        gen_errors = []
        if su["loadError"]:
            gen_errors.append(load_errors.get(su["path"], su["loadError"]))
        if su["state"] == "dropped":
            gen_errors.append("skipped: %s in the same directory fails to load, so podman skips every unit "
                              "there" % ", ".join(os.path.relpath(p, qdir) if p.startswith(qdir + "/") else p
                                                  for p in su["skippedBecause"]))
        if su["state"] in ("enabled", "dropped"):
            gen_errors += gen["errors"].get(fname, []) if not su["loadError"] else []
        if su["state"] == "shadowed":
            gen_errors.append("not used: %s has the same name and comes first" % path_of.get(su["shadowedBy"], su["shadowedBy"]))
        service = generated[0] if generated else su["service"]
        unit_ctx = dict(su["ctx"])
        u = {
            "path": path, "rel": rel, "stack": stack, "file": fname, "type": ext, "name": stem,
            "service": service,
            "state": su["state"],
            "description": scalar(entries, "Unit", "Description"),
            "image": scalar(entries, sec, "Image") or scalar(entries, sec, "ImageTag"),
            "pull": scalar(entries, sec, "Pull"),
            "autoUpdate": scalar(entries, sec, "AutoUpdate"),
            "containerName": scalar(entries, sec, "ContainerName"),
            "network": effective(entries, sec, "Network"),
            "volume": effective(entries, sec, "Volume"),
            "pod": scalar(entries, sec, "Pod"),
            "publishPort": effective(entries, sec, "PublishPort"),
            "healthCmd": scalar(entries, sec, "HealthCmd"),
            "logDriver": scalar(entries, sec, "LogDriver"),
            "requires": eff_words(entries, "Unit", "Requires"),
            "wants": eff_words(entries, "Unit", "Wants"),
            "after": eff_words(entries, "Unit", "After"),
            "wantedBy": eff_words(entries, "Install", "WantedBy") + eff_words(entries, "Install", "RequiredBy"),
            "hasDropins": bool(su["dropins"]),
            "dropins": [path_of_dropin(p, sc) for p in su["dropins"]],
            "dropinErrors": [{"path": e["path"], "message": e["message"]} for e in su["dropinErrors"]] +
                            [{"path": e["dir"], "message": e["message"]} for e in su["dropinDirErrors"]],
            "sections": sections,
            "sourceSections": effective_sections(su["own"]),
            "deps": parse_dryrun_deps(generated[1], generated[0]) if generated else None,
            "backups": backups_of(path, listing(os.path.dirname(path))),
            "generatorErrors": gen_errors,
            "shadowedBy": path_of.get(su["shadowedBy"], su["shadowedBy"]) if su["shadowedBy"] else None,
            "crossCheck": cross_check(su, generated[1]) if generated else "unverified",
            "mounts": unit_mounts_out(su, sc),
            "origins": key_origins(su, sc, qdir),
            "writable": writable(path, qdir),
        }
        if ext == "network":
            u["resourceName"] = sc["networkNames"].get(fname) or "systemd-" + stem
        elif ext == "volume":
            u["resourceName"] = sc["volumeNames"].get(fname) or "systemd-" + stem
        su_mounts = lint_mounts(su)
        su["dropinPaths"] = u["dropins"]
        u["dropinPaths"] = u["dropins"]
        u["files"] = referenced_files(u, sections, sec, su_mounts, su["dir"], unit_ctx, listing)
        del u["dropinPaths"]
        u["lints"] = lints_for(u, sections, sec, su_mounts, u["files"], ctx)
        units.append(u)

    services = sorted({u["service"] for u in units if u.get("service")})
    show = systemd_show(services)
    edges, external = stop_graph(set(services), show)
    containers, images, networks, volumes = podman_state()
    by_unit = {c["unit"]: c for c in containers if c["unit"]}
    for u in units:
        st = show.get(u.get("service"), {})
        u["systemd"] = {k: st.get(k) for k in SHOW_PROPS if k != "Id" and k not in STOP_EDGES} if st else None
        if st:
            u["systemd"]["ActiveEnterEpoch"] = timestamp_epoch(st.get("ActiveEnterTimestamp"))
            u["systemd"]["StateChangeEpoch"] = timestamp_epoch(st.get("StateChangeTimestamp"))
        u["container"] = by_unit.get(u.get("service"))
    # Templates (web@.service): the generator writes only the template; systemd runs its instances (F9)
    templates = [u for u in units if (u.get("service") or "").endswith("@.service")]
    if templates:
        rc, out, _ = run(["systemctl", "--user", "list-units", "--all", "--type=service", "--plain", "--no-legend",
                          "--no-pager"])
        listed = [l.split()[0] for l in out.splitlines() if l.strip()] if rc == 0 else []
        insts = {u["service"]: sorted(n for n in listed if n.startswith(u["service"][:-len(".service")]) and
                                      n != u["service"] and n.endswith(".service")) for u in templates}
        ishow = systemd_show(sorted(set(n for v in insts.values() for n in v)))
        for u in templates:
            u["instances"] = [{"service": n, "activeState": ishow.get(n, {}).get("ActiveState") or "unknown",
                               "container": (by_unit.get(n) or {}).get("name")} for n in insts[u["service"]]]

    # Drop-ins, every level: what they apply to, and whether this page may write them
    units_by_path = {u["path"]: u for u in sc["units"]}
    dropins = []
    for p, info in sorted(sc["dropinFiles"].items()):
        logical = path_of_dropin(p, sc)
        dropins.append({"path": logical, "scope": dropin_scope(info, units_by_path),
                        "appliesTo": [path_of.get(x, x) for x in info["appliesTo"]], "masked": info["masked"],
                        "parseError": info["parseError"], "writable": writable(logical, qdir)})

    # The live manager against the current tree: changes made outside Cockpit that the next reload loads
    pending, live_error = {"pendingUnloads": [], "pendingSwitches": [], "pendingExternal": []}, None
    scan_notes = [n["message"] for n in sc["notes"]]
    try:
        cur_gen = real_generation(menv, sc)
    except Failure:
        cur_gen = None
    try:
        live = live_norm(live_generation(menv, sc), sc)
        if cur_gen is None:
            raise Failure("the quadlet generator could not be run")
        cur = cur_gen
        disp = lambda k: (os.path.relpath(key_display(k, roots), qdir)
                          if key_display(k, roots).startswith(qdir + "/") else key_display(k, roots)) if k else "?"
        pending = live_pending(cur["services"], cur["services"], live, disp=disp)
    except Failure as e:
        live, live_error = None, str(e)
    # Services that run although a reload dropped their configuration (their quadlet broke or went away)
    for svc in sorted((live or {}).get("orphans", [])):
        if svc in by_unit:
            scan_notes.append("%s is running from a configuration that no longer exists (container %s); it "
                              "can't be restarted or stopped cleanly" % (svc, by_unit[svc]["name"]))

    # Podman objects no quadlet accounts for. Everything a quadlet file names counts as managed: a stopped
    # quadlet has no container (they run with --rm), and disabled units and drop-ins still use theirs.
    refs = quadlet_references(sc, cur_gen, qdir)
    managed_networks = {u["resourceName"] for u in units if u.get("resourceName") and u["type"] == "network"}
    managed_networks |= {"podman"} | set(refs["networks"])  # podman's default network
    quadlet_ctrs = [c for c in containers if c["unit"]]
    managed_volumes = {u["resourceName"] for u in units if u.get("resourceName") and u["type"] == "volume"}
    managed_volumes |= set(refs["volumes"])
    # Anonymous volumes mounted by any container quadlet created (e.g. from an image VOLUME directive) belong
    # to that container; once no quadlet container mounts them they fall back to unmanaged for clean-up.
    managed_volumes |= {v["name"] for c in quadlet_ctrs for v in c.get("anonymousVolumes") or ()}
    managed_image_ids = {c["imageId"] for c in quadlet_ctrs}
    managed_image_names = {normalize_image(u["image"]) for u in units
                           if u.get("image") and not u["image"].endswith((".image", ".build"))}
    for u in units:
        if u["type"] in ("image", "build") and u.get("image"):
            managed_image_names.add(normalize_image(u["image"]))
    managed_image_names |= set(refs["images"])

    def users(pred):
        return [c["name"] for c in containers if pred(c)]

    unmanaged = {
        "containers": [c for c in containers if not c["unit"]],
        "networks": [{"name": n.get("name"), "driver": n.get("driver"), "created": n.get("created"),
                      "usedBy": users(lambda c, n=n: n.get("name") in c["networks"])}
                     for n in networks if n.get("name") not in managed_networks],
        "volumes": [{"name": v.get("Name"), "anonymous": bool(v.get("Anonymous")), "created": v.get("CreatedAt"),
                     "mountpoint": v.get("Mountpoint"),
                     "usedBy": users(lambda c, v=v: v.get("Name") in c["volumes"])}
                    for v in volumes if v.get("Name") not in managed_volumes],
        "images": [],
    }
    for img in images:
        iid = (img.get("Id") or "")[:12]
        names = img.get("Names") or []
        if iid in managed_image_ids or any(normalize_image(n) in managed_image_names for n in names):
            continue
        if img.get("ReadOnly"):
            continue  # additional read-only image stores
        unmanaged["images"].append({
            "id": iid, "names": names, "dangling": bool(img.get("Dangling")) or not names,
            "size": img.get("Size"), "created": img.get("Created"),
            "intermediate": not names and not img.get("Dangling"),
            "usedBy": users(lambda c, iid=iid: c["imageId"] == iid),
        })
    # `images -a` also lists intermediate build layers; only keep those that are dangling leaves
    unmanaged["images"] = [i for i in dedupe_images(unmanaged["images"]) if not i["intermediate"] or i["usedBy"]]

    other_roots = sorted(set(key_display("r%d:" % u["root"], roots) for u in sc["units"]
                             if not (u["logical"] == qdir or u["logical"].startswith(qdir + "/"))))
    json.dump({
        "scope": "user", "user": os.environ.get("USER") or os.path.basename(home), "home": home,
        "quadletDir": qdir, "exists": os.path.isdir(qdir), "selinux": ctx["selinux"],
        "units": units, "otherFiles": others, "dataDirs": datadirs, "unreadable": unreadable,
        "generator": {k: gen[k] for k in ("path", "ok", "noise", "noiseDirs", "failure")},
        "provisional": provisional,
        "generatorErrorsUnmatched": dict([(k, v) for k, v in gen["errors"].items()
                                          if not any(u["file"] == k for u in units)] +
                                         [(p, [m]) for p, m in gen.get("loadErrors", [])
                                          if p not in set(su["path"] for su in shown)]),
        "unmanaged": unmanaged,
        "containerStatus": {c["id"]: c["status"] for c in containers if c["id"]},
        # the refs the update check is asked about (backend.ts checkUpdates), minus those it can't inspect
        "imageIds": local_image_ids(sorted(set(
            u["image"] for u in units if u.get("image") and u["type"] in ("container", "image", "volume")
            and "$" not in u["image"] and not u["image"].endswith((".image", ".build")))), images),
        "dropins": dropins,
        "kubeUnits": kube_sources(sc),
        "stopEdges": edges,
        "externalUnits": external,
        "externalDependents": sorted(u for u, st in external.items() if st in ("active", "activating", "reloading")),
        "scanNotes": scan_notes,
        "otherRoots": other_roots,
        "live": dict(pending, error=live_error),
        "refs": {"complete": refs["complete"], "problems": refs["problems"], "notes": refs["notes"]},
    }, sys.stdout)


def path_of_dropin(p, sc):
    """A drop-in's logical path (through the root and directory it was found in)."""
    info = sc["dropinFiles"].get(p)
    if not info:
        return p
    return key_display("r%d:%s" % (info["root"], info["rel"]), sc["roots"])


def unit_mounts_out(su, sc):
    out = []
    for m in su["mounts"]:
        m = dict(m, originScope=origin_scope(m["origin"], su, sc), origin=path_of_dropin(m["origin"], sc)
                 if m["origin"] != su["path"] else su["logical"])
        out.append(m)
    return out


def key_origins(su, sc, qdir):
    """Where Pull= and Image= come from, every assignment in merge order (resets included)."""
    sec = SECTION_FOR[su["ext"]]
    out = {}
    for key in ("Pull", "Image"):
        out[key] = []
        for e in su["entries"]:
            if e["section"] == sec and e["key"] == key:
                origin = su["logical"] if e["origin"] == su["path"] else path_of_dropin(e["origin"], sc)
                out[key].append({"origin": origin, "scope": origin_scope(e["origin"], su, sc), "value": e["value"],
                                 "continued": e["continued"], "writable": writable(origin, qdir)})
    return out


def origin_scope(origin, su, sc):
    if origin == su["path"]:
        return "unit"
    info = sc["dropinFiles"].get(origin)
    if info and os.path.basename(info["dir"]) == su["name"] + ".d":
        return "own"
    return "shared"


def parse_dryrun_deps(text, name):
    sections, _ = parse_unit(text)
    deps = {}
    for key in DEP_KEYS:
        vals = [w for w in words(sections, "Unit", key) if w not in IMPLICIT_DEPS and w != name]
        deps[key[0].lower() + key[1:]] = sorted(set(vals))
    return deps


if __name__ == "__main__":
    main()
