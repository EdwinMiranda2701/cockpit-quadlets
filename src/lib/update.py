# cockpit-quadlets: apply image updates. Python 3.6+ stdlib only.
# Not a script on its own: apply.ts runs it as one program with quadlet.py, refs.py and edit.py in front
# (AS_LIBRARY = True), so it shares their helpers, edit.py's host lock, and op_apply() for Image= rewrites
# of exact pins.
#
# Reads one JSON request on stdin and prints JSON lines like edit.py: {"progress"}, {"image": ref, "state",
# "detail"} while working, then {"result"} or {"error"}.
#
# There is no automatic rollback and no data backup: a new version may migrate its data, and no rollback
# can undo that. The result says what happened to each image and service, and how to go back to the
# previous image by hand. All under edit.py's host lock:
#   0. refuse, with nothing changed, when a destination's consumers (every enabled unit that runs it,
#      computed here from the generator's output) aren't all in the review, one of them is held (Pull=never;
#      also a broken or shadowed unit), the quadlet files can't all be read, a running service that runs one
#      of these images or restarts with them isn't in the review, a digest reference, or what a pin's reload
#      does wasn't acknowledged. .kube units are a note: their pods aren't restarted.
#   1. note each image's current ID (a lookup error only means "previous image unknown")
#   2. pull each distinct destination once, a few at a time. Any pull fails: nothing is restarted.
#   3. rewrite pinned Image= through edit.py's apply (validated, unit file backup, daemon-reload). It fails:
#      nothing is restarted.
#   4. restart the running services of the images that changed, and what restarts with them, in one
#      `systemctl --user restart`, so systemd orders the jobs. Stopped services aren't started.
#   5. watch them and report each one: healthy, running, restarting (crash loop) or failed. Nothing is undone.
#
# Request:
# {"images": [{"ref": normalized name the units run, "spelling": Image= as the units write it, "pull": what to
#              pull, spelled the same way (a pin: the new tag), "pin": bool, "services": [running services],
#              "files": [unit files a pin rewrites]}],
#  "tags": [{"tag": normalized destination, "pull": spelling, "consumers": [{"unit": path, "service": name}]}],
#  "pinChange": CHANGE or null (edit.py format with fingerprint, ack and op pin; no stop/restart),
#  "restart": [every running service affected, cascade included, in dependency order],
#  "watch": [{"service", "container"}],
#  "watchSeconds": 60, "healthTimeout": 300, "concurrency": 2}
#
# Result: {"images": [{"ref", "pull", "pin", "state" (updated, service-failing, up-to-date, not-restarted, failed),
#                      "detail", "oldId", "newId", "command"}],
#          "pulls": [{"image", "ok", "error", "oldId", "newId"}],
#          "services": [{"service", "state", "detail"}], "restartError", "notes": [text], "error"?}

import shlex
import threading
import time
from concurrent.futures import ThreadPoolExecutor

_lock = threading.Lock()


def say(obj):
    with _lock:
        emit(obj)


def image_state(ref, state, detail=None):
    say({"image": ref, "state": state, "detail": detail})


def image_lookup(ref):
    """('present', full id) | ('absent', None) | ('error', message): podman's own reference resolution, never
    a guess from an image list. A transient failure is not absence."""
    rc, _, err = run(["podman", "image", "exists", "--", ref], timeout=60)
    if rc == 1:
        return "absent", None
    if rc != 0:
        return "error", "podman image exists %s: %s" % (ref, err.strip() or "exit status %d" % rc)
    rc, out, err = run(["podman", "image", "inspect", "--format", "{{.Id}}", "--", ref], timeout=60)
    iid = out.strip()
    if rc != 0 or not re.match(r"^[0-9a-f]{64}$", iid):
        return "error", "podman image inspect %s: %s" % (ref, err.strip() or iid or "no ID")
    return "present", iid


def show(services, props=("Id", "ActiveState", "SubState", "NRestarts", "Result")):
    return show_units(list(services), props) or {}


def container_health(name):
    rc, out, _ = run(["podman", "container", "inspect", "--format",
                      "{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}", name], timeout=30)
    if rc != 0:
        return None, None
    parts = out.split()
    return (parts[0] if parts else None), (parts[1] if len(parts) > 1 else None)


def watch_services(watch, seconds, timeout):
    """{service: (state, detail)} after a restart. healthy: its health check passes; running: no health check,
    and it stayed up for `seconds`; restarting: systemd restarted it or is about to (a crash loop); failed:
    failed, stopped, or the health check is unhealthy or times out. Only reports; changes nothing."""
    if not watch:
        return {}
    start = time.time()
    base = {s: int(v.get("NRestarts") or 0) for s, v in show([w["service"] for w in watch]).items()}
    pending = {w["service"]: w for w in watch}
    out = {}
    while pending:
        now = time.time() - start
        states = show(list(pending))
        for svc, w in list(pending.items()):
            st = states.get(svc, {})
            active, sub = st.get("ActiveState"), st.get("SubState")
            restarts = int(st.get("NRestarts") or 0) - base.get(svc, 0)
            status, health = container_health(w["container"]) if w.get("container") else (None, None)
            if active == "failed":
                out[svc] = ("failed", "failed (%s)" % st.get("Result"))
            elif sub == "auto-restart" or restarts > 0:
                out[svc] = ("restarting", "exited and is being restarted by systemd" if restarts <= 0 else
                            "exited and was restarted %d %s" % (restarts, "time" if restarts == 1 else "times"))
            elif active not in ACTIVE_STATES:
                out[svc] = ("failed", "stopped (%s %s)" % (active, sub))
            elif health == "healthy" and active == "active":
                out[svc] = ("healthy", "health check passing")
            elif health == "unhealthy":
                out[svc] = ("failed", "health check reports unhealthy")
            elif health and now > timeout:
                out[svc] = ("failed", "no healthy status within %d s (%s)" % (timeout, health))
            elif not health and now > seconds:
                out[svc] = ("running", "up for %d s; no health check" % seconds) if active == "active" and \
                    status in (None, "running") else ("failed", "%s %s, container %s" % (active, sub, status))
            if svc in out:
                say({"progress": "%s: %s" % (svc, out[svc][1])})
                del pending[svc]
        if pending:
            time.sleep(2)
    return out


def is_short_name(ref):
    first = ref.split("/", 1)[0]
    return "/" not in ref or not ("." in first or ":" in first or first == "localhost")


def qualified_tag(name):
    """The fully qualified tag podman resolves `name` to, or None when that can't be told. A qualified name
    is itself. A short name (postgres:16) is whatever registries.conf made of it, read from the RepoTags of
    the image it resolves to. `podman tag ID postgres:16` must never be offered: it creates
    localhost/postgres:16, which leaves the registry's tag on the new image and wins every later short-name
    lookup, so the unit would stay on the old image through every following update."""
    if not is_short_name(name):
        return name
    rc, out, _ = run(["podman", "image", "inspect", "--format", "{{range .RepoTags}}{{println .}}{{end}}", "--",
                      name], timeout=60)
    if rc != 0:
        return None
    tags = out.split()
    if normalize_image(name) in tags:
        return normalize_image(name)
    tail = "/" + (name if ":" in name.rsplit("/", 1)[-1] else name + ":latest")
    found = [t for t in tags if t.endswith(tail)]
    return found[0] if len(found) == 1 else None


def kube_update_note(sc, qdir=None):
    files = kube_sources(sc)
    if not files:
        return None
    qdir = qdir or quadlet_dir()
    shown = [os.path.relpath(f, qdir) if f.startswith(qdir + "/") else f for f in files]
    return ("Kube units are present (%s). Their YAML isn't inspected, so a pod using one of these images isn't "
            "restarted; restart it yourself." % ", ".join(shown))


def op_update(req):
    with host_lock("updating images"):
        return _update(req)


# ---------- consumers ----------

def image_units_of(sc):
    """{x.image / x.build: (normalized image, Image= as written)} for the enabled .image/.build units."""
    out = {}
    for u in sc["units"]:
        if u["ext"] in ("image", "build") and u["state"] == "enabled":
            img = effective(u["entries"], SECTION_FOR[u["ext"]], "Image", True) or \
                effective(u["entries"], SECTION_FOR[u["ext"]], "ImageTag", True)
            if img:
                out[u["name"]] = (normalize_image(img), img)
    return out


def service_images(sc, gen):
    """{generated service: {"unit", "ext", "image" (normalized), "spelling" (as written), "text"}} for every
    service the tree generates from a container, pod or volume unit with an image, from the generator's own
    output (its X-block), through .image/.build units."""
    image_units = image_units_of(sc)
    out = {}
    for svc, g in gen["services"].items():
        u = sc["byPath"].get(g.get("source"))
        if not u or u["state"] != "enabled" or u["ext"] not in ("container", "pod", "volume"):
            continue
        img = generated_value(g["text"], u["ext"], "Image", True)
        if not img:
            continue
        if img.endswith((".image", ".build")):
            norm, spelling = image_units.get(img, (None, None))
        else:
            norm, spelling = normalize_image(img), img
        out[svc] = {"unit": u, "ext": u["ext"], "image": norm, "spelling": spelling, "text": g["text"]}
    return out


def image_consumers(sc, gen, dests):
    """{destination: [{unit, service, kind, path}]} for every enabled unit that runs it (its effective Image=,
    also through a .image unit); plus [problem] for consumers whose reading isn't verified. .kube units never
    get here: _update refuses every update while one exists."""
    out = {d: [] for d in dests}
    problems = []
    by_source = {g["source"]: svc for svc, g in gen["services"].items() if g.get("source")}
    images = service_images(sc, gen)
    image_units = image_units_of(sc)
    for u in sc["units"]:
        if u["state"] != "enabled" or u["ext"] not in ("container", "pod", "volume"):
            continue
        svc = by_source.get(u["path"])
        if svc in images:
            norm = images[svc]["image"]
        else:  # not generated (a conversion error): its own reading
            img = effective(u["entries"], SECTION_FOR[u["ext"]], "Image", True)
            if not img:
                continue
            norm = image_units.get(img, (None,))[0] if img.endswith((".image", ".build")) else normalize_image(img)
        if norm in out:
            g = gen["services"].get(svc) if svc else None
            if not g or cross_check(u, g["text"]) != "matched":
                problems.append("podman's reading of %s can't be verified" % u["logical"])
            if u["dropinErrors"]:
                problems.append("%s: drop-in %s can't be read" % (u["logical"], u["dropinErrors"][0]["path"]))
            out[norm].append({"unit": u["logical"], "service": svc or u["service"], "kind": u["ext"],
                              "path": u["path"]})
    return out, sorted(set(problems))


def held_units(sc):
    """Units whose Pull= is never, by normalized image: enabled and disabled ones (enabling one later must not
    find its image moved), and also broken, shadowed and dropped ones (L3): fixing or unshadowing one is a
    file operation too. A unit podman can't parse counts as held when any Pull= line says never, for every
    image any of its lines names (fail closed)."""
    held = {}
    for u in sc["units"]:
        sec = SECTION_FOR[u["ext"]]
        if u["loadError"]:
            entries = u.get("tolerant", [])
            if not any(e["key"] == "Pull" and e["value"].strip('"') == "never" for e in entries):
                continue
            imgs = [e["value"].strip('"') for e in entries if e["key"] in ("Image", "ImageTag") and e["value"]]
        else:
            if effective(u["entries"], sec, "Pull", True) != "never":
                continue
            img = effective(u["entries"], sec, "Image", True) or effective(u["entries"], sec, "ImageTag", True)
            imgs = [img] if img else []
        for img in imgs:
            if not img.endswith((".image", ".build")):
                held.setdefault(normalize_image(img), []).append(u["logical"])
    return held



def instances_of(services):
    """{template service: [its instances]} for every web@.service among services (F9): the generator only
    writes the template; systemd runs web@a.service, web@b.service from it."""
    out = {}
    for t in services:
        if not t.endswith("@.service"):
            continue
        pattern = t[:-len(".service")] + "*.service"
        rc, listed, err = run(["systemctl", "--user", "list-units", "--all", "--type=service", "--plain",
                               "--no-legend", "--no-pager", "--", pattern], timeout=60)
        if rc != 0:
            raise Failure("Could not list the instances of %s; nothing was changed" % t, err.strip() or None)
        out[t] = sorted(set(l.split()[0] for l in listed.splitlines() if l.strip() and l.split()[0] != t and
                            l.split()[0].startswith(t[:-len(".service")]) and l.split()[0].endswith(".service")))
    return out


def _plural(items, one, many):
    return one if len(items) == 1 else many


def manual_command(im, old_ids, pulled, backups, services, qualified):
    """How to go back to the previous image by hand, or None when that image isn't known. A floating tag:
    point it at the old image again. A pin: put the unit file back from the backup the edit kept (its old
    tag never moved), plus the destination tag if the pull moved one another unit runs. Then restart.
    Tags are named in full (qualified: name -> qualified_tag); a short name whose full tag can't be told
    gets no command."""
    q = shlex.quote
    parts = []
    if im["pin"]:
        files = [f for f in im.get("files") or [] if backups.get(f)]
        parts += ["cp -p %s %s" % (q(backups[f]), q(f)) for f in files]
        dest_old = old_ids.get(im["pullAs"])
        if dest_old and dest_old != pulled.get(im["pullAs"]) and qualified(im["pullAs"]):
            parts.append("podman tag %s %s" % (dest_old[:12], q(qualified(im["pullAs"]))))
        if files:
            parts.append("systemctl --user daemon-reload")
    else:
        tag = qualified(im["spelling"] or im["ref"])
        if not im.get("oldId") or not tag:
            return None
        parts.append("podman tag %s %s" % (im["oldId"][:12], q(tag)))
    if not parts:
        return None
    if services and (not im["pin"] or files):
        parts.append("systemctl --user restart %s" % " ".join(q(s) for s in services))
    return " && ".join(parts)


def _update(req):
    images = req["images"]
    restart_req = list(req.get("restart") or [])
    for svc in restart_req + [s for im in images for s in im.get("services", [])]:
        if not SERVICE_RE.match(svc):
            raise Failure("Invalid service name %r" % svc)
    refs = [im["ref"] for im in images]
    if len(set(refs)) != len(refs):
        raise Failure("An image is listed twice")
    tags = req.get("tags") or []
    for t in tags + images:
        for k in ("pull", "ref", "tag", "spelling"):
            if k in t and "@" in (t[k] or ""):
                raise Failure("%s is a digest reference; it can't be updated by pulling. Nothing was changed." % t[k])

    # ---- 0. preconditions, from the host as it is now ----
    menv = manager_env()
    sc = full_scan(menv)
    if sc["problems"]:
        raise Failure("Not every quadlet file could be read (%s); nothing was changed" % "; ".join(
            "%s: %s" % (p["path"], p["message"]) for p in sc["problems"][:3]))
    gen = real_generation(menv, sc)
    dests = sorted(set(normalize_image(im["pull"]) for im in images) |
                   set(im["ref"] for im in images if not im["pin"]))
    consumers, problems = image_consumers(sc, gen, dests)
    if problems:
        raise Failure("Can't tell everything that runs these images: %s. Nothing was changed." % "; ".join(problems))
    held = held_units(sc)
    for d in dests:
        if held.get(d):
            raise Failure("Pulling %s would move the image of %s, which %s held (Pull=never); nothing was "
                          "changed" % (d, ", ".join(held[d]), _plural(held[d], "is", "are")))
    requested = set()
    for t in tags:
        for c in t.get("consumers") or []:
            requested.add((normalize_image(t["tag"]), c["unit"]))
    missing = sorted("%s (%s)" % (c["unit"], d) for d in dests for c in consumers[d] if (d, c["unit"]) not in requested)
    if missing:
        raise Failure("%s also %s these images and %s not part of the review; reopen it. Nothing was changed." % (
            ", ".join(missing), _plural(missing, "runs", "run"), _plural(missing, "is", "are")))
    # a template's consumers are its instances (F9)
    instances = instances_of(set(c["service"] for d in dests for c in consumers[d]))
    consumer_services = sorted(set(i for d in dests for c in consumers[d] for i in instances.get(c["service"], [c["service"]])))
    pin_change = req.get("pinChange")
    if bool(pin_change) != any(im["pin"] for im in images):
        raise Failure("The Image= change of the pinned units wasn't reviewed; nothing was changed")
    if pin_change:
        if fingerprint(sc) != pin_change.get("fingerprint"):
            raise Failure("Quadlet files changed since this update was reviewed; nothing was changed. Close it and "
                          "review it again.")
        live = live_norm(live_generation(menv, sc), sc)
        pend = live_pending(gen["services"], gen["services"], live)
        check_ack(pend, pin_change)

    # Everything running that a restart of these services restarts is in the review (H7)
    running = sorted(set(s for im in images for s in im.get("services", [])))
    active_consumers = show(consumer_services, ("Id", "ActiveState")) if consumer_services else {}
    for c in consumer_services:
        if c not in restart_req and active_consumers.get(c, {}).get("ActiveState") in ACTIVE_STATES:
            raise Failure("%s runs one of these images and isn't in the review; reopen it. Nothing was "
                          "changed." % c)
    not_listed = sorted(s for s in running if s not in restart_req)
    if not_listed:
        raise Failure("%s %s one of these images but the review doesn't restart %s; reopen it. Nothing was "
                      "changed." % (", ".join(not_listed), _plural(not_listed, "runs", "run"),
                                    _plural(not_listed, "it", "them")))
    closure = stop_closure(restart_req) if restart_req else {}
    extra = sorted(u for u, st in closure.items() if st in ACTIVE_STATES and u not in restart_req)
    if extra:
        raise Failure("Restarting %s would also restart %s, which the review didn't include; reopen it. Nothing "
                      "was changed." % (", ".join(restart_req), ", ".join(extra)))

    notes = []
    kube = kube_update_note(sc, quadlet_dir(menv))
    if kube:
        notes.append(kube)

    # ---- 1. what every image and every pulled tag points to now ----
    # One pull per destination however it is spelled (L6): the fully qualified spelling when there is one
    by_dest = {}
    for p in sorted(set(im["pull"] for im in images)):
        n = normalize_image(p)
        if n not in by_dest or (is_short_name(by_dest[n]) and not is_short_name(p)):
            by_dest[n] = p
    pulls = sorted(set(by_dest.values()))
    for im in images:
        im["pullAs"] = by_dest[normalize_image(im["pull"])]
    old_ids = {}
    for ref in pulls + [im.get("spelling") or im["ref"] for im in images]:
        if ref in old_ids:
            continue
        st, val = image_lookup(ref)
        old_ids[ref] = val if st == "present" else None
        if st == "error":
            notes.append("The previous image of %s is unknown (%s)" % (ref, val))

    results = {}
    for im in images:
        results[im["ref"]] = {"ref": im["ref"], "pull": im["pullAs"], "pin": im["pin"], "state": "pending",
                              "detail": None, "oldId": old_ids.get(im.get("spelling") or im["ref"]), "newId": None,
                              "command": None}
        im["oldId"] = results[im["ref"]]["oldId"]
    pull_results = {p: {"image": p, "ok": False, "error": None, "oldId": old_ids.get(p), "newId": None} for p in pulls}
    service_results = []
    outcome = {"restartError": None}

    def finish(ref, state, detail=None):
        results[ref]["state"] = state
        results[ref]["detail"] = detail
        image_state(ref, state, detail)

    backups = {}
    pulled = {}
    full_tags = {}

    def qualified(name):
        if name not in full_tags:
            full_tags[name] = qualified_tag(name)
        return full_tags[name]

    def out(error=None):
        # Pulls can move tags even when a later pull, edit or dependency check fails.
        for im in images:
            if not results[im["ref"]]["command"] and im["pullAs"] in pulled and (
                    pulled[im["pullAs"]] != old_ids.get(im["pullAs"]) or
                    any(backups.get(f) for f in im.get("files", []))):
                results[im["ref"]]["command"] = manual_command(im, old_ids, pulled, backups, [], qualified)
        r = {"images": [results[im["ref"]] for im in images], "pulls": [pull_results[p] for p in pulls],
             "services": service_results, "restartError": outcome["restartError"], "notes": notes}
        if error:
            r["error"] = error
        return r

    # ---- 2. pull each destination once; any failure: nothing is restarted ----
    def pull(spelling):
        for im in images:
            if im["pullAs"] == spelling:
                image_state(im["ref"], "pulling", spelling)
        rc, _, err = run(["podman", "pull", "--quiet", spelling], timeout=3600)
        if rc != 0:
            e = (err.strip().splitlines() or ["podman pull failed"])[-1]
            if is_short_name(spelling) and re.search(r"short-name|short name|ambiguous|prompt", e, re.I):
                e += " (a short name podman can't resolve without asking: write Image= fully qualified, e.g. " \
                     "docker.io/%s)" % spelling
            return spelling, None, e
        st, iid = image_lookup(spelling)
        if st != "present":
            return spelling, None, "pulled, but podman can't find it: %s" % (iid or st)
        return spelling, iid, None

    say({"progress": "Pulling " + ", ".join(pulls)})
    with ThreadPoolExecutor(max(1, min(int(req.get("concurrency", 2)), 4))) as ex:
        for spelling, iid, err in ex.map(pull, pulls):
            pull_results[spelling].update(ok=not err, error=err, newId=iid)
            if iid:
                pulled[spelling] = iid
    for im in images:
        results[im["ref"]]["newId"] = im["newId"] = pulled.get(im["pullAs"])

    def running_old_image(im):
        for svc in im.get("services", []):
            rc, ids, _ = run(["podman", "ps", "--no-trunc", "--filter", "label=PODMAN_SYSTEMD_UNIT=" + svc,
                              "--format", "{{.ImageID}}"], timeout=60)
            if rc != 0 or any((i[7:] if i.startswith("sha256:") else i) != im["newId"] for i in ids.split()):
                return True
        return False

    failed_pulls = [p for p in pulls if not pull_results[p]["ok"]]
    if failed_pulls:
        for im in images:
            if im["pullAs"] in failed_pulls:
                finish(im["ref"], "failed", pull_results[im["pullAs"]]["error"])
            elif im["pin"]:
                finish(im["ref"], "not-restarted", "Pulled %s; Image= wasn't changed and nothing was restarted" %
                       im["pullAs"])
            elif im["newId"] == im["oldId"] and not running_old_image(im):
                finish(im["ref"], "up-to-date", "The registry has the image that is already here")
            else:
                finish(im["ref"], "not-restarted", "Pulled: the tag already points at the new image, so the services "
                       "using it will run the new image at their next restart")
        return out({"message": "%s failed; nothing was restarted" % (
            "Pulling " + ", ".join(failed_pulls)), "detail": "; ".join(
                "%s: %s" % (p, pull_results[p]["error"]) for p in failed_pulls)})

    moved = set(p for p in pulls if pulled[p] != old_ids.get(p))
    changed = [im for im in images if im["pin"] or im["newId"] != im["oldId"] or im["pullAs"] in moved
               or running_old_image(im)]
    for im in images:
        if im not in changed:
            finish(im["ref"], "up-to-date", "The registry has the image that is already here")
    if not changed:
        return out()

    # ---- 3. exact pins: Image= through the edit path; a failure restarts nothing ----
    if pin_change:
        say({"progress": "Changing Image= of the pinned units"})
        try:
            res = op_apply(pin_change)
        except Failure as e:
            for im in changed:
                finish(im["ref"], "failed" if im["pin"] else "not-restarted", str(e) if im["pin"] else
                       "Pulled: the tag already points at the new image, so the services using it will run the new "
                       "image at their next restart")
            return out({"message": "Changing Image= of the pinned units failed; nothing was restarted. %s" % e,
                        "detail": e.detail})
        for b in res.get("backups") or []:
            backups[b.rsplit(".before-", 1)[0]] = b

    try:
        return _restart_and_watch(req, changed, restart_req, old_ids, pulled, backups, results, service_results,
                                  outcome, finish, out, qualified)
    except Exception as e:  # report what is known; nothing is undone
        message = str(e) if isinstance(e, Failure) else "%s: %s" % (type(e).__name__, e)
        return out({"message": "%s. The images were pulled%s; nothing was undone." % (
            message.rstrip("."), " and Image= changed" if pin_change else ""), "detail": getattr(e, "detail", None)})


def _restart_and_watch(req, changed, restart_req, old_ids, pulled, backups, results, service_results, outcome,
                       finish, out, qualified):
    # ---- 4. restart the running services of what changed, and what restarts with them, in one call ----
    changed_services = sorted(set(s for im in changed for s in im.get("services", [])))
    with_them = stop_closure(changed_services) if changed_services else {}
    extra = sorted(s for s, state in with_them.items() if state in ACTIVE_STATES and s not in restart_req)
    if extra:
        for im in changed:
            finish(im["ref"], "not-restarted", "Restart dependencies changed; reopen the review")
        raise Failure("Restart dependencies changed: %s would also restart; reopen the review. Nothing was "
                      "restarted" % ", ".join(extra))
    now_active = active_now(set(restart_req))
    restart = [s for s in restart_req if s in now_active and (s in changed_services or s in with_them)]
    for s in restart_req:
        if s not in now_active and (s in changed_services or s in with_them):
            service_results.append({"service": s, "state": "not-restarted", "detail": "not running; not started"})
    if restart:
        for im in changed:
            image_state(im["ref"], "restarting")
        say({"progress": "Restarting " + ", ".join(restart)})
        rc, _, err = run(["systemctl", "--user", "restart", "--"] + restart, timeout=900)
        if rc != 0:
            outcome["restartError"] = "systemctl --user restart %s: %s" % (
                " ".join(restart), err.strip() or "exit status %d" % rc)

    # ---- 5. watch and report; nothing is undone ----
    for im in changed:
        if im.get("services"):
            image_state(im["ref"], "checking")
    watched = watch_services([w for w in req.get("watch", []) if w["service"] in restart],
                             int(req.get("watchSeconds", 60)), int(req.get("healthTimeout", 300)))
    for s in restart:
        st, detail = watched.get(s, ("running", "restarted"))
        service_results.append({"service": s, "state": st, "detail": detail})
    for im in changed:
        svcs = [s for s in im.get("services", []) if s in restart]
        results[im["ref"]]["command"] = manual_command(im, old_ids, pulled, backups, svcs, qualified)
        bad = [r["service"] for r in service_results if r["service"] in svcs and r["state"] in ("failed", "restarting")]
        if bad:
            finish(im["ref"], "service-failing", "%s not running properly" % ", ".join(bad))
        else:
            finish(im["ref"], "updated", None if svcs else "Not running now; it uses the new image when it starts")
    return out()


def update_main():
    try:
        req = json.loads(sys.stdin.read() or "{}")
        emit({"result": op_update(req)})
    except Failure as e:
        emit({"error": str(e), "detail": e.detail})
    except Exception as e:
        emit({"error": "%s: %s" % (type(e).__name__, e), "detail": None})


update_main()
