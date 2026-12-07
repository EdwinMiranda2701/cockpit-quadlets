# cockpit-quadlets: what quadlet files refer to. Python 3.6+ stdlib only.
# Not a script on its own: it is put after quadlet.py and in front of helper.py, edit.py and update.py (one
# program each), so the inventory, the clean-up re-check and the update's checks agree on what a quadlet uses.
#
# Over-counts on purpose: every unit podman could ever run (enabled, disabled, shadowed, broken), every
# assignment (resets ignored), every drop-in also on its own. Anything this can't see through makes the
# resource class incomplete, and clean-up then removes nothing of that class.

import os


def split_args(value, tolerant=False):
    """PodmanArgs=/Environment= words the way quadlet splits them (systemd quoting); None for unbalanced
    quotes unless tolerant=True."""
    out, cur, q, have, i = [], [], None, False, 0
    while i < len(value):
        c = value[i]
        if q:
            if c == "\\" and i + 1 < len(value):
                cur.append(value[i + 1])
                i += 2
                continue
            if c == q:
                q = None
            else:
                cur.append(c)
        elif c in "\"'":
            q, have = c, True
        elif c == "\\" and i + 1 < len(value):
            cur.append(value[i + 1])
            have = True
            i += 1
        elif c.isspace():
            if cur or have:
                out.append("".join(cur))
            cur, have = [], False
        else:
            cur.append(c)
        i += 1
    if q and not tolerant:
        return None
    if cur or have:
        out.append("".join(cur))
    return out

# Network= values that are modes, not podman networks
NETWORK_MODES = ("host", "none", "bridge", "private", "slirp4netns", "pasta", "ns", "container")


def normalize_image(name):
    """Fully qualify an image reference the way short-name resolution usually ends up (docker.io)."""
    if not name or name.startswith("$") or name.endswith((".image", ".build")):
        return name
    name = name.split("@", 1)[0]
    first_part = name.split("/", 1)[0]
    if "/" not in name or not ("." in first_part or ":" in first_part or first_part == "localhost"):
        name = "docker.io/" + name
    if name.startswith("docker.io/") and name.count("/") == 1:
        name = "docker.io/library/" + name[len("docker.io/"):]
    last = name.rsplit("/", 1)[-1]
    if ":" not in last:
        name += ":latest"
    return name


def _unit_entries(u):
    return u["entries"] if not u["loadError"] else u.get("tolerant", [])


def quadlet_references(sc, generation=None, qdir=None):
    """Every named podman volume, network and image a quadlet could use, from a quadlet.scan() of every root.
    generation: the real tree's generation (quadlet.real_generation), for the cross-check and to tell
    unreadable directories podman also can't read from ones it can.
    Returns {"volumes": {name: [where]}, "networks": {...}, "images": {normalized: [where]},
             "heldImages": {normalized: [where]}, "patterns": {"volumes": [(regex, where)], "networks": [...]},
             "kube": [logical path of every .kube source (enabled, disabled, shadowed, masked)],
             "complete": {"volumes": bool, "networks": bool, "images": bool},
             "problems": {"volumes": [why], "networks": [...], "images": [...]}, "notes": [text]}."""
    refs = {"volumes": {}, "networks": {}, "images": {}, "heldImages": {},
            "patterns": {"volumes": [], "networks": []}, "kube": [],
            "complete": {"volumes": True, "networks": True, "images": True},
            "problems": {"volumes": [], "networks": [], "images": []}, "notes": []}

    def where(path):
        if qdir and path.startswith(qdir + "/"):
            return os.path.relpath(path, qdir)
        return path

    def add(kind, name, path):
        if name:
            lst = refs[kind].setdefault(name, [])
            w = where(path)
            if w not in lst:
                lst.append(w)

    def incomplete(classes, why):
        for c in classes:
            refs["complete"][c] = False
            if why not in refs["problems"][c]:
                refs["problems"][c].append(why)

    ALL = ("volumes", "networks", "images")

    def add_name(kind, value, ctx, path):
        """A name as the generated service sees it: specifiers expanded in its context (F5: VolumeName=%N-data
        creates data-volume-data). What can't be expanded here is a pattern that blocks every match."""
        text, exact = expand_specifiers(value, ctx)
        if exact:
            add(kind, text, path)
        else:
            refs["patterns"][kind].append((_pattern_re(text), where(path)))

    def created_names(u, kind):
        """What a .volume / .network unit creates: systemd-<stem>, and every VolumeName=/NetworkName= line."""
        key = "VolumeName" if kind == "volumes" else "NetworkName"
        out = [("systemd-" + u["stem"], None)]
        for e in _unit_entries(u):
            if e["key"] == key and e["value"]:
                out.append((e["value"].strip('"'), u["ctx"]))
        return out

    # what .volume / .network units create (every copy: enabling or unshadowing one is a file operation)
    for u in sc["units"]:
        if u["ext"] in ("volume", "network"):
            kind = "volumes" if u["ext"] == "volume" else "networks"
            for n, ctx in created_names(u, kind):
                if ctx is None:
                    add(kind, n, u["logical"])
                else:
                    add_name(kind, n, ctx, u["logical"])

    def add_unit_names(kind, ref, path, user_ctx):
        """Volume=x.volume / Network=x.network: whatever every unit of that name creates. quadlet copies the
        VolumeName=/NetworkName= text into the using unit's command, so a specifier there is expanded in the
        user's context too (Volume=data.volume with VolumeName=%N-data mounts app-data in app.service)."""
        base = os.path.basename(ref)
        add(kind, "systemd-" + base[:-len(".volume" if kind == "volumes" else ".network")], path)
        for u in sc["units"]:
            if u["name"] == base:
                for n, ctx in created_names(u, kind):
                    if ctx is None:
                        add(kind, n, path)
                    else:
                        add_name(kind, n, ctx, path)
                        if user_ctx is not None:
                            add_name(kind, n, user_ctx, path)

    def podman_args(value, ctx, path):
        """F5: volumes and networks named in PodmanArgs= / GlobalArgs=: -v, --volume, --mount, --network,
        --net, with the value after "=" or as the next word. Anything else that could hide one (a short flag
        cluster with v, a flag without its value, unbalanced quotes) makes both classes incomplete."""
        words = split_args(value)
        if words is None:
            incomplete(("volumes", "networks"), "%s: can't read PodmanArgs=/GlobalArgs= %s" % (where(path), value))
            return
        i = 0
        while i < len(words):
            w = words[i]
            i += 1
            flag = val = None
            for f in ("-v", "--volume", "--mount", "--network", "--net"):
                if w == f:
                    flag = f
                    if i >= len(words) or words[i].startswith("-"):
                        incomplete(("volumes", "networks"), "%s: %s without a value in %s" % (where(path), f, value))
                        return
                    val = words[i]
                    i += 1
                elif w.startswith(f + "="):
                    flag, val = f, w[len(f) + 1:]
                if flag:
                    break
            if not flag and w.startswith("-v") and not w.startswith("--"):
                flag, val = "-v", w[2:]  # -vname:/path
            if not flag and w.startswith("-") and not w.startswith("--") and "v" in w[1:]:
                incomplete(("volumes", "networks"), "%s: can't tell what %s in %s means" % (where(path), w, value))
                return
            if not flag:
                continue
            if not val:
                incomplete(("volumes", "networks"), "%s: %s without a value in %s" % (where(path), flag, value))
                return
            if flag in ("-v", "--volume", "--mount"):
                m = classify_source("Mount" if flag == "--mount" else "Volume", val, ctx)
                if m["kind"] in ("named", "volume-unit"):
                    if m["name"]:
                        add("volumes", m["name"], path)  # podman takes x.volume literally here
                    elif m["pattern"]:
                        refs["patterns"]["volumes"].append((m["pattern"], where(path)))
                    if m["kind"] == "volume-unit":
                        add_unit_names("volumes", m["unit"], path, ctx)
                elif m["kind"] == "invalid":
                    incomplete(("volumes",), "%s: can't read %s %s" % (where(path), flag, val))
            else:
                for item in val.split(","):
                    name = item.strip().split(":", 1)[0]
                    if name and name not in NETWORK_MODES:
                        add_name("networks", name, ctx, path)

    def scan_entries(entries, ext, ctx, path, held):
        for e in entries:
            k, v, section = e["key"], e["value"], e["section"]
            if not v:
                continue
            if k in ("Volume", "Mount") and section in ("Container", "Pod", "Build", "Kube"):
                m = classify_source(k, v, ctx)
                if m["kind"] == "named":
                    if m["name"]:
                        add("volumes", m["name"], path)
                    elif m["pattern"]:
                        refs["patterns"]["volumes"].append((m["pattern"], where(path)))
                elif m["kind"] == "volume-unit":
                    add_unit_names("volumes", m["unit"], path, ctx)
                elif m["kind"] == "image" and m["name"]:
                    add("images", normalize_image(m["name"]), path)
            elif k == "Network" and section in ("Container", "Pod", "Kube", "Build"):
                for item in v.split(","):
                    name = item.strip().split(":", 1)[0]
                    if not name or name in NETWORK_MODES:
                        continue
                    if name.endswith(".network"):
                        add_unit_names("networks", name, path, ctx)
                    elif not name.endswith((".container", ".pod")):
                        add_name("networks", name, ctx, path)
            elif k in ("PodmanArgs", "GlobalArgs"):
                podman_args(v, ctx, path)
            elif k in ("Image", "ImageTag") and not v.endswith((".image", ".build")):
                add("images", normalize_image(v.strip('"')), path)
                if held:
                    add("heldImages", normalize_image(v.strip('"')), path)

    for u in sc["units"]:
        entries = _unit_entries(u)
        sec = SECTION_FOR[u["ext"]]
        pull = effective(entries, sec, "Pull", scalar=True)
        held = pull == "never" or (u["loadError"] is not None and any(
            e["key"] == "Pull" and e["value"] == "never" for e in entries))
        scan_entries(entries, u["ext"], u["ctx"], u["logical"], held)

    # a drop-in that applies to nothing still names what it would use (no unit name: %N is a wildcard)
    base_ctx = sc.get("ctx") or base_context()
    for p, info in sc["dropinFiles"].items():
        if info["appliesTo"]:
            continue  # counted with each unit it applies to, in that unit's context
        entries = info["entries"] if not info["parseError"] else info.get("tolerant", [])
        ctx = dict(base_ctx, unitDir=os.path.dirname(info["dir"]), service=None, volumeNames=sc.get("volumeNames", {}))
        scan_entries(entries, None, ctx, p, False)

    # .kube units: their YAML isn't read, so it could use any volume or image (clean-up refuses those)
    refs["kube"] = [where(p) for p in kube_sources(sc)]

    # completeness
    for p in sc["problems"]:
        incomplete(ALL, "%s: %s" % (p["path"], p["message"]))
    unreadable_by_podman = set()
    if generation is not None:
        unreadable_by_podman = set(d for d, _ in generation["parsed"]["unreadable"])
        by_source = {}
        for svc, g in generation["services"].items():
            if g.get("source"):
                by_source[g["source"]] = g["text"]
        for u in sc["units"]:
            if u["state"] == "enabled" and u["path"] in by_source and cross_check(u, by_source[u["path"]]) == "mismatch":
                incomplete(ALL, "podman reads %s differently than this page does" % u["logical"])
    else:
        incomplete(ALL, "the quadlet generator's view couldn't be checked")
    for n in sc["notes"]:
        if n["what"] == "unresolvable":
            refs["notes"].append("Not searched: " + n["message"])
        if n["what"] != "foreign-dir":
            continue
        if generation is not None and n["dir"] not in unreadable_by_podman:
            incomplete(ALL, "%s can't be read here, but podman didn't report it" % n["dir"])
        else:
            refs["notes"].append("Not searched: %s (owned by uid %d). podman can't read it either, so no quadlet "
                                 "there is in use." % (n["dir"], n["uid"]))
    return refs
