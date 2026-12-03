# cockpit-quadlets: how podman's quadlet generator sees the unit files. Python 3.6+ stdlib only.
# Not a script on its own: it is put in front of refs.py, then helper.py, edit.py or edit.py + update.py, so
# the inventory, validation, clean-up and updates all read the tree the same way, and the same way podman does.
#
# Ported from podman 5.8.2 (pkg/systemd/quadlet/unitdirs.go, cmd/quadlet/main.go, pkg/systemd/parser/
# unitfile.go) and checked against the real generator (test/unit/test_quadlet.py):
#   - search_dirs(): the four rootless roots, each walked depth-first in byte order, symlinks resolved,
#     "*.d" directories skipped, numeric children of /etc/containers/systemd/users skipped
#   - scan(): unit files claim their name in search order; a file that fails to load claims nothing and
#     drops every unit of its directory (whose good files still claim their names); drop-ins by
#     specificity, then search order, first file name wins, merged in name order
#   - resolve values: the merged raw sequence; lists reset by an empty value, scalars are the last value
#   - parse_generator(): every stderr line classified; exit 1 must be explained by a file
# TypeScript never re-derives any of this: it reads the result from helper.py.

import errno as _errno
import hashlib
import json as _json
import os
import re
import subprocess

QUADLET_EXTS = ("container", "pod", "network", "volume", "kube", "image", "build", "artifact")
SECTION_FOR = {"container": "Container", "pod": "Pod", "network": "Network", "volume": "Volume",
               "kube": "Kube", "image": "Image", "build": "Build", "artifact": "Artifact"}
# Suffix systemd appends to the generated service name, per podman-systemd.unit(5).
SERVICE_SUFFIX = {"container": "", "kube": "", "pod": "-pod", "network": "-network",
                  "volume": "-volume", "image": "-image", "build": "-build", "artifact": "-artifact"}
GENERATORS = ("/usr/lib/systemd/user-generators/podman-user-generator",
              "/usr/libexec/podman/quadlet")
ADMIN_USERS_DIR = "/etc/containers/systemd/users"
MAX_FILE = 4 * 1024 * 1024
DEVNULL = "/dev/null"


class Failure(Exception):
    def __init__(self, message, detail=None):
        Exception.__init__(self, message)
        self.detail = detail


def _qrun(argv, timeout=60, env=None, input_text=None):
    try:
        p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                           timeout=timeout, env=env, input=input_text)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, "", str(e)


def unit_ext(name):
    """podman's filepath.Ext(name) restricted to unit types: 'container' for a.b.container, else None"""
    i = name.rfind(".")
    if i < 0:
        return None
    ext = name[i + 1:]
    return ext if ext in QUADLET_EXTS else None


def _byte_sorted(names):
    return sorted(names, key=lambda n: os.fsencode(n))


# ---------- roots ----------

def _unescape_env(v):
    """systemctl show-environment prints values with special characters as $'...' (C escapes)."""
    if v.startswith("$'") and v.endswith("'"):
        body = v[2:-1]
        out, i = [], 0
        simple = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", "'": "'", '"': '"', "a": "\a", "b": "\b",
                  "e": "\x1b", "f": "\f", "v": "\v"}
        while i < len(body):
            c = body[i]
            if c == "\\" and i + 1 < len(body):
                n = body[i + 1]
                if n in simple:
                    out.append(simple[n])
                    i += 2
                    continue
                if n == "x" and re.match(r"[0-9a-fA-F]{2}", body[i + 2:i + 4]):
                    out.append(chr(int(body[i + 2:i + 4], 16)))
                    i += 4
                    continue
                if re.match(r"[0-7]{3}", body[i + 1:i + 4]):
                    out.append(chr(int(body[i + 1:i + 4], 8)))
                    i += 4
                    continue
            out.append(c)
            i += 1
        return "".join(out)
    return v


def manager_env():
    """The user manager's environment: the generator runs with it, so it decides the search roots.
    Raises Failure when it can't be read; mutations must not guess it from Cockpit's own environment."""
    rc, out, err = _qrun(["systemctl", "--user", "show-environment"], timeout=30)
    if rc != 0:
        raise Failure("Could not read the systemd user manager's environment (systemctl --user "
                      "show-environment failed)", err.strip() or None)
    env = {}
    for line in out.splitlines():
        k, sep, v = line.partition("=")
        if sep and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k):
            env[k] = _unescape_env(v)
    return env


def quadlet_roots(env):
    """[{path, users}] in podman's order (getRootlessDirs), or QUADLET_UNIT_DIRS when the manager sets it."""
    if env.get("QUADLET_UNIT_DIRS"):
        out = []
        for p in env["QUADLET_UNIT_DIRS"].split(":"):
            if not os.path.isabs(p):
                break  # podman stops at the first relative entry
            out.append({"path": os.path.normpath(p), "users": False})
        return out
    home = env.get("HOME") or os.path.expanduser("~")
    roots = []
    if env.get("XDG_RUNTIME_DIR"):
        roots.append({"path": os.path.join(env["XDG_RUNTIME_DIR"], "containers", "systemd"), "users": False})
    cfg = env.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    roots.append({"path": os.path.join(cfg, "containers", "systemd"), "users": False})
    roots.append({"path": ADMIN_USERS_DIR, "users": True})
    roots.append({"path": os.path.join(ADMIN_USERS_DIR, str(os.getuid())), "users": False})
    return roots


def generator_env(menv):
    """Environment for running the generator on the real tree: the manager's, never Cockpit's
    QUADLET_UNIT_DIRS."""
    env = dict(os.environ)
    env.pop("QUADLET_UNIT_DIRS", None)
    for k in ("HOME", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "QUADLET_UNIT_DIRS", "PATH", "USER"):
        if menv.get(k):
            env[k] = menv[k]
    return env


# ---------- search directories ----------

def search_dirs(roots):
    """Port of AppendSubPaths: [{dir (resolved), root, rel (logical, from the root), listable, names}] in
    search order, and [{dir, root, rel, errno, uid, mode}] for directories that couldn't be listed."""
    visited, dirs, errors = set(), [], []

    def visit(path, ridx, rel, numeric_filter):
        resolved = os.path.realpath(path)
        try:
            st = os.stat(resolved)
        except OSError as e:
            if e.errno not in (_errno.ENOENT, _errno.ENOTDIR):
                name = os.path.basename(path)
                if rel and not (unit_ext(name) or name.endswith(".d") or
                                (name.endswith(".disabled") and unit_ext(name[:-len(".disabled")]))):
                    # L7: a looping or unreadable link among app data. podman (the same user) can't resolve it
                    # either, so nothing in it is in use: a note, and no drop-in lookups through it
                    errors.append({"dir": path, "root": ridx, "rel": rel, "errno": e.errno, "uid": None,
                                   "mode": None, "message": os.strerror(e.errno), "note": True})
                    return
                # podman keeps an unresolvable path in its list (drop-in lookups through it fail too)
                errors.append({"dir": path, "root": ridx, "rel": rel, "errno": e.errno, "uid": None, "mode": None,
                               "message": os.strerror(e.errno)})
                if path not in visited:
                    visited.add(path)
                    dirs.append({"dir": path, "root": ridx, "rel": rel, "listable": False, "names": []})
            return
        if resolved in visited:
            return
        if os.path.basename(resolved).endswith(".d") and rel:
            return
        if numeric_filter and rel and "/" not in rel and rel.isdigit():
            return
        if not os.path.isdir(resolved):
            return
        visited.add(resolved)
        entry = {"dir": resolved, "root": ridx, "rel": rel, "listable": True, "names": []}
        dirs.append(entry)
        try:
            names = _byte_sorted(os.listdir(resolved))
        except OSError as e:
            entry["listable"] = False
            errors.append({"dir": resolved, "root": ridx, "rel": rel, "errno": e.errno, "uid": st.st_uid,
                           "mode": st.st_mode & 0o7777, "message": os.strerror(e.errno)})
            return
        entry["names"] = names
        for n in names:
            visit(os.path.join(resolved, n), ridx, os.path.join(rel, n) if rel else n, numeric_filter)

    for i, r in enumerate(roots):
        visit(r["path"], i, "", r.get("users", False))
    return dirs, errors


# ---------- unit file syntax (pkg/systemd/parser) ----------

class ParseError(Exception):
    pass


def _is_comment(line):
    return not line or line[0] in "#;"


def _is_group(line):
    if not line or line[0] != "[":
        return False
    end = line.find("]")
    return end > 0 and line[end + 1:].strip(" \t") == ""


def _is_kv(line):
    p = line.find("=")
    return p > 0


def parse_unit_text(text):
    """[(section, key, value, line_no, continued)] with podman's rules; raises ParseError with podman's
    message. A continued value drops the backslash and joins the next non-blank, non-comment line with its
    leading whitespace removed, as podman does (systemd adds a space; podman doesn't)."""
    lines = text.split("\n")
    out, section, i = [], None, 0
    while i < len(lines):
        line = lines[i].strip()
        start = i
        if _is_comment(line):
            i += 1
            continue
        continued = False
        if _is_kv(line):
            value_parts = [line]
            while value_parts[-1].rstrip().endswith("\\") and i + 1 < len(lines):
                nxt = lines[i + 1]
                i += 1
                if _is_comment(nxt.strip()):
                    continue
                value_parts[-1] = value_parts[-1].rstrip()[:-1]
                value_parts.append(nxt.lstrip())
                continued = True
            line = "".join(value_parts).strip()
        if _is_group(line):
            section = line[1:line.find("]")]
        elif _is_kv(line):
            if section is None:
                raise ParseError("key file does not start with a group")
            k, v = line.split("=", 1)
            out.append((section, k.strip(), v.strip(), start + 1, continued))
        else:
            raise ParseError("file contains line %d: “%s” which is not a key-value pair, group, or "
                             "comment" % (start + 1, line))
        i += 1
    return out


def read_unit_file(path):
    """(text, problem): the text of a unit or drop-in file as podman reads it (a /dev/null link is empty),
    or a problem string."""
    try:
        if os.path.islink(path) and os.path.realpath(path) == DEVNULL:
            return "", None
        st = os.stat(path)
        if os.path.isdir(path):
            return None, "read %s: is a directory" % path
        if st.st_size > MAX_FILE:
            return None, "larger than %d MiB" % (MAX_FILE // (1024 * 1024))
        with open(path, "rb") as f:
            data = f.read(MAX_FILE + 1)
    except OSError as e:
        return None, os.strerror(e.errno) if e.errno else str(e)
    return data.decode("utf-8", "surrogateescape"), None


def tolerant_entries(text, origin):
    """Best-effort entries of a file podman can't parse (references must still see what it names)."""
    out, section = [], None
    for n, raw in enumerate(text.split("\n")):
        line = raw.strip()
        if _is_comment(line):
            continue
        if line.startswith("["):
            section = line[1:].split("]", 1)[0]
        elif "=" in line:
            k, v = line.split("=", 1)
            out.append({"section": section, "key": k.strip(), "value": v.strip().rstrip("\\").strip(),
                        "origin": origin, "line": n + 1, "continued": False})
    return out


def strip_quotes(v):
    """Lookup() strips one pair of matched surrounding double quotes; LookupAll() doesn't."""
    if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
        return v[1:-1]
    return v


def effective(entries, section, key, scalar=False):
    """entries: dicts with section, key, value. A list resets on an empty value; a scalar is the last
    value ('' when the last assignment is empty, None when there is none)."""
    vals = [e["value"] for e in entries if e["section"] == section and e["key"] == key]
    if scalar:
        return strip_quotes(vals[-1]) if vals else None
    out = []
    for v in vals:
        if v == "":
            out = []
        else:
            out.append(v)
    return out


def effective_entries(entries, section, key):
    """The entries (with origin) a list key ends up with."""
    out = []
    for e in entries:
        if e["section"] == section and e["key"] == key:
            if e["value"] == "":
                out = []
            else:
                out.append(e)
    return out


def last_entry(entries, section, key):
    vals = [e for e in entries if e["section"] == section and e["key"] == key]
    return vals[-1] if vals else None


# ---------- drop-ins ----------

def dropin_dir_names(name):
    """podman's GetUnitDropinPaths, most specific first: x.container.d, tmpl@.container.d (instances),
    foo-bar-.container.d, foo-.container.d (dash prefixes, longest first), container.d."""
    ext = unit_ext(name)
    if not ext:
        return []
    stem = name[:-(len(ext) + 1)]
    out = [name + ".d"]
    base = stem
    if "@" in stem:
        tmpl, _, inst = stem.partition("@")
        if inst:
            out.append("%s@.%s.d" % (tmpl, ext))
        base = tmpl
    parts = base.split("-")
    for n in range(len(parts) - 1, 0, -1):
        out.append("-".join(parts[:n]) + "-.%s.d" % ext)
    out.append(ext + ".d")
    seen, res = set(), []
    for d in out:
        if d not in seen:
            seen.add(d)
            res.append(d)
    return res


# ---------- specifiers and sources ----------

WILDCARD = "\0*\0"


def expand_specifiers(value, ctx):
    """systemd specifiers as the service would see them. Specifiers that need the host (%H, %m, ...) or a
    name we don't have become WILDCARD, so the result is a pattern. Returns (text, exact)."""
    out, i, exact = [], 0, True
    name = ctx.get("service")  # x.service, tmpl@inst.service
    if name and name.endswith("@.service"):
        name = name[:-len(".service")] + WILDCARD + ".service"
    prefix = inst = None
    if name:
        unit = name[:-len(".service")] if name.endswith(".service") else name
        prefix, _, inst = unit.partition("@")
    home = ctx.get("home") or os.path.expanduser("~")
    xdg_state = ctx.get("XDG_STATE_HOME") or os.path.join(home, ".local", "state")
    table = {
        "%": "%",
        "h": home,
        "u": ctx.get("user"),
        "U": str(ctx["uid"]) if ctx.get("uid") is not None else None,
        "g": ctx.get("group"),
        "G": str(ctx["gid"]) if ctx.get("gid") is not None else None,
        "t": ctx.get("runtime"),
        "S": xdg_state,
        "C": ctx.get("XDG_CACHE_HOME") or os.path.join(home, ".cache"),
        "E": ctx.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"),
        "L": os.path.join(xdg_state, "log"),
        "T": "/tmp",
        "V": "/var/tmp",
        "n": name,
        "N": name[:-len(".service")] if name and name.endswith(".service") else name,
        "p": prefix,
        "P": prefix,
        "i": inst if name else None,
        "I": inst if name else None,
        "j": prefix.split("-")[-1] if prefix else None,
        "J": prefix.split("-")[-1] if prefix else None,
    }
    while i < len(value):
        c = value[i]
        if c == "%" and i + 1 < len(value):
            s = value[i + 1]
            rep = table.get(s)
            if rep is None:
                out.append(WILDCARD)
                exact = False
            else:
                out.append(rep)
                if WILDCARD in rep:
                    exact = False
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out), exact


def _pattern_re(text):
    return "^" + ".*".join(re.escape(p) for p in text.split(WILDCARD)) + "$"


def _csv_fields(value):
    """Mount= is CSV (podman uses encoding/csv): fields may be double-quoted."""
    out, cur, q, i = [], [], False, 0
    while i < len(value):
        c = value[i]
        if q:
            if c == '"':
                if i + 1 < len(value) and value[i + 1] == '"':
                    cur.append('"')
                    i += 1
                else:
                    q = False
            else:
                cur.append(c)
        elif c == '"':
            q = True
        elif c == ",":
            out.append("".join(cur))
            cur = []
        else:
            cur.append(c)
        i += 1
    out.append("".join(cur))
    return out


def classify_source(key, raw, ctx):
    """What a Volume= or Mount= value mounts. Returns {kind: bind|named|volume-unit|anonymous|image|
    invalid|other, path|name|pattern, spelling: absolute|%h|relative|specifier, start, end (of the source
    inside raw), target, options, readOnly}."""
    res = {"key": key, "raw": raw, "kind": "invalid", "path": None, "name": None, "pattern": None,
           "spelling": None, "start": 0, "end": 0, "target": None, "options": [], "readOnly": False}
    unit_dir = ctx["unitDir"]
    if key == "Volume":
        parts = raw.split(":", 2)
        src = parts[0]
        res["end"] = len(src)
        if len(parts) == 1 or src == "":
            res["kind"] = "anonymous"
            res["target"] = parts[-1]
            return res
        res["target"] = parts[1]
        res["options"] = parts[2].split(",") if len(parts) > 2 else []
        res["readOnly"] = "ro" in res["options"]
        return _classify(res, src, "volume", ctx, unit_dir)
    if key == "Mount":
        fields = _csv_fields(raw)
        kv, pos = {}, 0
        src_span = None
        for f in fields:
            k, sep, v = f.partition("=")
            k = k.strip().lower()
            if k in ("source", "src") and sep:
                idx = raw.find(f, pos)
                if idx >= 0 and raw[idx:idx + len(f)] == f and '"' not in f:
                    src_span = (idx + len(k) + 1, idx + len(f))
                kv["source"] = v
            elif sep:
                kv[k] = v
            else:
                kv[k] = ""
            pos = raw.find(f, pos) + len(f) if raw.find(f, pos) >= 0 else pos
        typ = kv.get("type", "volume")
        res["target"] = kv.get("destination") or kv.get("dst") or kv.get("target")
        res["readOnly"] = kv.get("readonly", kv.get("ro")) in ("", "true") and \
            ("readonly" in kv or "ro" in kv)
        if kv.get("relabel") == "private":
            res["options"].append("Z")
        elif kv.get("relabel") == "shared":
            res["options"].append("z")
        if res["readOnly"]:
            res["options"].append("ro")
        src = kv.get("source")
        if src_span:
            res["start"], res["end"] = src_span
        else:
            res["start"] = res["end"] = -1  # quoted: not rewritable in place
        if typ in ("image", "artifact"):
            res["kind"] = "image"
            res["name"] = src
            return res
        if typ not in ("bind", "glob", "volume"):
            res["kind"] = "other"
            return res
        if not src:
            res["kind"] = "anonymous" if typ == "volume" else "invalid"
            return res
        return _classify(res, src, typ, ctx, unit_dir)
    res["kind"] = "other"
    return res


def _classify(res, src, typ, ctx, unit_dir):
    if src.startswith("."):
        if typ == "volume" and res["key"] == "Mount":
            res["kind"] = "invalid"
            return res
        res["kind"] = "bind"
        res["path"] = os.path.normpath(os.path.join(unit_dir, src))
        res["spelling"] = "relative"
        if typ == "glob":
            res["pattern"] = _pattern_re(res["path"]).replace(r"\*", ".*")
        return res
    if src.startswith("/"):
        res["kind"] = "bind"
        res["path"] = os.path.normpath(src)
        res["spelling"] = "absolute"
        if typ == "glob":
            res["pattern"] = _pattern_re(res["path"]).replace(r"\*", ".*")
        return res
    if src.endswith(".volume") and typ == "volume":
        res["kind"] = "volume-unit"
        res["name"] = ctx.get("volumeNames", {}).get(os.path.basename(src)) or \
            "systemd-" + os.path.basename(src)[:-len(".volume")]
        res["unit"] = src
        return res
    text, exact = expand_specifiers(src, ctx)
    if text.startswith("/") or text.startswith(WILDCARD + "/") or (not exact and text.startswith(WILDCARD)
                                                                    and "/" in text):
        if typ == "volume" and res["key"] == "Mount":
            res["kind"] = "invalid"
            return res
        res["kind"] = "bind"
        res["spelling"] = "%h" if src.startswith("%h/") or src == "%h" else "specifier"
        if exact:
            res["path"] = os.path.normpath(text)
        else:
            res["pattern"] = _pattern_re(os.path.normpath(text.replace(WILDCARD, "\x01"))).replace("\x01", ".*")
        return res
    if typ in ("bind", "glob"):
        res["kind"] = "invalid"  # a bind source must be a path
        return res
    if "/" in text or text.startswith("~"):
        res["kind"] = "invalid"
        return res
    res["kind"] = "named"
    res["spelling"] = "specifier" if "%" in src else None
    if exact:
        res["name"] = text
    else:
        res["pattern"] = _pattern_re(text)
    return res


# ---------- the scan ----------

def _owner_note(err):
    return err.get("uid") is not None and err["uid"] != os.getuid() and err["errno"] in (_errno.EACCES,
                                                                                         _errno.EPERM)


def scan(roots, ctx_base=None):
    """Everything the generator would read, plus disabled units and drop-ins that apply to nothing.
    Returns a dict, see the keys below. Never raises for file problems: they are recorded."""
    dirs, dir_errors = search_dirs(roots)
    res = {"roots": roots, "dirs": dirs, "dirErrors": dir_errors, "units": [], "byPath": {}, "winners": {},
           "loadErrors": [], "dropinFiles": {}, "dropinDirs": [], "problems": [], "notes": []}
    claimed = {}
    for d in dirs:
        failed_here, here = [], []
        for name in d["names"]:
            ext = unit_ext(name)
            path = os.path.join(d["dir"], name)
            logical = os.path.join(roots[d["root"]]["path"], d["rel"], name) if d["rel"] else \
                os.path.join(roots[d["root"]]["path"], name)
            if name.endswith(".disabled") and unit_ext(name[:-len(".disabled")]):
                u = _new_unit(name[:-len(".disabled")], path, logical, d, "disabled")
                text, problem = read_unit_file(path)
                _load(u, text, problem)
                if problem:
                    res["problems"].append({"what": "unreadable", "path": logical, "message": problem})
                res["units"].append(u)
                continue
            if not ext:
                continue
            u = _new_unit(name, path, logical, d, "enabled")
            if name in claimed:
                u["state"] = "shadowed"
                u["shadowedBy"] = claimed[name]["path"]
            text, problem = read_unit_file(path)
            _load(u, text, problem)
            if problem:  # contents unknown: whatever it refers to is unknown too
                res["problems"].append({"what": "unreadable", "path": logical, "message": problem})
            if u["state"] == "enabled":
                if u["loadError"]:
                    u["state"] = "error"
                    failed_here.append(u)
                    res["loadErrors"].append({"path": u["path"], "logical": logical, "message": u["loadError"]})
                else:
                    claimed[name] = u
                    here.append(u)
            res["units"].append(u)
        if failed_here:
            for u in here:
                u["state"] = "dropped"
                u["skippedBecause"] = [f["logical"] for f in failed_here]
        # drop-in directories: skipped by the walk, read per unit below; also listed for references
        for name in d["names"]:
            if name.endswith(".d") and os.path.isdir(os.path.join(d["dir"], name)):
                res["dropinDirs"].append({"dir": os.path.join(d["dir"], name), "name": name, "root": d["root"],
                                          "rel": os.path.join(d["rel"], name) if d["rel"] else name})
    for u in res["units"]:
        res["byPath"][u["path"]] = u
        if u["state"] in ("enabled", "dropped"):
            res["winners"][u["name"]] = u
    # Shadowed copies of a name claimed in a dropped directory: the generator runs neither
    _resolve_dropins(res, set(e["dir"] for e in dir_errors if _owner_note(e)))
    _resolve_values(res, ctx_base or base_context())
    for e in dir_errors:
        if e.get("note"):
            res["notes"].append({"what": "unresolvable", "dir": e["dir"], "uid": None,
                                 "message": "%s can't be resolved (%s); it isn't a quadlet file, and podman can't "
                                            "resolve it either" % (e["dir"], e["message"])})
        elif _owner_note(e):
            res["notes"].append({"what": "foreign-dir", "dir": e["dir"], "uid": e["uid"],
                                 "message": "%s (owned by uid %d) can't be read" % (e["dir"], e["uid"])})
        else:
            res["problems"].append({"what": "unreadable-dir", "path": e["dir"], "message": e["message"]})
    return res


def _new_unit(name, path, logical, d, state):
    ext = unit_ext(name)
    return {"name": name, "path": path, "logical": logical, "dir": d["dir"], "root": d["root"],
            "rel": os.path.join(d["rel"], name) if d["rel"] else name,
            "ext": ext, "stem": name[:-(len(ext) + 1)], "state": state,
            "masked": os.path.islink(path) and os.path.realpath(path) == DEVNULL,
            "loadError": None, "readProblem": False, "shadowedBy": None, "skippedBecause": [],
            "own": [], "entries": [], "dropins": [], "dropinErrors": [], "dropinDirErrors": []}


def _load(u, text, problem):
    if problem:
        u["loadError"] = problem
        u["readProblem"] = True
        return
    try:
        rows = parse_unit_text(text)
    except ParseError as e:
        u["loadError"] = str(e)
        u["tolerant"] = tolerant_entries(text, u["path"])
        return
    u["own"] = [{"section": s, "key": k, "value": v, "origin": u["path"], "line": n, "continued": c}
                for s, k, v, n, c in rows]


_listing_cache = {}
_entries_cache = {}


def _entries(d):
    """The names in d, or None if it can't be listed. A drop-in directory is looked up in a search
    directory only when the name is there: a tree with app data has thousands of directories, and trying
    every drop-in name of every unit in each of them cost seconds (one real host: 384,000 listdir calls)."""
    if d not in _entries_cache:
        try:
            _entries_cache[d] = frozenset(os.listdir(d))
        except OSError:
            _entries_cache[d] = None
    return _entries_cache[d]


def _list_conf(d):
    if d not in _listing_cache:
        try:
            _listing_cache[d] = (sorted(n for n in os.listdir(d) if n.endswith(".conf")), None)
        except OSError as e:
            _listing_cache[d] = ([], None if e.errno in (_errno.ENOENT, _errno.ENOTDIR) else
                                 (e.errno, os.strerror(e.errno)))
    return _listing_cache[d]


def _resolve_dropins(res, foreign=()):
    """foreign: search directories owned by another UID that can't be read (D2). Looking up a drop-in
    directory through one fails with EACCES for every unit; nothing the user or the user's generator could
    have put there is in use, so that is the directory's note, not a drop-in error of each unit."""
    _listing_cache.clear()
    _entries_cache.clear()
    dirs = res["dirs"]
    for u in res["units"]:
        chosen, order = {}, []
        for dname in dropin_dir_names(u["name"]):
            for d in dirs:
                present = _entries(d["dir"])
                if present is not None and dname not in present:
                    continue
                dd = os.path.join(d["dir"], dname)
                names, err = _list_conf(dd)
                if err and not (d["dir"] in foreign and err[0] in (_errno.EACCES, _errno.EPERM)):
                    u["dropinDirErrors"].append({"dir": dd, "message": err[1]})
                for n in names:
                    if n not in chosen:
                        chosen[n] = (dd, d["root"], os.path.join(d["rel"], dname) if d["rel"] else dname)
                        order.append(n)
        for n in sorted(chosen):
            dd, root, rel = chosen[n]
            p = os.path.join(dd, n)
            info = res["dropinFiles"].get(p)
            if info is None:
                text, problem = read_unit_file(p)
                info = {"path": p, "name": n, "dir": dd, "root": root, "rel": os.path.join(rel, n),
                        "masked": os.path.islink(p) and os.path.realpath(p) == DEVNULL,
                        "entries": [], "parseError": None, "appliesTo": []}
                if problem:
                    info["parseError"] = problem
                    res["problems"].append({"what": "unreadable", "path": p, "message": problem})
                else:
                    try:
                        info["entries"] = [{"section": s, "key": k, "value": v, "origin": p, "line": ln,
                                            "continued": c} for s, k, v, ln, c in parse_unit_text(text)]
                    except ParseError as e:
                        info["parseError"] = str(e)
                        info["tolerant"] = tolerant_entries(text, p)
                res["dropinFiles"][p] = info
            info["appliesTo"].append(u["path"])
            u["dropins"].append(p)
            if info["parseError"]:
                u["dropinErrors"].append({"path": p, "message": info["parseError"]})
    # every .conf in a drop-in directory, also those that apply to no unit (they still name volumes)
    for dd in res["dropinDirs"]:
        names, err = _list_conf(dd["dir"])
        for n in names:
            p = os.path.join(dd["dir"], n)
            if p in res["dropinFiles"]:
                continue
            text, problem = read_unit_file(p)
            info = {"path": p, "name": n, "dir": dd["dir"], "root": dd["root"], "rel": os.path.join(dd["rel"], n),
                    "masked": os.path.islink(p) and os.path.realpath(p) == DEVNULL, "entries": [],
                    "parseError": problem, "appliesTo": []}
            if problem:
                res["problems"].append({"what": "unreadable", "path": p, "message": problem})
            else:
                try:
                    info["entries"] = [{"section": s, "key": k, "value": v, "origin": p, "line": ln, "continued": c}
                                       for s, k, v, ln, c in parse_unit_text(text)]
                except ParseError as e:
                    info["parseError"] = str(e)
                    info["tolerant"] = tolerant_entries(text, p)
            res["dropinFiles"][p] = info
        if err:
            res["problems"].append({"what": "unreadable-dir", "path": dd["dir"], "message": err[1]})


def base_context(env=None):
    env = env or {}
    home = env.get("HOME") or os.path.expanduser("~")
    try:
        import pwd
        import grp
        user = pwd.getpwuid(os.getuid()).pw_name
        group = grp.getgrgid(os.getgid()).gr_name
    except (ImportError, KeyError):
        user = os.environ.get("USER") or os.path.basename(home)
        group = None
    return {"home": home, "uid": os.getuid(), "gid": os.getgid(), "user": user, "group": group,
            "runtime": env.get("XDG_RUNTIME_DIR") or os.environ.get("XDG_RUNTIME_DIR") or "/run/user/%d" % os.getuid(),
            "XDG_CONFIG_HOME": env.get("XDG_CONFIG_HOME"), "XDG_CACHE_HOME": env.get("XDG_CACHE_HOME"),
            "XDG_STATE_HOME": env.get("XDG_STATE_HOME")}


def service_name(u):
    sec = SECTION_FOR[u["ext"]]
    sn = effective(u["entries"], sec, "ServiceName", scalar=True) if u["ext"] in ("pod", "artifact") else None
    if sn:
        return sn if sn.endswith(".service") else sn + ".service"
    return u["stem"] + SERVICE_SUFFIX[u["ext"]] + ".service"


def _resolve_values(res, ctx_base):
    # .volume / .network units: the podman object names they create (VolumeName= / NetworkName=)
    vol_names, net_names = {}, {}
    for u in res["units"]:
        u["entries"] = list(u["own"])
        for p in u["dropins"]:
            info = res["dropinFiles"][p]
            if not info["parseError"]:
                u["entries"].extend(info["entries"])
    for u in res["units"]:
        u["service"] = service_name(u)

    def created(u, key):
        """VolumeName=/NetworkName= as the generated service sees it (%N is x-volume), or systemd-<stem>."""
        v = effective(u["entries"], SECTION_FOR[u["ext"]], key, True)
        if not v:
            return "systemd-" + u["stem"]
        text, exact = expand_specifiers(v, dict(ctx_base, unitDir=u["dir"], service=u["service"]))
        return text if exact else v
    for u in sorted(res["units"], key=lambda x: x["state"] != "enabled"):
        if u["ext"] == "volume":
            vol_names.setdefault(u["name"], created(u, "VolumeName"))
        elif u["ext"] == "network":
            net_names.setdefault(u["name"], created(u, "NetworkName"))
    res["volumeNames"], res["networkNames"] = vol_names, net_names
    for u in res["units"]:
        ctx = dict(ctx_base, unitDir=u["dir"], service=u["service"], volumeNames=vol_names)
        u["ctx"] = ctx
        u["mounts"] = unit_mounts(u["entries"], u["ext"], ctx)


def unit_mounts(entries, ext, ctx):
    sec = SECTION_FOR.get(ext)
    out = []
    if ext not in ("container", "pod", "build"):
        return out
    for key in ("Volume", "Mount"):
        if ext == "build" and key == "Mount":
            continue
        for e in effective_entries(entries, sec, key):
            m = classify_source(key, e["value"], ctx)
            m["origin"] = e["origin"]
            m["line"] = e["line"]
            m["continued"] = e["continued"]
            out.append(m)
    return out


def scan_problem_summary(res):
    return [p for p in res["problems"]]


# ---------- Kube units ----------
# The plugin never reads the files a .kube unit's Yaml= (or ConfigMap=) names: without a YAML parser it
# can't prove what they use. Wherever that could matter it fails closed instead (kube_refusal).

def kube_sources(sc):
    """Every .kube source the scan found, enabled, disabled (.kube.disabled), shadowed, masked or broken,
    in every root: [logical path]."""
    out = []
    for u in sc["units"]:
        if u["ext"] == "kube" and u["logical"] not in out:
            out.append(u["logical"])
    return sorted(out)


def kube_refusal(sc, thing, qdir=None):
    """None, or why <thing> is refused: the Kube units' YAML could use anything."""
    files = kube_sources(sc)
    if not files:
        return None
    shown = [os.path.relpath(f, qdir) if qdir and f.startswith(qdir + "/") else f for f in files]
    return "Kube units are present (%s). Their YAML isn't inspected, so %s can't be proven safe." % (
        ", ".join(shown), thing)


# ---------- generator output ----------

_PREFIX_RE = re.compile(r"^quadlet-generator\[\d+\]:\s*")
NOISE_RE = re.compile(r"^(Loading source|Starting quadlet|writing |Writing |Creating symlink|No files parsed|"
                      r"processing encountered some errors|Ignoring )")


def parse_generator(rc, stderr, what="the quadlet generator"):
    """Every stderr line classified. Returns {loadErrors: [(path, msg)], convertErrors: [(name, msg)],
    unreadable: [(dir, msg)], dropinDirErrors: [(dir, msg)], warnings: [msg], unknown: [msg]}.
    Raises Failure if it didn't get through the tree: exit status other than 0/1, or 1 without a line
    that names a file, or with lines we don't understand."""
    r = {"loadErrors": [], "convertErrors": [], "unreadable": [], "dropinDirErrors": [], "warnings": [],
         "unknown": []}
    for raw in stderr.splitlines():
        line = _PREFIX_RE.sub("", raw.strip())
        if not line:
            continue
        m = re.match(r'^error loading "([^"]+)", (.*)$', line)
        if m:
            r["loadErrors"].append((m.group(1), m.group(2)))
            continue
        m = re.match(r'^converting "([^"]+)": (.*)$', line)
        if m:
            r["convertErrors"].append((m.group(1), m.group(2)))
            continue
        if line.startswith("Warning:"):
            r["warnings"].append(line[len("Warning:"):].strip())
            continue
        m = re.match(r'^Error occurred (?:walking sub directories|resolving path) "([^"]+)"(?:: (.*))?$', line)
        if m:
            r["unreadable"].append((m.group(1), m.group(2) or ""))
            continue
        m = re.match(r'^error reading directory "([^"]+)", (.*)$', line)
        if m:
            d = m.group(1)
            (r["dropinDirErrors"] if d.endswith(".d") else r["unreadable"]).append((d, m.group(2)))
            continue
        m = re.match(r"^open (/[^:]+): (.*)$", line)
        if m:
            r["unreadable"].append((m.group(1), m.group(2)))
            continue
        if NOISE_RE.match(line):
            continue
        r["unknown"].append(line)
    attributed = r["loadErrors"] or r["convertErrors"] or r["unreadable"] or r["dropinDirErrors"]
    if rc == 0:
        r["warnings"] += r["unknown"]
        r["unknown"] = []
        return r
    if rc == 1 and attributed and not r["unknown"]:
        return r
    raise Failure("Validation could not run: %s failed (exit status %d%s)" % (
        what, rc, ", with output it doesn't explain" if rc == 1 else ""), stderr.strip() or None)


def find_generator():
    gen = next((g for g in GENERATORS if os.access(g, os.X_OK)), None)
    if not gen:
        raise Failure("The podman quadlet generator is not installed")
    return gen


def parse_dryrun_blocks(out):
    """stdout of --dryrun: ---name.service--- headers, each followed by the generated unit."""
    services = {}
    for m in re.finditer(r"^---(.+?)---\n(.*?)(?=^---.+?---$|\Z)", out, re.M | re.S):
        services[m.group(1)] = m.group(2)
    return services


def source_path(text):
    m = re.search(r"^SourcePath=(.*)$", text, re.M)
    return m.group(1).strip() if m else None


def xblock(text, ext):
    """The generator's [X-<Type>] copy of the merged source: [(key, value)] in order, resets included."""
    sec = "X-" + SECTION_FOR[ext]
    out, cur = [], None
    for line in text.split("\n"):
        t = line.strip()
        if t.startswith("[") and t.endswith("]"):
            cur = t[1:-1]
            continue
        if cur == sec and "=" in t and not t.startswith(("#", ";")):
            k, v = t.split("=", 1)
            out.append((k, v))
    return out


def generated_value(text, ext, key, scalar=True):
    entries = [{"section": "X", "key": k, "value": v} for k, v in xblock(text, ext)]
    return effective(entries, "X", key, scalar)


def exec_start_argv(text):
    m = re.search(r"^ExecStart=(.*)$", text, re.M)
    return _split_exec(m.group(1)) if m else []


def _split_exec(cmd):
    """systemd's word splitting for ExecStart= (double quotes, backslash escapes)."""
    out, cur, q, i, have = [], [], None, 0, False
    while i < len(cmd):
        c = cmd[i]
        if q:
            if c == "\\" and i + 1 < len(cmd):
                cur.append(cmd[i + 1])
                i += 2
                continue
            if c == q:
                q = None
            else:
                cur.append(c)
        elif c in "\"'":
            q, have = c, True
        elif c == "\\" and i + 1 < len(cmd):
            cur.append(cmd[i + 1])
            have = True
            i += 1
        elif c.isspace():
            if cur or have:
                out.append("".join(cur))
            cur, have = [], False
        else:
            cur.append(c)
        i += 1
    if cur or have:
        out.append("".join(cur))
    return out


def cross_check(u, text):
    """matched | mismatch | unverified: the generator's X-block against the resolver's merged entries."""
    if not text:
        return "unverified"
    sec = SECTION_FOR[u["ext"]]
    mine = [(e["key"], e["value"]) for e in u["entries"] if e["section"] == sec]
    return "matched" if xblock(text, u["ext"]) == mine else "mismatch"


def real_mapper(sc):
    """(path -> key, key -> display) for paths on the real tree. A key is 'r<root>:<logical rel>'."""
    prefixes = sorted(((d["dir"], d["root"], d["rel"]) for d in sc["dirs"]), key=lambda x: -len(x[0]))
    roots = sc["roots"]

    def to_key(path):
        path = os.path.normpath(path)
        for p, root, rel in prefixes:
            if path == p or path.startswith(p + "/"):
                rest = path[len(p) + 1:] if path != p else ""
                return "r%d:%s" % (root, "/".join(x for x in (rel, rest) if x))
        for i, r in enumerate(roots):
            if path == r["path"] or path.startswith(r["path"] + "/"):
                return "r%d:%s" % (i, path[len(r["path"]) + 1:])
        return None
    return to_key


def key_display(key, roots):
    if not key:
        return key
    m = re.match(r"^r(\d+):(.*)$", key)
    if not m or int(m.group(1)) >= len(roots):
        return key
    return os.path.join(roots[int(m.group(1))]["path"], m.group(2)) if m.group(2) else roots[int(m.group(1))]["path"]


def canonical_exec(line):
    """A generated ExecStart=/usr/bin/podman ... line with its options in a fixed order. podman 5.8.2's
    generator emits whole option groups (e.g. every --label before or after every --env) in an order that
    changes from run to run for the same tree (seen on the test VM). Each option is kept with its value and
    the pairs are sorted. Changes that only reorder the source (Environment= lines, Exec= arguments) still
    show: the generated [X-...] section, part of the same text, is the source's merged sequence verbatim."""
    key, sep, value = line.partition("=")
    argv = _split_exec(value)
    if not sep or len(argv) < 3 or os.path.basename(argv[0]) != "podman":
        return line
    rest, units, i = argv[2:], [], 0
    while i < len(rest):
        t = rest[i]
        if t.startswith("-") and "=" not in t and i + 1 < len(rest) and not rest[i + 1].startswith("-"):
            units.append(t + " " + rest[i + 1])
            i += 2
        else:
            units.append(t)
            i += 1
    return "%s=%s %s [%s]" % (key, argv[0], argv[1], " | ".join(sorted(units)))


def normalize_text(text, to_key_prefixes):
    """Generated unit text with tree paths replaced by root keys, the header comment and blank lines
    dropped and podman's option order made canonical (canonical_exec), so the real tree, a staged copy and
    the live generator output compare equal when they mean the same."""
    lines = [canonical_exec(l) if l.startswith("ExecStart=") else l for l in text.split("\n")
             if l.strip() and not l.startswith("#")]
    t = "\n".join(lines).strip() + "\n"
    return replace_tree_paths(t, dict(to_key_prefixes))


_PATH_RUN = re.compile(r'/[^\s":]*')


def replace_tree_paths(text, table):
    """Each tree path in text ({dir: key}) becomes <key>: at every "/", the longest dir in table that ends
    at a "/", whitespace, '"', ":" or the end. Dict lookups, not a regex per dir: a tree with app data in it
    has thousands of dirs (one real host: one re.sub per dir per unit took over 170 s per inventory)."""
    if not table:
        return text

    def run(m):
        s, out, i = m.group(0), [], 0
        while i < len(s):
            best, j = -1, s.find("/", i + 1)
            while True:
                end = len(s) if j < 0 else j
                if s[i:end] in table:
                    best = end
                if j < 0:
                    break
                j = s.find("/", j + 1)
            if best >= 0:
                out.append("<%s>" % table[s[i:best]])
                i = best
            else:
                nxt = s.find("/", i + 1)
                nxt = len(s) if nxt < 0 else nxt
                out.append(s[i:nxt])
                i = nxt
        return "".join(out)
    return _PATH_RUN.sub(run, text)


def generation(blocks, parsed, to_key, prefixes=None):
    """{services: {svc: {key, text, norm}}, errors: {(key|name, msg)}, parsed}"""
    services = {}
    for svc, text in blocks.items():
        sp = source_path(text)
        services[svc] = {"key": to_key(sp) if sp else None, "text": text, "source": sp,
                         "norm": normalize_text(text, prefixes or [])}
    errors = set()
    for p, msg in parsed["loadErrors"]:
        errors.add(("load", to_key(p) or p, _norm_msg(msg, p)))
    for name, msg in parsed["convertErrors"]:
        m = re.search(r" in (/\S+)$", msg)
        k = to_key(m.group(1)) if m else None
        errors.add(("convert", k or name, _norm_msg(re.sub(r" in /\S+$", "", msg), None)))
    for d, msg in parsed["unreadable"]:
        errors.add(("dir", to_key(d) or d, _norm_msg(msg, d)))
    for d, msg in parsed["dropinDirErrors"]:
        errors.add(("dropin-dir", to_key(d) or d, _norm_msg(msg, d)))
    return {"services": services, "errors": errors, "parsed": parsed}


def _norm_msg(msg, path):
    if path:
        msg = msg.replace(path, "<file>")
    msg = re.sub(r"(open|read) /\S+:", r"\1 <path>:", msg)
    return msg


# ---------- live manager state ----------

QUADLET_SOURCE_RE = re.compile(r"\.(%s)$" % "|".join(QUADLET_EXTS))


def live_generation(menv, sc=None):
    """What the user manager has loaded from quadlets: the last generation in
    $XDG_RUNTIME_DIR/systemd/generator and the manager's own view. Raises Failure when unknown."""
    rt = menv.get("XDG_RUNTIME_DIR")
    if not rt:
        raise Failure("The systemd user manager's live state is unknown: no XDG_RUNTIME_DIR")
    gdir = os.path.join(rt, "systemd", "generator")
    files = {}
    try:
        names = os.listdir(gdir)
    except FileNotFoundError:
        names = []
    except OSError as e:
        raise Failure("The systemd user manager's live state is unknown: %s" % e)
    for n in names:
        if not n.endswith(".service"):
            continue
        p = os.path.join(gdir, n)
        if not os.path.isfile(p):
            continue
        try:
            with open(p, encoding="utf-8", errors="surrogateescape") as f:
                text = f.read(MAX_FILE)
        except OSError as e:
            raise Failure("The systemd user manager's live state is unknown: %s" % e)
        sp = source_path(text)
        if sp and QUADLET_SOURCE_RE.search(sp):
            files[n] = {"text": text, "source": sp}
    rc, out, err = _qrun(["systemctl", "--user", "list-units", "--all", "--type=service", "--plain",
                          "--no-legend", "--no-pager"], timeout=60)
    if rc != 0:
        raise Failure("The systemd user manager's live state is unknown: systemctl list-units failed",
                      err.strip() or None)
    listed = [l.split()[0] for l in out.splitlines() if l.strip() and l.split()[0].endswith(".service")]
    names = sorted(set(listed) | set(files))
    props = show_units(names, ("Id", "LoadState", "ActiveState", "SubState", "SourcePath", "FragmentPath",
                               "NeedDaemonReload"))
    if names and props is None:
        raise Failure("The systemd user manager's live state is unknown: systemctl show failed")
    to_key = real_mapper(sc) if sc else (lambda p: None)
    live, orphans = {}, []
    for n in names:
        st = (props or {}).get(n, {})
        frag, sp = st.get("FragmentPath") or "", st.get("SourcePath") or ""
        if st.get("LoadState") == "not-found" and st.get("ActiveState") in ("active", "activating", "reloading"):
            # still running, but its configuration is gone (a reload dropped it): systemd keeps no SourcePath,
            # so whether it was a quadlet is for the caller to tell (podman's PODMAN_SYSTEMD_UNIT label)
            orphans.append(n)
        if not (frag.startswith(gdir + "/") or QUADLET_SOURCE_RE.search(sp) or n in files):
            continue
        f = files.get(n)
        live[n] = {"loaded": st.get("LoadState"), "active": st.get("ActiveState"), "sub": st.get("SubState"),
                   "source": sp or (f["source"] if f else None),
                   "key": to_key(sp or (f["source"] if f else "")) if (sp or f) else None,
                   "needReload": st.get("NeedDaemonReload") == "yes", "text": f["text"] if f else None,
                   "inGenerator": bool(f)}
    return {"dir": gdir, "services": live, "orphans": orphans}


def template_of(service):
    """web@a.service -> web@.service; anything else unchanged."""
    if "@" in service and not service.endswith("@.service"):
        return service.split("@", 1)[0] + "@.service"
    return service


def live_pending(A, B, live, rename=lambda k: k, intended_removal=lambda k: False, skip=(), substituted=(),
                 disp=lambda k: k, cause_for=lambda k: "it is no longer generated"):
    """What a reload does to the live manager beyond B -> A (services by name, each {key, norm}):
    pendingUnloads (loaded, generated by neither), pendingSwitches (loaded from another file than A's) and
    pendingExternal (A's text differs from the loaded one, or systemd says the file changed)."""
    res = {"pendingUnloads": [], "pendingSwitches": [], "pendingExternal": []}
    for svc, l in sorted(live["services"].items()):
        if l.get("loaded") != "loaded":
            continue
        # web@a.service runs from the generated web@.service: the generator never writes instances (F9)
        g = template_of(svc)
        if g in A:
            lk = l.get("key")
            if lk and A[g]["key"] != lk and rename(lk) != A[g]["key"] and g not in substituted:
                res["pendingSwitches"].append({
                    "service": svc, "from": disp(lk), "to": disp(A[g]["key"]),
                    "consequence": "will run from %s instead of %s" % (disp(A[g]["key"]), disp(lk))})
                continue
            if g in skip:
                continue
            lt = l.get("norm") if g == svc else None
            if l.get("needReload") or (lt is not None and lt != A[g]["norm"]):
                res["pendingExternal"].append({"service": svc, "source": disp(A[g]["key"])})
        elif g not in B and not intended_removal(l.get("key")):
            active = l.get("active") in ("active", "activating", "reloading")
            src = disp(l.get("key")) if l.get("key") else (l.get("source") or "?")
            cause = cause_for(l["key"]) if l.get("key") else "its source file is gone"
            res["pendingUnloads"].append({
                "service": svc, "active": active, "source": src, "cause": cause,
                "consequence": ("keeps running, but can't be stopped cleanly or restarted until %s is fixed" % src)
                if active else "will disappear from the service list"})
    return res


def live_norm(live, sc):
    """Live generated texts normalized like the staged and real ones."""
    prefixes = sorted([(d["dir"], "r%d:%s" % (d["root"], d["rel"])) for d in sc["dirs"]], key=lambda x: -len(x[0]))
    for svc, l in live["services"].items():
        l["norm"] = normalize_text(l["text"], prefixes) if l.get("text") else None
    return live


def real_generation(menv, sc):
    """The real tree's generation (--dryrun, the manager's environment), keyed and normalized like the
    staged ones."""
    gen = find_generator()
    argv = [gen, "--dryrun"] if gen.endswith("podman-user-generator") else [gen, "--user", "--dryrun"]
    rc, out, err = _qrun(argv, timeout=60, env=generator_env(menv))
    parsed = parse_generator(rc, err)
    prefixes = sorted([(d["dir"], "r%d:%s" % (d["root"], d["rel"])) for d in sc["dirs"]], key=lambda x: -len(x[0]))
    return generation(parse_dryrun_blocks(out), parsed, real_mapper(sc), prefixes)


def show_units(names, props):
    """systemctl --user show for many units; {Id: {prop: value}} or None when systemctl fails."""
    result = {}
    names = list(names)
    for i in range(0, len(names), 200):
        chunk = names[i:i + 200]
        rc, out, _ = _qrun(["systemctl", "--user", "show", "--property=" + ",".join(props), "--"] + chunk,
                           timeout=60)
        if rc != 0:
            return None
        cur = {}
        for line in out.splitlines() + [""]:
            if not line:
                if cur.get("Id"):
                    result[cur["Id"]] = cur
                cur = {}
                continue
            k, _, v = line.partition("=")
            cur[k] = v
    return result


# ---------- fingerprint ----------

def _file_fp(path):
    try:
        st = os.lstat(path)
    except OSError as e:
        return ["missing", e.errno]
    link = os.readlink(path) if os.path.islink(path) else None
    digest = None
    try:
        if not os.path.isdir(path):
            h = hashlib.sha256()
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(65536), b""):
                    h.update(chunk)
            digest = h.hexdigest()
    except OSError as e:
        digest = "error %s" % e.errno
    return [st.st_mode & 0o7777, link, digest]


def _dropin_dir_name(name):
    """x.container.d, web-.container.d, tmpl@.container.d, container.d: a directory podman reads drop-ins
    from (dropin_dir_names). Other *.d directories (an app's conf.d) never apply to a unit."""
    if not name.endswith(".d"):
        return False
    stem = name[:-2]
    return stem in QUADLET_EXTS or unit_ext(stem) is not None


def fingerprint(sc):
    """sha256 over the configuration podman reads: every unit, disabled unit, mask, drop-in directory and
    drop-in file (modes, link targets, contents), and the search directories that hold any of them. A
    symlinked search directory counts by its link target, one that can't be listed by its identity (not its
    mode: a container may chmod its data dir). Plain app-data directories, their entries and modes are left
    out, so an app writing into its bind-mounted data between review and apply doesn't refuse the change (F1)."""
    items = []
    roots = sc["roots"]
    dropin_parents = set(os.path.dirname(dd["dir"]) for dd in sc["dropinDirs"] if _dropin_dir_name(dd["name"]))
    for d in sc["dirs"]:
        logical = os.path.join(roots[d["root"]]["path"], d["rel"]) if d["rel"] else roots[d["root"]]["path"]
        if os.path.islink(logical):
            try:
                items.append(["link", d["root"], d["rel"], os.readlink(logical), d["dir"]])
            except OSError as e:
                items.append(["link", d["root"], d["rel"], "error %s" % e.errno, d["dir"]])
        if not d["listable"]:
            items.append(["unlisted", d["root"], d["rel"], d["dir"]])
            continue
        holds = d["dir"] in dropin_parents or any(
            unit_ext(n) or (n.endswith(".disabled") and unit_ext(n[:-len(".disabled")])) for n in d["names"])
        if holds:
            try:
                mode = os.lstat(d["dir"]).st_mode & 0o7777
            except OSError:
                mode = None
            items.append(["dir", d["root"], d["rel"], d["dir"], mode])
    for u in sc["units"]:
        items.append(["unit", u["root"], u["rel"], u["state"]] + _file_fp(u["path"]))
    for dd in sc["dropinDirs"]:
        if _dropin_dir_name(dd["name"]):
            items.append(["dropin-dir", dd["root"], dd["rel"]] + _file_fp(dd["dir"])[:2])
    for p, info in sc["dropinFiles"].items():
        if _dropin_dir_name(os.path.basename(info["dir"])):
            items.append(["dropin", info["root"], info["rel"]] + _file_fp(p))
    for e in sc["dirErrors"]:
        if not e.get("note"):
            items.append(["unreadable", e["dir"], e["uid"]])
    items.sort(key=lambda x: _json.dumps(x, sort_keys=True))
    return hashlib.sha256(_json.dumps(items, sort_keys=True).encode("utf-8", "surrogateescape")).hexdigest()


def full_scan(menv):
    """scan() of the roots the manager's environment gives."""
    roots = quadlet_roots(menv)
    ctx = base_context(menv)
    sc = scan(roots, ctx)
    sc["ctx"] = ctx
    return sc
