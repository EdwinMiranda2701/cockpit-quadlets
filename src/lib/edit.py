#!/usr/bin/python3
# cockpit-quadlets editor backend. Runs on the managed host as the logged-in user.
# Python 3.6+ stdlib only.
#
# Runs with quadlet.py and refs.py in front of it (edit.ts): scan(), Failure, quadlet_references().
#
# Reads one JSON request on stdin (secret values travel this way, never in argv) and prints JSON lines:
#   {"progress": "text"}       zero or more, while working
#   {"result": {...}}          last line on success
#   {"error": "text", ...}     last line on failure (exit status is 0 either way)
#
# Requests (see edit.ts for the TypeScript side):
#   {"op": "validate", "change": CHANGE}
#       Copies every quadlet unit file of the tree (no data) into a temp dir, applies CHANGE there, runs the
#       quadlet generator into a temp output dir with QUADLET_UNIT_DIRS pointing at the copy, and runs
#       `systemd-analyze --user verify` on the services generated from the changed files. The same is done
#       for an unchanged copy, so only problems the change introduces count as errors. Symlinked unit files
#       are copied as regular files, so nothing written to the copy can reach the file a link points to.
#       If the generator or systemd-analyze can't run, or fails without a diagnostic we understand, the
#       request fails: no validation result means no Apply.
#   {"op": "apply", "change": CHANGE}
#       Takes the host lock (see host_lock), checks every file still has the content the change was computed
#       from, then: stop -> create secrets -> renames -> writes (each with a backup
#       <file>.before-<label>-<UTC timestamp>) -> chmods -> unlinks -> daemon-reload -> restart -> start.
#       A failure before the reload undoes everything done so far and starts what was stopped. Restart
#       failures are reported; the files stay changed.
#   {"op": "cleanup", "items": [{"kind": "container"|"volume"|"network"|"image", "name", "names", "force", "key"}]}
#       Takes the host lock, checks again that no quadlet file (disabled ones and drop-ins included) and no
#       container uses each object, then removes it. Returns {"removed": [label], "removedKeys": [key of each removed
#       item that carried one], "failed": [{label, message}]}.
#
# CHANGE = {
#   "label": "fix-ports",                       backup label: [a-z0-9-]
#   "files": [{"path", "original": str|null, "content": str|null}],   null original: new file; null content: remove
#   "renames": [{"from", "to"}],                only x.container <-> x.container.disabled (disable, enable);
#                                               directories (stacks) are never renamed, data is never moved
#   "chmods": [{"path", "mode": "600"}],
#   "unlinks": [path],                          only symlinks to /dev/null (masks)
#   "secrets": [{"name", "value"}],             podman secret create NAME - (value on stdin)
#   "stop": [service], "restart": [service], "start": [service],
#   "op": {"kind": "hold"|"unhold"|"pin", "units": [path], "images": {path: Image=}}   only the unit files
# }

import datetime
import errno
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

LABEL_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
SECRET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,252}$")
SERVICE_RE = re.compile(r"^[A-Za-z0-9:_.@\\-]+\.(service|target)$")


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def progress(text):
    emit({"progress": text})


def run(argv, timeout=300, input_text=None, env=None):
    try:
        p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                           timeout=timeout, input=input_text, env=env)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, "", str(e)


def home_dir(menv=None):
    return (menv or {}).get("HOME") or os.path.expanduser("~")


def quadlet_dir(menv=None):
    env = menv if menv is not None else os.environ
    home = home_dir(env)
    return os.environ.get("QUADLET_DIR") or os.path.join(
        env.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"), "containers", "systemd")


def inside(path, root):
    path, root = os.path.normpath(path), os.path.normpath(root)
    return path == root or path.startswith(root + os.sep)


def check_path(path, root, what):
    if not isinstance(path, str) or not os.path.isabs(path) or ".." in path.split(os.sep):
        raise Failure("Invalid path for %s: %r" % (what, path))
    if not inside(path, root):
        raise Failure("%s must be inside %s: %s" % (what, root, path))


def read_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return None


def utc_stamp():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


# ---------- host lock ----------
# One change at a time per user: edits, image updates and clean-up all take it before reading their
# preconditions and hold it through any recovery, so two Cockpit sessions can't both pass the "file is still
# as reviewed" check and overwrite each other, or capture each other's freshly pulled image as the old one.

_host_lock_state = {"fd": None, "depth": 0}  # update.py has its own _lock


def lock_path():
    base = os.environ.get("XDG_RUNTIME_DIR") or "/run/user/%d" % os.getuid()
    if not os.path.isdir(base):
        base = os.path.join(home_dir(), ".cache")
    d = os.path.join(base, "cockpit-quadlets")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return os.path.join(d, "lock")


class host_lock(object):
    """Exclusive, non-blocking, re-entrant within this process (update.py runs edit.py's op_apply)."""

    def __init__(self, what):
        self.what = what

    def __enter__(self):
        if _host_lock_state["depth"] == 0:
            fd = os.open(lock_path(), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as e:
                busy = ""
                if e.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    try:
                        busy = os.read(fd, 300).decode("utf-8", "replace").strip()
                    except OSError:
                        pass
                os.close(fd)
                if e.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    raise
                raise Failure("Another change is in progress on this host%s. Nothing was changed; try again "
                              "when it has finished." % (" (%s)" % busy if busy else ""))
            os.ftruncate(fd, 0)
            since = datetime.datetime.now(datetime.timezone.utc).strftime("%H:%M:%S")
            os.write(fd, ("%s, since %s UTC" % (self.what, since)).encode("utf-8"))
            _host_lock_state["fd"] = fd
        _host_lock_state["depth"] += 1
        return self

    def __exit__(self, *exc):
        _host_lock_state["depth"] -= 1
        if _host_lock_state["depth"] == 0 and _host_lock_state["fd"] is not None:
            os.close(_host_lock_state["fd"])  # closing releases the flock
            _host_lock_state["fd"] = None
        return False


# ---------- validation ----------

def writable_root(roots, qdir):
    """Index of the root changes are written to (the config root), or Failure."""
    for i, r in enumerate(roots):
        if os.path.normpath(r["path"]) == os.path.normpath(qdir):
            return i
    raise Failure("The quadlet generator doesn't search %s (the systemd user manager's environment sets other "
                  "directories), so changes there can't be validated" % qdir)


def _stage_file(src, dst):
    """Copy one unit or drop-in file into the staged tree the way the generator would see it: /dev/null masks
    stay links, other links become regular files (nothing written to the copy can reach a link's target),
    an unreadable file stays unreadable, a directory with a unit name stays a directory."""
    if os.path.islink(src) and os.path.realpath(src) == DEVNULL:
        os.symlink(DEVNULL, dst)
        return
    if os.path.isdir(src):
        os.makedirs(dst, exist_ok=True)
        return
    try:
        with open(src, "rb") as f:
            data = f.read(MAX_FILE + 1)
    except OSError:
        fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o000)
        os.close(fd)
        os.chmod(dst, 0)
        return
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)


def _stage_dropin_dir(src, dst):
    os.makedirs(dst, exist_ok=True)
    try:
        names = os.listdir(src)
    except OSError:
        os.chmod(dst, 0)
        return
    for n in names:
        if n.endswith(".conf"):
            _stage_file(os.path.join(src, n), os.path.join(dst, n))


def copy_roots(sc, dest):
    """Reproduce what the generator reads (search_dirs order, every root) under dest/r<i>: each searched
    directory at its first-visited logical place (a symlinked directory becomes a real one), unit files,
    drop-in directories, masks; no data. Directories that couldn't be listed are reproduced unlistable,
    with the drop-in directories a unit would look up through them, so their diagnostics stay.
    Returns {"roots": [dest/r<i>], "prefixes": [(staged dir, key)], "chmods": [paths to make writable]}."""
    roots = sc["roots"]
    staged_roots = [os.path.join(dest, "r%d" % i) for i in range(len(roots))]
    prefixes, locked = [], []
    unit_names = sorted(set(u["name"] for u in sc["units"]))
    for d in sc["dirs"]:
        sd = os.path.join(staged_roots[d["root"]], d["rel"]) if d["rel"] else staged_roots[d["root"]]
        prefixes.append((sd, "r%d:%s" % (d["root"], d["rel"])))
        if not os.path.exists(d["dir"]) and not os.path.isdir(d["dir"]):
            # an unresolvable path (a symlink loop): podman keeps it in its list and fails to read it
            os.makedirs(os.path.dirname(sd), exist_ok=True)
            if not os.path.lexists(sd):
                os.symlink(sd, sd)
            continue
        os.makedirs(sd, exist_ok=True)
        if d["listable"]:
            for name in d["names"]:
                src = os.path.join(d["dir"], name)
                if unit_ext(name):
                    _stage_file(src, os.path.join(sd, name))
                elif name.endswith(".d") and os.path.isdir(src):
                    _stage_dropin_dir(src, os.path.join(sd, name))
        else:
            # searchable but not listable: drop-in directories are still found by joining their names
            for un in unit_names:
                for dn in dropin_dir_names(un):
                    src = os.path.join(d["dir"], dn)
                    if os.path.isdir(src) and not os.path.exists(os.path.join(sd, dn)):
                        _stage_dropin_dir(src, os.path.join(sd, dn))
            # what matters is whether we can search it (owner bits of another UID's directory don't apply)
            locked.append((sd, 0o111 if os.access(d["dir"], os.X_OK) else 0))
    for sd, mode in reversed(locked):
        os.chmod(sd, mode)
    return {"roots": staged_roots, "prefixes": sorted(prefixes, key=lambda x: -len(x[0])),
            "locked": [sd for sd, _ in locked]}


def unlock_tree(dest):
    """Make a staged tree removable again (unreadable copies were reproduced as such). Top-down, so each
    directory is opened up before the walk lists it."""
    for root, dirs, files in os.walk(dest):
        for n in dirs:
            p = os.path.join(root, n)
            if not os.path.islink(p):
                try:
                    os.chmod(p, 0o755)
                except OSError:
                    pass


def mapped(path, qdir, tree):
    return os.path.join(tree, os.path.relpath(path, qdir)) if inside(path, qdir) else None


def write_new(path, content):
    """Write into the validation copy: unlink first, never open() an existing name, which would follow a link."""
    if os.path.lexists(path):
        os.unlink(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)


def apply_to_tree(change, qdir, tree):
    """The change's file operations on a staged copy of the writable root (tree)."""
    for r in change.get("renames", []):
        src, dst = mapped(r["from"], qdir, tree), mapped(r["to"], qdir, tree)
        if not (src and dst):
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.lexists(src):
            os.rename(src, dst)
        elif os.path.isfile(r["from"]) and unit_ext(os.path.basename(dst)):
            write_new(dst, read_text(r["from"]) or "")  # e.g. enabling x.container.disabled, not in the copy
    for f in change.get("files", []):
        dst = mapped(f["path"], qdir, tree)
        if not dst:
            continue
        name = os.path.basename(dst)
        if f.get("content") is None:
            if os.path.lexists(dst):
                os.unlink(dst)
        elif unit_ext(name) or dst.endswith(".conf"):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            write_new(dst, f["content"])
    for p in change.get("unlinks", []):
        dst = mapped(p, qdir, tree)
        if dst and os.path.islink(dst):
            os.unlink(dst)


def generate_staged(staged, out):
    """Run the generator on a staged copy (QUADLET_UNIT_DIRS = the projected roots) into out. Returns a
    generation keyed like the real tree's."""
    gen = find_generator()
    env = dict(os.environ, QUADLET_UNIT_DIRS=":".join(staged["roots"]))
    argv = [gen, out] if gen.endswith("podman-user-generator") else [gen, "--user", out]
    rc, _, err = run(argv, timeout=60, env=env)
    parsed = parse_generator(rc, err)
    prefixes = staged["prefixes"]

    def to_key(path):
        path = os.path.normpath(path)
        for p, k in prefixes:
            if path == p:
                return k
            if path.startswith(p + "/"):
                root, _, rel = k.partition(":")
                rest = path[len(p) + 1:]
                return "%s:%s" % (root, "/".join(x for x in (rel, rest) if x))
        return None
    blocks = {}
    for name in os.listdir(out) if os.path.isdir(out) else []:
        p = os.path.join(out, name)
        if name.endswith(".service") and os.path.isfile(p):
            with open(p, encoding="utf-8", errors="surrogateescape") as fh:
                blocks[name] = fh.read()
    g = generation(blocks, parsed, to_key, [(p, k) for p, k in prefixes])
    for svc, info in g["services"].items():
        info["file"] = os.path.join(out, svc)
    return g



CANARY_KEY = "CockpitQuadletsCanary"
# systemd-analyze couldn't set up its test manager: nothing it says about the units means anything
MANAGER_FATAL_RE = re.compile(r"Failed to (initialize manager|start up manager|allocate manager object|set up |"
                              r"connect to bus)", re.I)
# Lines systemd-analyze prints that say nothing about the units, allowed next to a failure (F7). Anything
# else that isn't about a unit or file goes with exit status 1 only when it is one of these.
INFO_LINE_RE = re.compile(r"^(Running in (system|user) mode\b|Detected (virtualization|architecture) |"
                          r"Hostname set to |Initializing machine ID )")
UNIT_LINE_RE = re.compile(r"^(?:Unit )?([A-Za-z0-9:_.@\\-]+\.(?:service|socket|target|timer|path|mount|slice|scope|"
                          r"device|swap|automount))\b:?\s*(.*)$")


def verify(paths, out, requested=None):
    """`systemd-analyze --user verify` on generated units. Returns {"file", "unit", "foreign", "manager"}, each a
    set of normalized lines (line numbers and the output and runtime directories removed):
      file:    lines about a requested unit's file (<out>/x.service:N: ...)
      unit:    lines starting with a requested unit's name (x.service: ..., Unit x.service ...)
      foreign: lines about any other unit or file (a dependency, a system unit); never attribution
      manager: everything else
    Raises Failure when the result can't be trusted: it didn't run (missing, timeout, crash, exit status
    other than 0/1), the test manager failed to start, the canary unit's controlled warning is missing (so it
    didn't parse what we gave it), it exited 1 without a line about a requested unit, or it exited 1 with any
    line that is about no unit or file and isn't known chatter (INFO_LINE_RE), however much else is
    attributed (F7): that failure could be the reason for the exit status, so no line explains it.
    Each run gets its own private XDG_RUNTIME_DIR: verify starts a test manager that binds
    $XDG_RUNTIME_DIR/systemd/private, which would take over the real user manager's socket."""
    res = {"file": set(), "unit": set(), "foreign": set(), "manager": set()}
    if not paths:
        return res
    requested = set(requested if requested is not None else (os.path.basename(p) for p in paths))
    canary = "cockpit-quadlets-canary-%s.service" % os.urandom(6).hex()
    canary_path = os.path.join(out, canary)
    with open(canary_path, "w") as fh:
        fh.write("[Service]\nExecStart=/bin/true\n%s=1\n" % CANARY_KEY)
    runtime = tempfile.mkdtemp(prefix="cockpit-quadlets-rt-")
    os.chmod(runtime, 0o700)
    try:
        env = dict(os.environ, XDG_RUNTIME_DIR=runtime)
        try:
            p = subprocess.run(["systemd-analyze", "--user", "verify"] + sorted(paths) + [canary_path],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                               timeout=60, env=env)
            rc, text = p.returncode, p.stdout + p.stderr
        except (OSError, subprocess.TimeoutExpired) as e:
            raise Failure("Validation could not run: systemd-analyze verify did not complete", str(e))
    finally:
        shutil.rmtree(runtime, ignore_errors=True)
        try:
            os.unlink(canary_path)
        except OSError:
            pass
    canary_seen = False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        line = line.replace(runtime, "$XDG_RUNTIME_DIR")
        if line.startswith(out + "/"):
            rest = line[len(out) + 1:]
            name = rest.split(":", 1)[0]
            msg = re.sub(r"^[^:]+:\d+:\s*", "", rest)
            if name == canary:
                if CANARY_KEY in msg:
                    canary_seen = True
                continue
            (res["file"] if name in requested else res["foreign"]).add("%s: %s" % (name, msg))
            continue
        line = line.replace(out + "/", "")
        if canary in line:
            continue
        m = UNIT_LINE_RE.match(line)
        if m and m.group(1) in requested:
            res["unit"].add(line)
        elif m or line.startswith("/"):
            res["foreign"].add(line)
        else:
            res["manager"].add(line)
    if rc not in (0, 1):
        raise Failure("Validation could not run: systemd-analyze verify failed (exit status %d)" % rc,
                      text.strip() or None)
    fatal = [l for l in res["manager"] if MANAGER_FATAL_RE.search(l)]
    if fatal:
        raise Failure("Validation could not run: systemd-analyze could not start its test manager",
                      "\n".join(sorted(fatal)))
    if not canary_seen:
        raise Failure("Validation could not run: systemd-analyze verify did not check the units (its "
                      "self-test produced no result)", text.strip() or None)
    if rc == 1 and not (res["file"] or res["unit"]):
        raise Failure("Validation could not run: systemd-analyze verify failed without naming a unit",
                      text.strip() or None)
    unexplained = sorted(l for l in res["manager"] if not INFO_LINE_RE.match(l))
    if rc == 1 and unexplained:
        raise Failure("Validation could not run: systemd-analyze verify failed with output that is about no "
                      "unit", "\n".join(unexplained))
    res["manager"] = set()  # what's left is informational chatter
    return res


# ---------- comparing generations ----------

class ChangeInfo(object):
    """What a change does to the tree, in keys (r<root>:<logical rel>), derived from its file operations
    only: a client can't declare a service allowed to be lost, or allowed to change.
    A drop-in written, created or removed touches every unit it applies to, before or after the change (F2):
    see add_dropins."""

    def __init__(self, change, qdir, w):
        self.w = w
        self.qdir = qdir
        self.renames = []  # (from key, to key)
        self.removed = set()
        self.touched = set()  # keys written or created (after the renames)
        self.via_dropins = set()  # unit keys a written or removed drop-in applies to
        for r in change.get("renames", []):
            if inside(r["from"], qdir) and inside(r["to"], qdir):
                self.renames.append((self.key(r["from"]), self.key(r["to"])))
        for f in change.get("files", []):
            if not inside(f["path"], qdir):
                continue
            if f.get("content") is None:
                self.removed.add(self.key(f["path"]))
            else:
                self.touched.add(self.key(f["path"]))
        for p in change.get("unlinks", []):
            if inside(p, qdir):
                self.touched.add(self.key(p))
        for a, b in self.renames:
            self.touched.add(b)

    def add_dropins(self, *scans):
        """Units the change's drop-in files apply to, in each scan (the tree before, the tree after)."""
        files = self.touched | self.removed | set(a for a, _ in self.renames)
        for sc in scans:
            if not sc:
                continue
            by_path = {u["path"]: u for u in sc["units"]}
            for info in sc["dropinFiles"].values():
                if "r%d:%s" % (info["root"], info["rel"]) not in files:
                    continue
                for p in info["appliesTo"]:
                    u = by_path.get(p)
                    if u:
                        self.via_dropins.add("r%d:%s" % (u["root"], u["rel"]))

    def key(self, path):
        rel = os.path.relpath(path, self.qdir)
        return "r%d:%s" % (self.w, "" if rel == "." else rel)

    def rename(self, k):
        if not k:
            return k
        for a, b in self.renames:
            if k == a:
                return b
            if k.startswith(a + "/") or (a.endswith(":") and k.startswith(a)):
                return b + k[len(a):]
        return k

    def is_touched(self, k):
        if not k:
            return False
        return k in self.via_dropins or any(k == t or k.startswith(t.rstrip("/") + "/") for t in self.touched)

    def own_file_touched(self, k):
        return bool(k) and k in self.touched

    def intended_removal(self, k):
        if not k:
            return False
        if k in self.removed:
            return True
        after = self.rename(k)
        return after != k and not unit_ext(after.rsplit("/", 1)[-1].split(":", 1)[-1])


def _display(key, roots, qdir):
    path = key_display(key, roots)
    if path and inside(path, qdir):
        return os.path.relpath(path, qdir)
    return path


def compare_generations(before, after, info, live, roots, qdir, after_scan=None, notes=None):
    """The 'never worse' rule. Returns a dict of lists; 'errors' block applying. notes: {directory: text}
    for directories the scan notes as nothing podman can use (another UID's app data, an unresolvable
    link): podman's errors about them, in both trees, are listed as notes, not as problems (L8)."""
    B, A = before["services"], after["services"]
    disp = lambda k: _display(k, roots, qdir) if k else "?"
    res = {"errors": [], "existing": [], "fixed": [], "restored": [], "removed": [], "touched": [],
           "pendingUnloads": [], "pendingSwitches": [], "pendingExternal": [], "unexpected": [],
           "notGenerated": [], "viaDropins": [], "notes": []}

    def err(file, message):
        res["errors"].append({"file": file, "message": message})

    after_errors = {}
    for kind, k, msg in after["errors"]:
        after_errors.setdefault(k, []).append(msg)

    def cause_for(k):
        """Why the unit behind key k doesn't generate (after the change)."""
        if k in after_errors:
            return "; ".join(after_errors[k])
        d = k.rsplit("/", 1)[0] if "/" in k else k.split(":", 1)[0] + ":"
        sib = [(kk, m) for kk, ms in after_errors.items() for m in ms
               if kk and kk != k and (kk.rsplit("/", 1)[0] if "/" in kk else kk.split(":", 1)[0] + ":") == d]
        if sib:
            return "%s fails to load, so podman skips every unit in its directory" % disp(sib[0][0])
        return "it is no longer generated"

    substituted = set()
    for svc, b in B.items():
        expect_key = info.rename(b["key"])
        if svc not in A:
            if info.intended_removal(b["key"]):
                res["removed"].append(svc)
            else:
                err(disp(b["key"]), "%s would be lost: %s" % (svc, cause_for(expect_key)))
            continue
        a = A[svc]
        if a["key"] != expect_key:
            substituted.add(svc)
            err(disp(a["key"]), "%s would be generated from %s instead of %s" % (svc, disp(a["key"]), disp(expect_key)))
    for svc, a in A.items():
        if svc in B:
            continue
        if info.is_touched(a["key"]):
            res["touched"].append(svc)
        else:
            res["restored"].append({"service": svc, "source": disp(a["key"])})
    # generator errors: new ones block, old ones are reported with what they cost. A drop-in directory
    # that can't be read because its parent can't be is the same problem, reported once.
    def collapse(errs):
        dirs = set(k for kind, k, _ in errs if kind == "dir")
        return set(e for e in errs if not (e[0] == "dropin-dir" and e[1] and e[1].rsplit("/", 1)[0] in dirs))
    mapped_before = collapse(set((kind, info.rename(k), m) for kind, k, m in before["errors"]))
    after = dict(after, errors=collapse(after["errors"]))
    for kind, k, m in sorted(after["errors"] - mapped_before, key=str):
        err(disp(k), m if kind != "dir" else "can't be read: " + m)
    dkey = lambda k: k.rsplit("/", 1)[0] if "/" in k else k.split(":", 1)[0] + ":"
    notes = notes or {}

    def note_for(kind, k):
        path = key_display(k, roots) if k else None
        if kind == "dropin-dir" and path:
            path = os.path.dirname(path)
        if kind not in ("dir", "dropin-dir") or not path:
            return None
        return notes.get(path) or notes.get(os.path.realpath(path))
    for kind, k, m in sorted(after["errors"] & mapped_before, key=str):
        if note_for(kind, k):
            if note_for(kind, k) not in res["notes"]:
                res["notes"].append(note_for(kind, k))
            continue
        skipped = sorted(u["service"] for u in (after_scan or {}).get("units", [])
                         if kind == "load" and u["state"] == "dropped" and k and
                         dkey("r%d:%s" % (u["root"], u["rel"])) == dkey(k))
        res["existing"].append({"file": disp(k), "message": m + ("" if not skipped else
                                                                 " (podman skips %s)" % ", ".join(skipped))})
    for kind, k, m in sorted(mapped_before - after["errors"], key=str):
        res["fixed"].append({"file": disp(k), "message": m})
    # services nobody touched or declared must not change
    for svc, a in A.items():
        if svc not in B or svc in substituted:
            continue
        if info.is_touched(a["key"]) or info.is_touched(info.rename(B[svc]["key"])):
            res["touched"].append(svc)
            if not info.own_file_touched(a["key"]) and a["norm"] != B[svc]["norm"]:
                res["viaDropins"].append(svc)
            continue
        if a["norm"] != B[svc]["norm"]:
            res["unexpected"].append(svc)
            err(disp(a["key"]), "this change also changes %s (through the order of the files or a drop-in it "
                                "doesn't write), which nothing in it explains" % svc)
    # touched unit files that generate nothing
    gen_keys = set(a["key"] for a in A.values())
    existing_keys = set(k for _, k, _ in after["errors"] & mapped_before)
    for k in sorted(info.touched):
        name = k.rsplit("/", 1)[-1].split(":", 1)[-1]
        if not unit_ext(name) or k in gen_keys:
            continue
        if any(t == k or t.startswith(k + "/") for t in gen_keys):
            continue
        if k in existing_keys:
            continue
        res["notGenerated"].append(disp(k))
        if not any(e["file"] == disp(k) for e in res["errors"]):
            err(disp(k), "no service is generated from it")
    # the live manager: what a reload does beyond before -> after
    if live is not None:
        pend = live_pending(A, B, live, info.rename, info.intended_removal,
                            set(res["touched"]) | set(res["unexpected"]), substituted, disp, cause_for)
        res.update(pend)
    return res


def check_expectations(expect, A, after_scan, info, roots, qdir):
    """Each {unit (path), key, value | notValue} against the after tree: the generator's X-block for a unit it
    generates (with the key's lookup semantics), the resolver for one it doesn't (a disabled unit)."""
    errors = []
    by_key = {a["key"]: a for a in A.values()}
    for ex in expect:
        k = info.key(ex["unit"])
        name = ex["unit"].rsplit("/", 1)[-1]
        ext = unit_ext(name[:-len(".disabled")] if name.endswith(".disabled") else name)
        if not ext:
            errors.append({"file": _display(k, roots, qdir), "message": "can't check %s=: not a unit" % ex["key"]})
            continue
        a = by_key.get(k)
        if a:
            val = generated_value(a["text"], ext, ex["key"], True)
        else:
            u = next((u for u in (after_scan or {}).get("units", []) if "r%d:%s" % (u["root"], u["rel"]) == k), None)
            if u is None:
                errors.append({"file": _display(k, roots, qdir), "message": "can't check %s=: the unit is gone" % ex["key"]})
                continue
            val = effective(u["entries"], SECTION_FOR[ext], ex["key"], True)
        if "value" in ex and val != ex["value"]:
            errors.append({"file": _display(k, roots, qdir), "message": "%s= would be %s, not %s as intended" % (
                ex["key"], "unset" if val is None else repr(val), ex["value"])})
        if "notValue" in ex and val == ex["notValue"]:
            errors.append({"file": _display(k, roots, qdir), "message": "%s=%s still applies after this change (another "
                                                                        "file sets it)" % (ex["key"], val)})
    return errors


def derived_expectations(change):
    """hold/unhold/pin: the result the operation must have, whatever the client asked to check."""
    op = change.get("op") or {}
    out = list(change.get("expect") or [])
    kind = op.get("kind")
    for path in op.get("units") or []:
        if kind == "hold":
            out.append({"unit": path, "key": "Pull", "value": "never"})
        elif kind == "unhold":
            out.append({"unit": path, "key": "Pull", "notValue": "never"})
        elif kind == "pin":
            img = (op.get("images") or {}).get(path)
            if not img:
                raise Failure("Pin change without the intended Image= for %s" % path)
            out.append({"unit": path, "key": "Image", "value": img})
    return out


def changed_rels(change, qdir):
    rels = set()
    for f in change.get("files", []):
        if inside(f["path"], qdir) and f.get("content") is not None:
            rels.add(os.path.relpath(f["path"], qdir))
    for r in change.get("renames", []):
        if inside(r["to"], qdir):
            rels.add(os.path.relpath(r["to"], qdir))
    return rels


OP_KEY = {"hold": "Pull", "unhold": "Pull", "pin": "Image"}


def op_scope_problems(change, sc, qdir):
    """hold/unhold/pin (T3) edit only the unit file itself: no other file operation, and never when the key
    they change (Pull=, Image=) comes from a drop-in (own, prefix, type or template), whatever the client
    computed. Returns [problem]."""
    op = change.get("op") or {}
    if not op:
        return []
    out = []
    units = set(op.get("units") or [])
    for f in change.get("files", []):
        if f["path"] not in units or f.get("content") is None or f.get("original") is None:
            out.append("%s isn't one of the unit files this %s changes; it only edits the unit file itself" % (
                os.path.relpath(f["path"], qdir), op["kind"]))
    for k in ("renames", "moves", "chmods", "unlinks", "secrets"):
        if change.get(k):
            out.append("%s doesn't %s anything" % (op["kind"], k[:-1]))
    key = OP_KEY[op["kind"]]
    for path in sorted(units):
        u = next((u for u in sc["units"] if u["logical"] == path), None)
        if u is None:
            continue  # op_crosscheck reports it
        sec = SECTION_FOR[u["ext"]]
        dropins = [e["origin"] for e in u["entries"] if e["section"] == sec and e["key"] == key and
                   e["origin"] != u["path"]]
        if dropins:
            info = sc["dropinFiles"].get(dropins[-1]) or {}
            shown = key_display("r%d:%s" % (info["root"], info["rel"]), sc["roots"]) if info else dropins[-1]
            out.append("%s= of %s is set in the drop-in %s; this page only edits the unit file, so change it there "
                       "by hand" % (key, os.path.relpath(path, qdir), shown))
    return out


def op_crosscheck(change, sc, gen, qdir):
    """hold/unhold/pin (Sol 9): the unit's merged reading must be one podman's own generation confirms
    (matched), or the file this page chose to edit may not be the one that decides. Returns [problem]."""
    out = []
    by_key = {g["key"]: g["text"] for g in gen["services"].values() if g.get("key")}
    for path in (change.get("op") or {}).get("units") or []:
        u = next((u for u in sc["units"] if u["logical"] == path), None)
        if u is None or u["state"] != "enabled":
            out.append("%s is not a unit podman runs (%s); it can't be changed automatically" % (
                os.path.relpath(path, qdir), u["state"] if u else "not found"))
            continue
        res = cross_check(u, by_key.get("r%d:%s" % (u["root"], u["rel"])))
        if res != "matched":
            out.append("podman's reading of %s %s; change it by hand" % (
                os.path.relpath(path, qdir), "differs from this page's" if res == "mismatch" else "can't be checked"))
    return out


def validation_scan(menv=None):
    menv = menv if menv is not None else manager_env()
    sc = full_scan(menv)
    return menv, sc


def project(change, sc, info, live, qdir, w, tmp):
    """The change on staged copies of the tree (before, after), generated and compared with the live
    manager. Nothing real is touched. Returns (cmp, gen_b, gen_a, after_scan, out_b, out_a)."""
    before, after = os.path.join(tmp, "before"), os.path.join(tmp, "after")
    out_b, out_a = os.path.join(tmp, "out-before"), os.path.join(tmp, "out-after")
    for d in (out_b, out_a):
        os.makedirs(d)
    st_b = copy_roots(sc, before)
    st_a = copy_roots(sc, after)
    apply_to_tree(change, qdir, st_a["roots"][w])
    gen_b = generate_staged(st_b, out_b)
    gen_a = generate_staged(st_a, out_a)
    after_roots = [{"path": p, "users": False} for p in st_a["roots"]]
    after_scan = scan(after_roots, sc["ctx"])
    info.add_dropins(sc, after_scan)
    cmp = compare_generations(gen_b, gen_a, info, live, sc["roots"], qdir, after_scan, scan_notes(sc))
    return cmp, gen_b, gen_a, after_scan, out_b, out_a


def scan_notes(sc):
    """{directory: note} for what the scan says nothing podman can use is in (L7, L8, D2)."""
    out = {}
    for n in sc["notes"]:
        if n["what"] in ("foreign-dir", "unresolvable"):
            text = n["message"] + ("; podman can't read it either, so no quadlet there is in use"
                                   if n["what"] == "foreign-dir" else "")
            out[n["dir"]] = text
            out[os.path.realpath(n["dir"])] = text
    return out


def op_validate(change):
    menv, sc = validation_scan()
    qdir = quadlet_dir(menv)
    check_change(change, qdir, home_dir(menv))
    roots = sc["roots"]
    w = writable_root(roots, qdir)
    expect = derived_expectations(change)
    live = live_norm(live_generation(menv, sc), sc)
    info = ChangeInfo(change, qdir, w)
    tmp = tempfile.mkdtemp(prefix="cockpit-quadlets-")
    try:
        cmp, gen_b, gen_a, after_scan, out_b, out_a = project(change, sc, info, live, qdir, w, tmp)
        errors = list(cmp["errors"])
        errors += check_expectations(expect, gen_a["services"], after_scan, info, roots, qdir)

        # systemd's own checks on what the change touches, restores or declares, against the same services
        # before the change
        targets = sorted(set(cmp["touched"]) | set(r["service"] for r in cmp["restored"]))
        targets = [s for s in targets if s in gen_a["services"]]
        base = [s for s in targets if s in gen_b["services"]]
        vb = verify([gen_b["services"][s]["file"] for s in base], out_b)
        va = verify([gen_a["services"][s]["file"] for s in targets], out_a)
        ver_b, ver_a = vb["file"] | vb["unit"], va["file"] | va["unit"]
        split = lambda v: {"file": v.split(": ", 1)[0], "message": v.split(": ", 1)[-1]}
        errors += [split(v) for v in sorted(ver_a - ver_b)]
        errors += [{"file": None, "message": "systemd-analyze verify: " + m} for m in sorted(va["foreign"] - vb["foreign"])]
        existing = cmp["existing"] + [split(v) for v in sorted(ver_a & ver_b)]
        existing += [{"file": None, "message": "systemd-analyze verify: " + m} for m in sorted(va["foreign"] & vb["foreign"])]
        warnings = sorted(set(gen_a["parsed"]["warnings"]) - set(gen_b["parsed"]["warnings"]))

        for s in change.get("secrets", []):
            rc, _, _ = run(["podman", "secret", "exists", s["name"]], timeout=30)
            if rc == 0:
                errors.append({"file": None, "message": "A podman secret named %s already exists" % s["name"]})
        errors += [{"file": None, "message": c} for c in check_originals(change)]
        errors += [{"file": None, "message": m} for m in op_scope_problems(change, sc, qdir)]
        errors += [{"file": None, "message": m} for m in op_crosscheck(change, sc, gen_b, qdir)]
        services = {}
        for s in targets:
            k = gen_a["services"][s]["key"]
            services[key_display(k, roots)] = s
        return {
            "ok": not errors,
            "errors": errors,
            "existing": existing,
            "fixed": cmp["fixed"],
            "warnings": warnings,
            "notGenerated": cmp["notGenerated"],
            "services": services,
            # every service the tree generates after the change, touched or not (e.g. a dependent that
            # stops with a changed unit and should start again)
            "generated": sorted(gen_a["services"]),
            "restored": [dict(r, active=(live["services"].get(r["service"], {}).get("active") == "active"))
                         for r in cmp["restored"]],
            "viaDropins": sorted(cmp["viaDropins"]),
            "notes": cmp["notes"],
            "pendingUnloads": cmp["pendingUnloads"],
            "pendingSwitches": cmp["pendingSwitches"],
            "pendingExternal": cmp["pendingExternal"],
            "fingerprint": fingerprint(sc),
        }
    finally:
        unlock_tree(tmp)
        shutil.rmtree(tmp, ignore_errors=True)


# ---------- apply ----------

def check_change(change, qdir, home=None):
    home = home or home_dir()
    label = change.get("label", "")
    if not LABEL_RE.match(label):
        raise Failure("Invalid change label %r" % label)
    ack = change.get("ack") or {}
    if not isinstance(ack, dict) or not all(isinstance(x, str) for k in ("unloads", "switches")
                                            for x in ack.get(k) or []):
        raise Failure("Invalid acknowledgement")
    for ex in change.get("expect") or []:
        if not (isinstance(ex, dict) and isinstance(ex.get("unit"), str) and isinstance(ex.get("key"), str)):
            raise Failure("Invalid expectation %r" % ex)
        check_path(ex["unit"], qdir, "Expectation")
    op = change.get("op") or {}
    if op and op.get("kind") not in ("hold", "unhold", "pin"):
        raise Failure("Invalid operation %r" % op.get("kind"))
    for path in op.get("units") or []:
        check_path(path, qdir, "Operation unit")
    if change.get("moves"):
        raise Failure("This version doesn't move app data; move it by hand")
    for f in change.get("files", []):
        check_path(f["path"], home, "File")
        check_no_linked_dir(f["path"], qdir)
        if f.get("content") is not None and not isinstance(f["content"], str):
            raise Failure("Invalid content for " + f["path"])
        if os.path.islink(f["path"]):
            raise Failure("%s is a symlink; this page doesn't change files through links. Change the file it "
                          "points to (%s) by hand, or replace the link with a copy." % (f["path"], os.path.realpath(f["path"])))
    for r in change.get("renames", []):
        check_path(r["from"], qdir, "Rename source")
        check_path(r["to"], qdir, "Rename target")
        check_rename(r["from"], r["to"])
        check_no_linked_dir(r["from"], qdir)
        check_no_linked_dir(r["to"], qdir)
    for c in change.get("chmods", []):
        check_path(c["path"], home, "chmod")
        check_no_linked_dir(c["path"], qdir)
        if os.path.islink(c["path"]):
            raise Failure("%s is a symlink; chmod would change the file it points to" % c["path"])
        if not re.match(r"^[0-7]{3,4}$", c.get("mode", "")):
            raise Failure("Invalid mode %r" % c.get("mode"))
    for p in change.get("unlinks", []):
        check_path(p, qdir, "Unmask")
        check_no_linked_dir(p, qdir)
    for s in change.get("secrets", []):
        if not SECRET_NAME_RE.match(s.get("name", "")):
            raise Failure("Invalid secret name %r" % s.get("name"))
        if not isinstance(s.get("value"), str) or not s["value"]:
            raise Failure("Secret %s has no value" % s.get("name"))
    for key in ("stop", "restart", "start"):
        for svc in change.get(key, []):
            if not SERVICE_RE.match(svc):
                raise Failure("Invalid service name %r" % svc)


def check_no_linked_dir(path, qdir):
    """A path below the quadlet directory must not go through a symlinked directory: writing there would
    change the link's target, which the review doesn't show."""
    if not inside(path, qdir):
        return
    rel = os.path.relpath(os.path.dirname(path), qdir)
    cur = qdir
    for part in ([] if rel == "." else rel.split(os.sep)):
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            raise Failure("%s is a symlink to %s; this page doesn't change files through linked directories. "
                          "Change them by hand." % (cur, os.path.realpath(cur)))


def check_rename(src, dst):
    """The only renames are disabling and enabling a unit file (x.container <-> x.container.disabled). A
    directory (a stack) is never renamed by this version."""
    if os.path.isdir(src) and not os.path.islink(src):
        raise Failure("This version doesn't rename directories (stacks); rename %s by hand" % src)
    if os.path.dirname(src) != os.path.dirname(dst):
        raise Failure("A rename stays in its directory: %s -> %s" % (src, dst))
    plain = dst if src == dst + ".disabled" else src if dst == src + ".disabled" else None
    if plain is None or not unit_ext(os.path.basename(plain)):
        raise Failure("Only disabling or enabling a unit file renames it, not %s -> %s" % (src, dst))


def check_originals(change):
    problems = []
    for f in change.get("files", []):
        cur = read_text(f["path"]) if not os.path.islink(f["path"]) else None
        if f.get("original") is None:
            if os.path.lexists(f["path"]):
                problems.append("%s already exists" % f["path"])
        elif cur != f["original"]:
            problems.append("%s changed on disk since this change was prepared" % f["path"])
    for r in change.get("renames", []):
        if not os.path.lexists(r["from"]):
            problems.append("%s no longer exists" % r["from"])
        if os.path.lexists(r["to"]):
            problems.append("%s already exists" % r["to"])
    for p in change.get("unlinks", []):
        if not (os.path.islink(p) and os.path.realpath(p) == "/dev/null"):
            problems.append("%s is not a mask (symlink to /dev/null)" % p)
    return problems


def systemctl(verb, services, timeout=900):
    if not services:
        return
    argv = ["systemctl", "--user", verb, "--"] + list(services)
    rc, _, err = run(argv, timeout=timeout)
    if rc != 0:
        raise Failure("systemctl %s %s failed" % (verb, " ".join(services)), err.strip())


def write_atomic(path, content, mode):
    d, name = os.path.split(path)
    tmp = os.path.join(d, ".%s.tmp-%d-%s" % (name, os.getpid(), os.urandom(6).hex()))
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(tmp, flags, mode & 0o777)
        try:
            os.fchmod(fd, mode)
        except Exception:
            os.close(fd)
            raise
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def copy_backup(src, dst, mode):
    """Create a new backup file at dst with mode applied before any bytes are written."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(dst, flags, mode & 0o777)
    try:
        try:
            os.fchmod(fd, mode)
        except Exception:
            os.close(fd)
            raise
        with os.fdopen(fd, "wb") as dst_fh, open(src, "rb") as src_fh:
            shutil.copyfileobj(src_fh, dst_fh)
            dst_fh.flush()
            os.fsync(dst_fh.fileno())
    except Exception:
        if os.path.lexists(dst):
            try:
                os.unlink(dst)
            except OSError:
                pass
        raise


def op_apply(change):
    with host_lock("applying a change: " + change.get("label", "")):
        return _apply(change)


STOP_PROPS = ("RequiredBy", "RequisiteOf", "BoundBy", "ConsistsOf", "PropagatesStopTo")
ACTIVE_STATES = ("active", "activating", "reloading", "refreshing")


def stop_closure(services):
    """Every unit systemd stops when these stop (RequiredBy, RequisiteOf, BoundBy, ConsistsOf,
    PropagatesStopTo, transitively), with its ActiveState. Raises Failure when systemd can't say."""
    seen, queue = set(services), list(services)
    states = {}
    while queue:
        props = show_units(queue, ("Id", "ActiveState") + STOP_PROPS)
        if props is None:
            raise Failure("Could not read which services depend on %s; nothing was changed" % ", ".join(queue))
        queue = []
        for unit, st in props.items():
            states[unit] = st.get("ActiveState")
            for k in STOP_PROPS:
                for dep in (st.get(k) or "").split():
                    if dep not in seen:
                        seen.add(dep)
                        queue.append(dep)
    return states


def active_now(units):
    props = show_units(sorted(units), ("Id", "ActiveState")) or {}
    return {u for u in units if props.get(u, {}).get("ActiveState") in ACTIVE_STATES}


def check_ack(cmp, change):
    ack = change.get("ack") or {}
    unloads = sorted(p["service"] for p in cmp["pendingUnloads"])
    switches = sorted(p["service"] for p in cmp["pendingSwitches"])
    if unloads != sorted(ack.get("unloads") or []) or switches != sorted(ack.get("switches") or []):
        raise Failure("The systemd user manager's state changed since the review (%s); reopen it" % (
            "a reload would now also affect %s" % ", ".join(unloads + switches) if unloads + switches else
            "a reload would no longer affect %s as acknowledged" % ", ".join(
                sorted(set(ack.get("unloads") or []) | set(ack.get("switches") or [])))))


def reload_unacked(menv, allowed):
    """Services a daemon-reload of the tree as it is now would unload or switch, beyond `allowed` (what the
    review acknowledged and what the change itself touches). Returns ([service], None), or (None, why) when
    that can't be told."""
    try:
        sc = full_scan(menv)
        gen = real_generation(menv, sc)
        live = live_norm(live_generation(menv, sc), sc)
    except Failure as e:
        return None, "%s%s" % (e, ": " + e.detail if e.detail else "")
    pend = live_pending(gen["services"], gen["services"], live)
    return sorted(set(p["service"] for p in pend["pendingUnloads"] + pend["pendingSwitches"]) - set(allowed)), None


def _apply(change):
    menv, sc = validation_scan()
    qdir = quadlet_dir(menv)
    check_change(change, qdir, home_dir(menv))
    problems = check_originals(change)
    if problems:
        raise Failure("Nothing was changed: " + "; ".join(problems))
    w = writable_root(sc["roots"], qdir)
    if not change.get("fingerprint") or fingerprint(sc) != change["fingerprint"]:
        raise Failure("Quadlet files changed since this change was reviewed; nothing was changed. Close it and "
                      "review it again.")
    info = ChangeInfo(change, qdir, w)
    info.add_dropins(sc)
    expect = derived_expectations(change)
    stopped = list(change.get("stop", []))
    # H7: everything systemd would stop along with change.stop must be in it, so a failure starts it again
    closure = stop_closure(stopped) if stopped else {}
    extra = sorted(u for u, st in closure.items() if u not in stopped and st in ACTIVE_STATES)
    if extra:
        raise Failure("Stopping %s would also stop %s, which this change didn't include; nothing was changed. "
                      "Close it and review it again." % (", ".join(stopped), ", ".join(extra)))
    was_active = set(u for u, st in closure.items() if st in ACTIVE_STATES)
    gen_before = real_generation(menv, sc)
    bad = op_scope_problems(change, sc, qdir) + op_crosscheck(change, sc, gen_before, qdir)
    if bad:
        raise Failure("Nothing was changed: " + "; ".join(bad))
    # D1/F4: what the reload will do to the live manager, from staged copies, before anything is stopped or
    # written: a review whose acknowledgement no longer matches is refused here, with nothing to undo
    live = live_norm(live_generation(menv, sc), sc)
    tmp = tempfile.mkdtemp(prefix="cockpit-quadlets-")
    try:
        proj = project(change, sc, info, live, qdir, w, tmp)[0]
    finally:
        unlock_tree(tmp)
        shutil.rmtree(tmp, ignore_errors=True)
    if proj["errors"]:
        raise Failure("Nothing was changed: the quadlet generator doesn't accept the change on this host: " + "; ".join(
            ("%s: %s" % (p["file"], p["message"])) if p.get("file") else p["message"] for p in proj["errors"][:5]))
    try:
        check_ack(proj, change)
    except Failure as e:
        raise Failure("%s. Nothing was changed." % str(e).rstrip("."))
    # what the change itself loads, unloads or restores: never "unacknowledged" when recovery reloads
    own = set(proj["touched"]) | set(proj["removed"]) | set(r["service"] for r in proj["restored"])

    label = change["label"]
    stamp = utc_stamp()
    undo = []  # callables, run in reverse on failure
    state = {"reload": False}  # set once daemon-reload ran (or was tried): only then does recovery reload
    result = {"backups": [], "written": [], "restarted": [], "started": [], "restartError": None}
    try:
        if stopped:
            progress("Stopping " + ", ".join(stopped))
            systemctl("stop", stopped)

        for s in change.get("secrets", []):
            progress("Creating podman secret " + s["name"])
            rc, _, err = run(["podman", "secret", "create", s["name"], "-"], timeout=60, input_text=s["value"])
            if rc != 0:
                raise Failure("Could not create podman secret " + s["name"], err.strip())
            undo.append(lambda n=s["name"]: must(["podman", "secret", "rm", n], "removing podman secret " + n))

        for r in change.get("renames", []):
            progress("Renaming %s to %s" % (os.path.relpath(r["from"], qdir), os.path.relpath(r["to"], qdir)))
            os.rename(r["from"], r["to"])
            undo.append(lambda r=r: os.rename(r["to"], r["from"]))

        for f in change.get("files", []):
            path, content = f["path"], f.get("content")
            exists = os.path.lexists(path)
            if exists:
                st = os.stat(path)
                orig_mode = st.st_mode & 0o7777
                backup_mode = 0o600 if label == "secrets" else orig_mode
                backup = "%s.before-%s-%s" % (path, label, stamp)
                n = 1
                while True:
                    try:
                        copy_backup(path, backup, backup_mode)
                        break
                    except FileExistsError:
                        n += 1
                        backup = "%s.before-%s-%s-%d" % (path, label, stamp, n)
                result["backups"].append(backup)
                # put back with its old mtime too, so systemd doesn't see a changed file (NeedDaemonReload)
                undo.append(lambda p=path, b=backup, m=orig_mode, t=(st.st_atime_ns, st.st_mtime_ns): (
                    write_atomic(p, read_text(b), m), os.utime(p, ns=t), os.unlink(b)))
            else:
                mode = 0o644
                undo.append(lambda p=path: os.path.lexists(p) and os.unlink(p))
            if content is None:
                progress("Removing " + path)
                os.unlink(path)  # the backup keeps it
            else:
                progress("Writing " + path)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                write_atomic(path, content, st.st_mode & 0o7777 if exists else mode)
            result["written"].append(path)

        for c in change.get("chmods", []):
            old = os.stat(c["path"]).st_mode & 0o7777
            progress("chmod %s %s" % (c["mode"], c["path"]))
            os.chmod(c["path"], int(c["mode"], 8))
            undo.append(lambda p=c["path"], o=old: os.chmod(p, o))

        for p in change.get("unlinks", []):
            target = os.readlink(p)
            progress("Removing mask " + p)
            os.unlink(p)
            undo.append(lambda p=p, t=target: os.symlink(t, p))

        # the real tree, right before the reload: no worse than before, and what the review acknowledged,
        # against the manager as it is now
        progress("Checking the result with the quadlet generator")
        sc_after = full_scan(menv)
        info.add_dropins(sc_after)
        gen_after = real_generation(menv, sc_after)
        live = live_norm(live_generation(menv, sc), sc)
        cmp = compare_generations(gen_before, gen_after, info, live, sc["roots"], qdir, sc_after, scan_notes(sc))
        problems = cmp["errors"] + check_expectations(expect, gen_after["services"], sc_after, info, sc["roots"], qdir)
        if problems:
            raise Failure("The quadlet generator doesn't accept the result on this host: " + "; ".join(
                ("%s: %s" % (p["file"], p["message"])) if p.get("file") else p["message"] for p in problems[:5]))
        check_ack(cmp, change)

        progress("Reloading systemd")
        state["reload"] = True
        must(["systemctl", "--user", "daemon-reload"], "systemctl --user daemon-reload")
    except Exception as e:
        ack = change.get("ack") or {}
        allowed = own | set(ack.get("unloads") or []) | set(ack.get("switches") or [])
        raise Failure(*recover_apply(e, undo, was_active | set(stopped),
                                     reload=(lambda: reload_unacked(menv, allowed)) if state["reload"] else None))

    # The change is in place; from here on failures are reported, not undone
    try:
        restart = change.get("restart", [])
        if restart:
            progress("Restarting " + ", ".join(restart))
            systemctl("restart", restart)
            result["restarted"] = restart
        start = change.get("start", [])
        if start:
            progress("Starting " + ", ".join(start))
            systemctl("start", start)
            result["started"] = start
    except Failure as e:
        result["restartError"] = {"message": str(e), "detail": e.detail}
    return result


def must(argv, what, timeout=300):
    rc, out, err = run(argv, timeout=timeout)
    if rc != 0:
        raise Failure("%s failed" % what, (err or out).strip() or None)
    return out


def recover_apply(e, undo, was_active, reload=None):
    """Undo every step, reload when the change's own reload ran (reload: a callable that says what a reload
    now would unload or switch beyond what was acknowledged; it is skipped when that isn't nothing), start
    what was active before, and say exactly how far that got. Before the change's reload, systemd never saw
    the files: putting them back is enough, and a reload would only load what nobody acknowledged (F4).
    Returns (message, detail) for the Failure."""
    message = str(e) if isinstance(e, Failure) else "%s: %s" % (type(e).__name__, e)
    detail = getattr(e, "detail", None)
    undo_errors = []
    for fn in reversed(undo):
        try:
            fn()
        except Exception as ue:  # keep undoing the rest
            undo_errors.append(str(ue))
    reload_error, not_reloaded = None, None
    if reload is not None:
        extra, why = reload()
        if extra or why:
            not_reloaded = ("a reload would also unload or switch %s, which the review didn't acknowledge" %
                            ", ".join(extra)) if extra else "what a reload would do can't be told (%s)" % why
        else:
            try:
                must(["systemctl", "--user", "daemon-reload"], "systemctl --user daemon-reload", timeout=120)
            except Failure as re_:
                reload_error = "%s%s" % (re_, ": " + re_.detail if re_.detail else "")
    not_started, start_error = [], None
    if was_active:
        missing = sorted(was_active - active_now(was_active))
        if missing:
            rc, _, err = run(["systemctl", "--user", "start", "--"] + missing, timeout=900)
            if rc != 0:
                start_error = err.strip()
        not_started = sorted(was_active - active_now(was_active))
    message = message.rstrip(".")
    notes = []
    if undo_errors:
        notes.append("Undoing failed: " + "; ".join(undo_errors))
    if not_reloaded:
        notes.append("systemd was not reloaded because " + not_reloaded +
                     "; check them, then run systemctl --user daemon-reload")
    if reload_error:
        notes.append("Reloading systemd afterwards failed: " + reload_error)
    if not_started:
        notes.append("%s did not start again%s" % (", ".join(not_started), ": " + start_error if start_error else ""))
    if not notes:
        return "%s. Everything was put back as it was." % message, detail
    if undo_errors:
        return "%s. Undoing failed: %s" % (message, "; ".join(undo_errors)), \
            ((detail + "\n") if detail else "") + "\n".join(notes)
    return "%s. The files were put back; %s" % (message, "; ".join(notes)), detail


# ---------- clean-up of unmanaged podman objects ----------

def podman_lines(argv):
    rc, out, err = run(argv, timeout=60)
    if rc != 0:
        raise Failure("%s failed" % " ".join(argv[:3]), err.strip())
    return [l.strip() for l in out.splitlines() if l.strip()]


def cleanup_blocker(item, refs):
    """Why this object must not be removed, checked against the host as it is now; None if it may go."""
    kind = item["kind"]
    if kind == "container":
        unit = podman_lines(["podman", "container", "inspect", "--format",
                             '{{index .Config.Labels "PODMAN_SYSTEMD_UNIT"}}', "--", item["name"]])
        if unit and unit[0] not in ("", "<no value>"):
            return "it belongs to %s" % unit[0]
        return None
    cls = {"volume": "volumes", "network": "networks", "image": "images"}.get(kind)
    if not cls:
        return "unknown kind %r" % kind
    if kind in ("volume", "image") and refs["kube"]:
        return "Kube units are present (%s). Their YAML isn't inspected, so removing %ss can't be proven " \
               "safe." % (", ".join(refs["kube"]), kind)
    if not refs["complete"][cls]:
        return "not every quadlet file could be checked: %s" % "; ".join(refs["problems"][cls][:3])
    if kind in ("volume", "network"):
        name = item["name"]
        users = refs[cls].get(name)
        if users:
            return "quadlet %s %s it" % (", ".join(users), "uses" if len(users) == 1 else "use")
        pat = [w for p, w in refs["patterns"][cls] if re.match(p, name)]
        if pat:
            return "%s may use it (a name with a specifier that can't be resolved here)" % ", ".join(sorted(set(pat)))
        ctrs = podman_lines(["podman", "ps", "-a", "--filter", "%s=%s" % (kind, name), "--format", "{{.Names}}"])
        if ctrs:
            return "container %s %s it" % (", ".join(ctrs), "uses" if len(ctrs) == 1 else "use")
        return None
    names = list(item.get("names") or [])
    users = [r for n in names for r in refs["images"].get(normalize_image(n), [])]
    if users:
        return "quadlet %s %s it" % (", ".join(sorted(set(users))), "uses" if len(set(users)) == 1 else "use")
    return None


def op_cleanup(req):
    items = req.get("items") or []
    for it in items:
        names = [it.get("name")] + list(it.get("names") or [])
        if it.get("kind") not in ("container", "volume", "network", "image") or \
                not all(isinstance(n, str) and n and not n.startswith("-") for n in names if n is not None):
            raise Failure("Invalid clean-up item %r" % it)
        if it.get("key") is not None and not isinstance(it.get("key"), str):
            raise Failure("Invalid clean-up item %r" % it)
    # One removal per object: the same one twice in a batch (podman listed it twice) would fail the second
    # time with "not known". Every key it came with is reported with the one result.
    unique, keys_of = [], {}
    for it in items:
        ident = (it["kind"], it["name"], tuple(it.get("names") or ()))
        if ident not in keys_of:
            keys_of[ident] = []
            unique.append(it)
        if it.get("key") is not None and it["key"] not in keys_of[ident]:
            keys_of[ident].append(it["key"])
    items = unique
    with host_lock("removing unmanaged podman objects"):
        menv = manager_env()
        sc = full_scan(menv)
        try:
            generation = real_generation(menv, sc)
        except Failure:
            generation = None  # every class incomplete: only containers can go
        refs = quadlet_references(sc, generation, quadlet_dir(menv))
        removed, removed_keys, failed = [], [], []
        for it in items:
            label = "%s %s" % (it["kind"], it.get("label") or it["name"])
            progress("Removing " + label)
            try:
                why = cleanup_blocker(it, refs)
            except Failure as e:
                why = "%s%s" % (e, ": " + e.detail if e.detail else "")
            if why:
                failed.append({"label": label, "message": "Not removed: " + why})
                continue
            # never --force for volumes, networks and images: podman's own "in use" refusal is the last check
            if it["kind"] == "container":
                argv = ["podman", "rm"] + (["--force", "--time", "10"] if it.get("force") else []) + ["--", it["name"]]
            elif it["kind"] == "volume":
                argv = ["podman", "volume", "rm", "--", it["name"]]
            elif it["kind"] == "network":
                argv = ["podman", "network", "rm", "--", it["name"]]
            else:
                argv = ["podman", "image", "rm", "--"] + (list(it.get("names") or []) or [it["name"]])
            rc, _, err = run(argv, timeout=300)
            if rc != 0:
                failed.append({"label": label, "message": err.strip() or "%s failed" % " ".join(argv[:3])})
            else:
                removed.append(label)
                removed_keys += keys_of[(it["kind"], it["name"], tuple(it.get("names") or ()))]
        return {"removed": removed, "removedKeys": removed_keys, "failed": failed, "notes": refs["notes"]}


def main():
    try:
        req = json.loads(sys.stdin.read() or "{}")
        op = req.get("op")
        if op == "validate":
            emit({"result": op_validate(req["change"])})
        elif op == "apply":
            emit({"result": op_apply(req["change"])})
        elif op == "cleanup":
            emit({"result": op_cleanup(req)})
        else:
            raise Failure("Unknown request %r" % op)
    except Failure as e:
        emit({"error": str(e), "detail": e.detail})
    except Exception as e:  # report instead of a traceback on stderr
        emit({"error": "%s: %s" % (type(e).__name__, e), "detail": None})


# update.py is run as one script with this file in front of it (AS_LIBRARY = True), to reuse op_apply
if __name__ == "__main__" and not globals().get("AS_LIBRARY"):
    main()
