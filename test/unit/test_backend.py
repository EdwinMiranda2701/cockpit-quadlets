#!/usr/bin/python3
# Regression tests for the host-side Python (stdlib unittest, no podman needed): `make unit-check`.
# The scripts are loaded the way the page runs them: refs.py + edit.py (+ update.py) as one program.

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

LIB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src", "lib")


def load(*names, drop_last_call=False):
    src = "AS_LIBRARY = True\n" + "\n".join(read(os.path.join(LIB, n)) for n in names)
    if drop_last_call:  # update.py ends with update_main()
        src = src.rstrip()
        assert src.endswith("update_main()")
        src = src[: -len("update_main()")]
    ns = {"__name__": "quadlets_test"}
    exec(compile(src, "+".join(names), "exec"), ns)
    return ns


def read(path):
    with open(path) as f:
        return f.read()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(textwrap.dedent(text).lstrip())


class Env(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="quadlets-test-")
        self.qdir = os.path.join(self.tmp, "home", ".config", "containers", "systemd")
        os.makedirs(self.qdir)
        self.env = dict(os.environ)
        os.environ["QUADLET_DIR"] = self.qdir
        os.environ["HOME"] = os.path.join(self.tmp, "home")
        os.environ["XDG_RUNTIME_DIR"] = os.path.join(self.tmp, "run")
        os.makedirs(os.environ["XDG_RUNTIME_DIR"])

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env)
        shutil.rmtree(self.tmp, ignore_errors=True)


class Symlinks(Env):
    """#1: validating a change must never write through a symlink into the real file."""

    def setUp(self):
        super().setUp()
        self.real = os.path.join(self.tmp, "elsewhere", "real.container")
        write(self.real, "[Container]\nImage=docker.io/library/alpine:3\n")
        os.makedirs(os.path.join(self.qdir, "stack"))
        os.symlink(self.real, os.path.join(self.qdir, "stack", "linked.container"))
        os.symlink("/dev/null", os.path.join(self.qdir, "stack", "masked.container"))
        self.ed = load("quadlet.py", "refs.py", "edit.py")

    def stage(self):
        tree = os.path.join(self.tmp, "tree")
        sc = self.ed["scan"]([{"path": self.qdir, "users": False}], self.ed["base_context"]())
        return self.ed["copy_roots"](sc, tree)["roots"][0]

    def test_copy_materializes_links(self):
        tree = self.stage()
        copied = os.path.join(tree, "stack", "linked.container")
        self.assertFalse(os.path.islink(copied))
        self.assertEqual(read(copied), read(self.real))
        self.assertEqual(os.readlink(os.path.join(tree, "stack", "masked.container")), "/dev/null")

    def test_even_a_link_planted_in_the_copy_is_not_followed(self):
        tree = os.path.join(self.tmp, "tree")
        os.makedirs(os.path.join(tree, "stack"))
        os.symlink(self.real, os.path.join(tree, "stack", "x.container"))
        self.ed["apply_to_tree"]({"files": [{"path": os.path.join(self.qdir, "stack", "x.container"),
                                             "content": "overwritten"}]}, self.qdir, tree)
        self.assertIn("alpine", read(self.real))

    def test_links_moves_and_directory_renames_are_refused(self):
        """T1, T2, L10: no write through a link or a linked directory; data moves and stack renames are refused
        by the host, whatever the client sends."""
        Failure, q = self.ed["Failure"], self.qdir
        os.makedirs(self.tmp + "/elsewhere/d")
        os.symlink(self.tmp + "/elsewhere/d", q + "/lnk")
        os.symlink("/dev/null", self.tmp + "/elsewhere/d/m.container")
        refused = {
            "symlink": {"files": [{"path": q + "/stack/linked.container", "original": "x", "content": "y"}]},
            "chmod would change": {"chmods": [{"path": q + "/stack/linked.container", "mode": "600"}]},
            "linked directories": {"unlinks": [q + "/lnk/m.container"]},
            "doesn't move app data": {"moves": [{"from": q + "/stack", "to": self.tmp + "/d"}]},
            "doesn't rename directories": {"renames": [{"from": q + "/stack", "to": q + "/stack2"}]},
            "Only disabling or enabling": {"renames": [{"from": q + "/stack/masked.container",
                                                        "to": q + "/stack/other.container"}]},
            "stays in its directory": {"renames": [{"from": q + "/stack/masked.container",
                                                    "to": q + "/masked.container.disabled"}]},
        }
        for why, extra in refused.items():
            change = dict({"label": "x", "files": []}, **extra)
            with self.assertRaisesRegex(Failure, why):
                self.ed["check_change"](change, q)
        self.ed["check_change"]({"label": "disable", "files": [], "renames": [
            {"from": q + "/stack/masked.container", "to": q + "/stack/masked.container.disabled"}]}, q)


class References(Env):
    """H3: everything a quadlet could use is managed, and clean-up removes nothing it can't account for."""

    NOGEN = {"services": {}, "parsed": {"unreadable": []}}

    def refs(self, generation=NOGEN, owner_note=None):
        ns = load("quadlet.py", "refs.py")
        if owner_note:
            ns["_owner_note"] = owner_note
        sc = ns["full_scan"]({"QUADLET_UNIT_DIRS": self.qdir, "HOME": os.environ["HOME"],
                              "XDG_RUNTIME_DIR": os.environ["XDG_RUNTIME_DIR"]})
        return ns, ns["quadlet_references"](sc, generation, self.qdir)

    def blocker(self, refs, kind, name, **kw):
        ed = load("quadlet.py", "refs.py", "edit.py")
        ed["podman_lines"] = lambda argv: []
        return ed["cleanup_blocker"](dict(kind=kind, name=name, **kw), refs)

    def test_references(self):
        q = self.qdir
        write(q + "/app/app.container", """
            [Container]
            Image=postgres:16
            Volume=app-data:/data
            Volume=./conf:/conf:Z
            Volume=db.volume:/db
            Mount=type=volume,source=mnt-vol,destination=/m
            Network=app-net
            Network=host
            Network=front.network
            """)
        write(q + "/app/db.volume", "[Volume]\nVolumeName=custom-db\n")
        write(q + "/app/front.network", "[Network]\n")
        write(q + "/app/app.container.d/10-extra.conf", "[Container]\nVolume=dropin-vol:/x\nNetwork=dropin-net\n")
        write(q + "/old/old.container.disabled", "[Container]\nImage=ghcr.io/x/old:1\nVolume=old-data:/d\n")
        write(q + "/held/h.container", "[Container]\nImage=docker.io/library/redis:7\n")
        write(q + "/held/h.container.d/hold.conf", "[Container]\nPull=never\n")
        write(q + "/app/app.container.before-edit-20261104T000000Z", "[Container]\nVolume=backup-only:/x\n")
        write(q + "/orphan.container.d/x.conf", "[Container]\nVolume=orphan-vol:/x\n")  # applies to nothing
        write(q + "/s/a.container", "[Container]\nImage=docker.io/x:1\nVolume=\nVolume=reset-but-counted:/r\n")
        _, refs = self.refs()
        self.assertLessEqual({"app-data", "custom-db", "mnt-vol", "dropin-vol", "old-data", "orphan-vol",
                              "reset-but-counted"}, set(refs["volumes"]))
        self.assertNotIn("backup-only", refs["volumes"])
        self.assertNotIn("./conf", refs["volumes"])
        self.assertLessEqual({"app-net", "systemd-front", "dropin-net"}, set(refs["networks"]))
        self.assertNotIn("host", refs["networks"])
        self.assertIn("docker.io/library/postgres:16", refs["images"])
        self.assertIn("ghcr.io/x/old:1", refs["images"])
        self.assertEqual(list(refs["heldImages"]), ["docker.io/library/redis:7"])
        self.assertEqual(refs["complete"], {"volumes": True, "networks": True, "images": True})

    def test_dropin_specifier_per_unit_and_patterns(self):
        write(self.qdir + "/s/a.container", "[Container]\nImage=docker.io/x:1\n")
        write(self.qdir + "/s/b.container", "[Container]\nImage=docker.io/x:1\n")
        write(self.qdir + "/s/container.d/10.conf", "[Container]\nVolume=%N-data:/d\nVolume=%H-cache:/c\n")
        _, refs = self.refs()
        self.assertLessEqual({"a-data", "b-data"}, set(refs["volumes"]))
        self.assertEqual(self.blocker(refs, "volume", "c-data"), None)
        self.assertIn("may use it", self.blocker(refs, "volume", "myhost-cache"))
        self.assertEqual(self.blocker(refs, "volume", "other"), None)

    def test_f5_specifiers_in_created_names(self):
        """F5a: VolumeName=%N-data creates data-volume-data (the volume service's %N) and app.service mounts
        app-data (quadlet copies the text into its command); both are protected, as is %p-net."""
        write(self.qdir + "/s/data.volume", "[Volume]\nVolumeName=%N-data\n")
        write(self.qdir + "/s/x.network", "[Network]\nNetworkName=%p-net\n")
        write(self.qdir + "/s/host.volume", "[Volume]\nVolumeName=%H-v\n")
        write(self.qdir + "/s/app.container", "[Container]\nImage=docker.io/x:1\nVolume=data.volume:/d\n"
                                              "Network=x.network\n")
        _, refs = self.refs()
        for name in ("data-volume-data", "app-data", "systemd-data"):
            self.assertRegex(self.blocker(refs, "volume", name), "^quadlet .* use", name)
        for name in ("x-network-net", "app-net", "systemd-x"):
            self.assertRegex(self.blocker(refs, "network", name), "^quadlet .* use", name)
        self.assertNotIn("%N-data", refs["volumes"])
        # an unknown specifier (%H) blocks only what it could match
        self.assertIn("may use it", self.blocker(refs, "volume", "myhost-v"))
        self.assertIsNone(self.blocker(refs, "volume", "myhost-w"))
        self.assertIsNone(self.blocker(refs, "volume", "other"))

    def test_f5_podman_args(self):
        """F5b: volumes and networks named in PodmanArgs=/GlobalArgs=, both spellings; what can't be read makes
        volumes and networks incomplete."""
        write(self.qdir + "/s/a.container", "[Container]\nImage=docker.io/x:1\n"
                                            "PodmanArgs=--volume pa-data:/data -v=pa2:/x --label x=1\n"
                                            "PodmanArgs=-vpa3:/y --mount type=volume,source=pa4,destination=/z\n"
                                            "PodmanArgs=--network=pa-net --net pa-net2,pa-net3:ip=10.0.0.2\n"
                                            "PodmanArgs=--volume ./bind:/b --network host -v %N-cache:/c\n")
        write(self.qdir + "/s/b.pod", "[Pod]\nGlobalArgs=--log-level=debug\nPodmanArgs=--network gl-net\n")
        _, refs = self.refs()
        self.assertEqual(refs["complete"], {"volumes": True, "networks": True, "images": True})
        for name in ("pa-data", "pa2", "pa3", "pa4", "a-cache"):
            self.assertRegex(self.blocker(refs, "volume", name), "^quadlet .* use", name)
        for name in ("pa-net", "pa-net2", "pa-net3", "gl-net"):
            self.assertRegex(self.blocker(refs, "network", name), "^quadlet .* use", name)
        self.assertNotIn("host", refs["networks"])
        self.assertNotIn("./bind", refs["volumes"])
        for bad in ("-itv x:/y", "--volume", '--volume "unbalanced:/x', "-v --rm"):
            write(self.qdir + "/s/a.container", "[Container]\nImage=docker.io/x:1\nPodmanArgs=%s\n" % bad)
            _, refs = self.refs()
            self.assertEqual(refs["complete"], {"volumes": False, "networks": False, "images": True}, bad)
            self.assertIn("not every quadlet file could be checked", self.blocker(refs, "volume", "anything"))

    def test_template_instance_resources_are_protected(self):
        write(self.qdir + "/s/web@.container", "[Container]\nImage=docker.io/x:1\n"
              "PodmanArgs=--volume data-%i:/data --mount type=volume,source=cache-%I,destination=/cache\n"
              "PodmanArgs=--network net-%i\nVolume=%N-state:/state\n")
        _, refs = self.refs()
        for kind, names in (("volume", ["data-one", "data-two", "cache-one", "web@one-state"]),
                            ("network", ["net-one", "net-two"])):
            for name in names:
                self.assertIn("may use it", self.blocker(refs, kind, name), name)
        self.assertIsNone(self.blocker(refs, "volume", "unrelated"))
        # A concrete instance still expands exactly.
        write(self.qdir + "/s/worker@one.container", "[Container]\nPodmanArgs=-v job-%i:/data\n")
        _, refs = self.refs()
        self.assertIn("job-one", refs["volumes"])
        self.assertIsNone(self.blocker(refs, "volume", "job-two"))

    KUBE_STATES = {
        "enabled": lambda q: write(q + "/k/pod.kube", "[Kube]\nYaml=pod.yaml\n"),
        "disabled": lambda q: write(q + "/k/pod.kube.disabled", "[Kube]\nYaml=pod.yaml\n"),
        # 0k/pod.kube (a mask) claims the name first; k/pod.kube is the shadowed copy
        "shadowed": lambda q: (os.makedirs(q + "/0k", exist_ok=True), os.symlink("/dev/null", q + "/0k/pod.kube"),
                               write(q + "/k/pod.kube", "[Kube]\nYaml=pod.yaml\n")),
    }

    def test_kube_unit_blocks_volume_and_image_cleanup_only(self):
        """KUBE-SCOPE: a .kube unit, in any state, blocks removing volumes and images; its YAML is never read."""
        for state, make in self.KUBE_STATES.items():
            shutil.rmtree(self.qdir)
            os.makedirs(self.qdir)
            write(self.qdir + "/app/app.container", "[Container]\nImage=docker.io/x:1\nNetwork=app-net\n")
            make(self.qdir)
            write(self.qdir + "/k/pod.yaml", "spec:\n  volumes: [{persistentVolumeClaim: {claimName: x}}]\n")
            os.chmod(self.qdir + "/k/pod.yaml", 0)  # never opened, so never a problem
            try:
                ns, refs = self.refs()
            finally:
                os.chmod(self.qdir + "/k/pod.yaml", 0o644)
            self.assertEqual(refs["complete"], {"volumes": True, "networks": True, "images": True}, state)
            self.assertIn("k/pod.kube", " ".join(refs["kube"]), state)
            for kind, name in (("volume", "orphan-vol"), ("image", "0123456789ab")):
                why = self.blocker(refs, kind, name, names=["docker.io/library/caddy:2"]) if kind == "image" else \
                    self.blocker(refs, kind, name)
                self.assertRegex(why, r"Kube units are present \(.*k/pod\.kube.*\)\. Their YAML isn't inspected, "
                                      r"so removing %ss can't be proven safe" % kind, state)
            self.assertIsNone(self.blocker(refs, "network", "orphan-net"), state)
            self.assertIn("app.container", self.blocker(refs, "network", "app-net"))
            self.assertIsNone(self.blocker(refs, "container", "leftover"), state)
        shutil.rmtree(self.qdir + "/k")
        shutil.rmtree(self.qdir + "/0k")
        _, refs = self.refs()
        self.assertEqual(refs["kube"], [])
        self.assertIsNone(self.blocker(refs, "volume", "orphan-vol"))

    @unittest.skipIf(os.getuid() == 0, "root reads everything")
    def test_unreadable_files_and_own_directories_are_incomplete(self):
        write(self.qdir + "/a/a.container", "[Container]\nImage=docker.io/x:1\n")
        os.chmod(self.qdir + "/a/a.container", 0)
        try:
            self.assertFalse(self.refs()[1]["complete"]["volumes"])
        finally:
            os.chmod(self.qdir + "/a/a.container", 0o644)
        os.makedirs(self.qdir + "/a/data")
        os.chmod(self.qdir + "/a/data", 0)
        try:
            _, refs = self.refs()
            self.assertFalse(refs["complete"]["networks"])
            # owned by another UID (sub-UID data): a note, if podman reports it too
            note = lambda e: True
            gen = {"services": {}, "parsed": {"unreadable": [(self.qdir + "/a/data", "permission denied")]}}
            _, refs = self.refs(gen, owner_note=note)
            self.assertTrue(refs["complete"]["volumes"])
            self.assertIn("owned by uid", refs["notes"][0])
            _, refs = self.refs(owner_note=note)  # podman didn't report it: can't be sure
            self.assertFalse(refs["complete"]["volumes"])
            # drop-in lookups through it (a/data/a.container.d) aren't drop-in errors of a.container (D2),
            # unless we own the directory
            ns = load("quadlet.py")
            roots = [{"path": self.qdir, "users": False}]
            u = [x for x in ns["scan"](roots, ns["base_context"]())["units"] if x["name"] == "a.container"][0]
            self.assertIn(self.qdir + "/a/data/a.container.d", [e["dir"] for e in u["dropinDirErrors"]])
            ns["_owner_note"] = note
            u = [x for x in ns["scan"](roots, ns["base_context"]())["units"] if x["name"] == "a.container"][0]
            self.assertEqual(u["dropinDirErrors"], [])
        finally:
            os.chmod(self.qdir + "/a/data", 0o755)

    def test_cleanup_refuses_referenced_volume_without_calling_rm(self):
        write(self.qdir + "/app/app.container", "[Container]\nImage=x\nVolume=app-data:/data\n")
        ed = load("quadlet.py", "refs.py", "edit.py")
        ed["manager_env"] = lambda: {"QUADLET_UNIT_DIRS": self.qdir, "HOME": os.environ["HOME"],
                                     "XDG_RUNTIME_DIR": os.environ["XDG_RUNTIME_DIR"]}
        ed["real_generation"] = lambda menv, sc: self.NOGEN
        calls = []
        ed["run"] = lambda argv, **kw: (calls.append(argv), (0, "", ""))[1]
        ed["podman_lines"] = lambda argv: []
        ed["emit"] = lambda obj: None
        res = ed["op_cleanup"]({"items": [{"kind": "volume", "name": "app-data", "label": "app-data", "key": "v:app-data"},
                                          {"kind": "network", "name": "free-net", "label": "free-net", "key": "n:free-net"},
                                          {"kind": "image", "name": "abc", "names": ["docker.io/y:1"], "label": "y"}]})
        self.assertEqual([f["label"] for f in res["failed"]], ["volume app-data"])
        # the dialog drops what was removed by these keys, so only the removed items' keys come back
        # (the image carries no key, so it is in removed but not in removedKeys)
        self.assertEqual(res["removedKeys"], ["n:free-net"])
        self.assertIn("app/app.container", res["failed"][0]["message"])
        self.assertNotIn(["podman", "volume", "rm", "--", "app-data"], calls)
        self.assertIn(["podman", "network", "rm", "--", "free-net"], calls)
        # A11: never forced
        self.assertFalse(any(a in ("-f", "--force") for c in calls for a in c))
        # without the generator's view nothing but containers can go
        ed["real_generation"] = lambda menv, sc: (_ for _ in ()).throw(ed["Failure"]("no generator"))
        calls.clear()
        res = ed["op_cleanup"]({"items": [{"kind": "network", "name": "free-net", "label": "free-net"}]})
        self.assertEqual(calls, [])

    def test_cleanup_removes_a_duplicated_item_once(self):
        ed = load("quadlet.py", "refs.py", "edit.py")
        ed["manager_env"] = lambda: {"QUADLET_UNIT_DIRS": self.qdir, "HOME": os.environ["HOME"],
                                     "XDG_RUNTIME_DIR": os.environ["XDG_RUNTIME_DIR"]}
        ed["real_generation"] = lambda menv, sc: self.NOGEN
        calls = []

        def run(argv, **kw):
            # podman refuses the second removal of the same image
            if argv in calls:
                return 1, "", "Error: abc: image not known"
            calls.append(argv)
            return 0, "", ""
        ed["run"] = run
        ed["podman_lines"] = lambda argv: []
        ed["emit"] = lambda obj: None
        img = {"kind": "image", "name": "abc", "names": ["docker.io/y:1"], "label": "y", "key": "i:abc"}
        res = ed["op_cleanup"]({"items": [img, dict(img), dict(img, key="i:names:docker.io/y:1"),
                                          {"kind": "network", "name": "n", "label": "n", "key": "n:n"},
                                          {"kind": "network", "name": "n", "label": "n", "key": "n:n"}]})
        self.assertEqual(calls, [["podman", "image", "rm", "--", "docker.io/y:1"], ["podman", "network", "rm", "--", "n"]])
        self.assertEqual(res["failed"], [])
        self.assertEqual(res["removed"], ["image y", "network n"])
        self.assertEqual(res["removedKeys"], ["i:abc", "i:names:docker.io/y:1", "n:n"])

    def test_unmanaged_images_with_one_id_are_merged(self):
        ns = load("quadlet.py", "refs.py", "helper.py")
        e = lambda iid, names, used=(), dangling=False, size=None: {  # noqa: E731
            "id": iid, "names": list(names), "dangling": dangling or not names, "size": size, "created": None,
            "intermediate": not names and not dangling, "usedBy": list(used)}
        out = ns["dedupe_images"]([e("abc", ["docker.io/y:1"], ["c1"], size=10), e("abc", ["docker.io/y:1", "docker.io/y:2"], ["c1", "c2"]),
                                   e("", []), e("", []), e("def", [], dangling=True), e("def", ["docker.io/z:1"])])
        self.assertEqual([i["id"] for i in out], ["abc", "", "", "def"])
        self.assertEqual(out[0]["names"], ["docker.io/y:1", "docker.io/y:2"])
        self.assertEqual(out[0]["usedBy"], ["c1", "c2"])
        self.assertEqual(out[0]["size"], 10)
        self.assertFalse(out[0]["dangling"])
        # named through the other entry: no longer dangling
        self.assertEqual(out[3]["names"], ["docker.io/z:1"])
        self.assertFalse(out[3]["dangling"])
        self.assertFalse(out[3]["intermediate"])

    def test_quadlet_anonymous_volumes_are_not_unmanaged(self):
        import io
        write(self.qdir + "/app/app.container", "[Container]\nImage=docker.io/x:1\n")
        write(self.qdir + "/app/job.container", "[Container]\nImage=docker.io/x:1\n")
        ns = load("quadlet.py", "refs.py", "helper.py")
        ns["manager_env"] = lambda: {"QUADLET_UNIT_DIRS": self.qdir, "HOME": os.environ["HOME"],
                                     "XDG_RUNTIME_DIR": os.environ["XDG_RUNTIME_DIR"]}
        ns["real_generation"] = lambda menv, sc: self.NOGEN
        ns["live_generation"] = lambda menv, sc=None: {"dir": "/x", "services": {}, "orphans": []}
        ns["systemd_show"] = lambda services: {}

        def run(argv, timeout=60):
            if argv[:4] == ["podman", "ps", "-a", "--format"]:
                return 0, json.dumps([
                    {"Names": ["app"], "Id": "aaaa111122223333", "State": "running", "Status": "Up",
                     "Image": "docker.io/x:1", "ImageID": "img111122223333", "Created": 1,
                     "Labels": {"PODMAN_SYSTEMD_UNIT": "app.service"}},
                    {"Names": ["job"], "Id": "cccc111122223333", "State": "exited", "Status": "Exited (0)",
                     "Image": "docker.io/x:1", "ImageID": "img111122223333", "Created": 1,
                     "Labels": {"PODMAN_SYSTEMD_UNIT": "job.service"}},
                    {"Names": ["stray"], "Id": "bbbb111122223333", "State": "running", "Status": "Up",
                     "Image": "docker.io/y:1", "ImageID": "img222233334444", "Created": 1,
                     "Labels": {}},
                    {"Names": ["nomounts"], "Id": "dddd111122223333", "State": "exited", "Status": "Exited (0)",
                     "Image": "docker.io/y:1", "ImageID": "img222233334444", "Created": 1,
                     "Labels": {}},
                ]), ""
            if argv[:3] == ["podman", "container", "inspect"]:
                lines = [
                    "aaaa111122223333\t" + json.dumps([
                        {"Type": "volume", "Name": "3e1a5c56972cdeadbeef", "Destination": "/var/backups"},
                        {"Type": "volume", "Name": "stray-named", "Destination": "/extra"},
                        {"Type": "volume", "Name": "older-podman-vol", "Destination": "/legacy"},
                        {"Type": "bind", "Name": "", "Destination": "/etc/localtime"},
                    ]),
                    "cccc111122223333\t" + json.dumps([
                        {"Type": "volume", "Name": "eeee2222333344445555", "Destination": "/var/work"},
                    ]),
                    "bbbb111122223333\t" + json.dumps([
                        {"Type": "volume", "Name": "9f8e7d6c5b4a00001111", "Destination": "/tmp/data"},
                    ]),
                    "dddd111122223333\tnull",
                    "malformed-line-without-tab",
                    "ffff0000\t{not-json",
                ]
                return 0, "\n".join(lines) + "\n", ""
            if argv[:3] == ["podman", "volume", "ls"]:
                return 0, json.dumps([
                    {"Name": "3e1a5c56972cdeadbeef", "Anonymous": True, "CreatedAt": "2026-11-23T20:00:00Z"},
                    {"Name": "eeee2222333344445555", "Anonymous": True, "CreatedAt": "2026-11-23T20:00:00Z"},
                    {"Name": "9f8e7d6c5b4a00001111", "Anonymous": True, "CreatedAt": "2026-11-23T20:00:00Z"},
                    {"Name": "0000orphan0000111122", "Anonymous": True, "CreatedAt": "2026-11-23T19:00:00Z"},
                    {"Name": "stray-named", "Anonymous": False, "CreatedAt": "2026-11-23T20:00:00Z"},
                    {"Name": "older-podman-vol", "CreatedAt": "2026-11-23T20:00:00Z"},
                ]), ""
            if argv[:2] == ["podman", "images"] or argv[:3] == ["podman", "network", "ls"]:
                return 0, "[]", ""
            return 0, "", ""

        ns["run"] = run
        out = io.StringIO()
        ns["sys"] = type("fakesys", (), {"stdout": out, "argv": ["helper"]})
        ns["main"]()
        inv = json.loads(out.getvalue())
        unmanaged_vols = {v["name"]: v for v in inv["unmanaged"]["volumes"]}
        self.assertNotIn("3e1a5c56972cdeadbeef", unmanaged_vols)
        self.assertNotIn("eeee2222333344445555", unmanaged_vols)
        self.assertEqual(unmanaged_vols["9f8e7d6c5b4a00001111"]["usedBy"], ["stray"])
        self.assertEqual(unmanaged_vols["0000orphan0000111122"]["usedBy"], [])
        self.assertEqual(unmanaged_vols["stray-named"]["usedBy"], ["app"])
        # missing Anonymous field fails safe and stays visible on Unmanaged
        self.assertEqual(unmanaged_vols["older-podman-vol"]["usedBy"], ["app"])
        app_unit = [u for u in inv["units"] if u["name"] == "app"][0]
        self.assertEqual(app_unit["container"]["anonymousVolumes"],
                         [{"name": "3e1a5c56972cdeadbeef", "destination": "/var/backups"}])


class Lock(Env):
    """#8: one change at a time per user."""

    def test_second_holder_is_refused(self):
        ed = load("quadlet.py", "refs.py", "edit.py")
        child = subprocess.Popen([sys.executable, "-c", textwrap.dedent("""
            import fcntl, os, sys, time
            fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            os.write(fd, b"updating images, since 12:00:00 UTC")
            print("locked", flush=True)
            time.sleep(30)
            """), ed["lock_path"]()], stdout=subprocess.PIPE, universal_newlines=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), "locked")
            with self.assertRaisesRegex(ed["Failure"], "Another change is in progress.*updating images"):
                with ed["host_lock"]("test"):
                    pass
        finally:
            child.kill()
            child.wait()
            if child.stdout:
                child.stdout.close()
        with ed["host_lock"]("test"):
            with ed["host_lock"]("nested"):  # re-entrant: update.py calls op_apply
                pass


class FailClosed(Env):
    """#14: a generator that crashes or times out is not a clean validation."""

    def fake_generator(self, script):
        path = os.path.join(self.tmp, "gen-quadlet")
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + script + "\n")
        os.chmod(path, 0o755)
        return path

    def test_generator_failure_without_file_errors_raises(self):
        ed = load("quadlet.py", "refs.py", "edit.py")
        staged = {"roots": [self.qdir], "prefixes": [(self.qdir, "r0:")]}
        ed["GENERATORS"] = (self.fake_generator("echo 'panic: runtime error' >&2; exit 2"),)
        os.makedirs(os.path.join(self.tmp, "out"))
        with self.assertRaisesRegex(ed["Failure"], "could not run"):
            ed["generate_staged"](staged, os.path.join(self.tmp, "out"))
        ed["GENERATORS"] = (self.fake_generator("echo 'something odd' >&2; exit 1"),)
        with self.assertRaisesRegex(ed["Failure"], "could not run"):
            ed["generate_staged"](staged, os.path.join(self.tmp, "out"))

    def test_file_errors_are_diagnostics(self):
        ed = load("quadlet.py", "refs.py", "edit.py")
        staged = {"roots": [self.qdir], "prefixes": [(self.qdir, "r0:")]}
        ed["GENERATORS"] = (self.fake_generator(
            "echo 'quadlet-generator[1]: converting \"a.container\": unsupported key' >&2; "
            "echo 'quadlet-generator[1]: error loading \"%s/b.container\", key file does not start with a group' >&2; "
            "echo 'quadlet-generator[1]: processing encountered some errors' >&2; exit 1" % self.qdir),)
        os.makedirs(os.path.join(self.tmp, "out"))
        g = ed["generate_staged"](staged, os.path.join(self.tmp, "out"))
        self.assertEqual(sorted(g["errors"]), [("convert", "a.container", "unsupported key"),
                                               ("load", "r0:b.container", "key file does not start with a group")])

    def fake_analyze(self, script):
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(bindir, exist_ok=True)
        with open(os.path.join(bindir, "systemd-analyze"), "w") as f:
            f.write("#!/bin/sh\n" + script + "\n")
        os.chmod(os.path.join(bindir, "systemd-analyze"), 0o755)
        os.environ["PATH"] = bindir + os.pathsep + os.environ.get("PATH", "")

    def test_verify_fails_closed(self):
        ed = load("quadlet.py", "refs.py", "edit.py")
        out = os.path.join(self.tmp, "out")
        os.makedirs(out)
        canary = 'for a in "$@"; do case "$a" in *canary*) echo "$a:3: Unknown key \'CockpitQuadletsCanary\' in section [Service], ignoring." >&2;; esac; done; '
        self.fake_analyze(canary + "exit 1")  # failed, said nothing about our units
        with self.assertRaisesRegex(ed["Failure"], "without naming"):
            ed["verify"]([out + "/a.service"], out)
        self.fake_analyze("kill -SEGV $$")
        with self.assertRaisesRegex(ed["Failure"], "could not run"):
            ed["verify"]([out + "/a.service"], out)
        self.fake_analyze(canary + "echo 'Unit b.service not found.' >&2; echo \"$3:3: Unknown key\" >&2; exit 1")
        r = ed["verify"]([out + "/a.service"], out)
        self.assertEqual(r["file"], {"a.service: Unknown key"})
        self.assertEqual(r["foreign"], {"Unit b.service not found."})

    def test_verify_m1_manager_failure_is_never_baseline(self):
        """M1: a manager that can't start fails both runs; that must not cancel out as 'existing'."""
        ed = load("quadlet.py", "refs.py", "edit.py")
        out = os.path.join(self.tmp, "out")
        os.makedirs(out)
        canary = 'for a in "$@"; do case "$a" in *canary*) echo "$a:3: Unknown key \'CockpitQuadletsCanary\' in section [Service], ignoring." >&2;; esac; done; '
        self.fake_analyze(canary + "echo 'Failed to initialize manager: Permission denied' >&2; exit 1")
        with self.assertRaisesRegex(ed["Failure"], "test manager"):
            ed["verify"]([out + "/a.service"], out)
        # even next to a line that names the unit
        self.fake_analyze(canary + "echo \"$3:3: bad\" >&2; echo 'Failed to set up special file system' >&2; exit 1")
        with self.assertRaisesRegex(ed["Failure"], "test manager"):
            ed["verify"]([out + "/a.service"], out)
        # no canary warning: it didn't parse what we gave it
        self.fake_analyze("exit 0")
        with self.assertRaisesRegex(ed["Failure"], "self-test"):
            ed["verify"]([out + "/a.service"], out)
        # a.service: lines attribute; a private runtime dir each run, removed afterwards
        self.fake_analyze(canary + "echo \"a.service: Failed to create a.service/start: Unit dep.service not found. $XDG_RUNTIME_DIR\" >&2; "
                          "echo \"$XDG_RUNTIME_DIR\" > %s/rt; exit 1" % self.tmp)
        r = ed["verify"]([out + "/a.service"], out)
        self.assertEqual(r["unit"], {"a.service: Failed to create a.service/start: Unit dep.service not found. $XDG_RUNTIME_DIR"})
        rt = read(self.tmp + "/rt").strip()
        self.assertNotEqual(rt, os.environ["XDG_RUNTIME_DIR"])
        self.assertFalse(os.path.exists(rt))
        self.assertEqual([n for n in os.listdir(out) if "canary" in n], [])

    def test_f7_unexplained_failure_next_to_a_unit_diagnostic_fails(self):
        """F7: exit 1 with a line about our unit and an internal failure about no unit: the failure could be
        why it exited 1, so the result can't be trusted, whatever is attributed; also identical in both runs."""
        ed = load("quadlet.py", "refs.py", "edit.py")
        out = os.path.join(self.tmp, "out")
        os.makedirs(out)
        canary = 'for a in "$@"; do case "$a" in *canary*) echo "$a:3: Unknown key \'CockpitQuadletsCanary\' in section [Service], ignoring." >&2;; esac; done; '
        self.fake_analyze(canary + "echo \"$3:3: Unknown key 'X' in section [Service], ignoring.\" >&2; "
                                   "echo 'Assertion failed: something internal went wrong' >&2; exit 1")
        with self.assertRaisesRegex(ed["Failure"], "output that is about no unit"):
            ed["verify"]([out + "/a.service"], out)
        # known chatter doesn't count, and with exit 0 nothing about no unit matters
        self.fake_analyze(canary + "echo \"$3:3: Unknown key 'X' in section [Service], ignoring.\" >&2; "
                                   "echo 'Running in user mode.' >&2; exit 1")
        self.assertEqual(ed["verify"]([out + "/a.service"], out)["file"], {"a.service: Unknown key 'X' in section [Service], ignoring."})
        self.fake_analyze(canary + "echo 'something odd' >&2; exit 0")
        self.assertEqual(ed["verify"]([out + "/a.service"], out)["manager"], set())

    def test_verify_foreign_lines_never_attribute(self):
        ed = load("quadlet.py", "refs.py", "edit.py")
        out = os.path.join(self.tmp, "out")
        os.makedirs(out)
        canary = 'for a in "$@"; do case "$a" in *canary*) echo "$a:3: Unknown key \'CockpitQuadletsCanary\' in section [Service], ignoring." >&2;; esac; done; '
        self.fake_analyze(canary + "echo 'other.service: Failed to start' >&2; echo '/usr/lib/systemd/user/x.service:3: bad' >&2; exit 1")
        with self.assertRaisesRegex(ed["Failure"], "without naming"):
            ed["verify"]([out + "/a.service"], out)



GENERATOR = "/usr/libexec/podman/quadlet" if os.access("/usr/libexec/podman/quadlet", os.X_OK) else None
CANARY = ('for a in "$@"; do case "$a" in *canary*) echo "$a:3: Unknown key '
          '\'CockpitQuadletsCanary\' in section [Service], ignoring." >&2;; esac; done; ')


@unittest.skipUnless(GENERATOR, "needs podman's quadlet generator")
class Validation(Env):
    """H2, H7, D1: validation compares before, after and the live manager; apply re-checks all of it."""

    def setUp(self):
        super().setUp()
        self.other = os.path.join(self.tmp, "etc-users")
        os.makedirs(self.other)
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "systemd-analyze"), "w") as f:
            f.write("#!/bin/sh\n" + CANARY + "exit 0\n")
        os.chmod(os.path.join(bindir, "systemd-analyze"), 0o755)
        os.environ["PATH"] = bindir + os.pathsep + os.environ.get("PATH", "")
        self.calls = []
        self.live = {"dir": "/nonexistent", "services": {}}
        self.closure = {}
        self.active = set()

    def ed(self, roots=None):
        ed = load("quadlet.py", "refs.py", "edit.py")
        ed["GENERATORS"] = (GENERATOR,)
        roots = roots or [self.qdir, self.other]
        ed["manager_env"] = lambda: {"QUADLET_UNIT_DIRS": ":".join(roots), "HOME": os.environ["HOME"],
                                     "XDG_RUNTIME_DIR": os.environ["XDG_RUNTIME_DIR"]}
        ed["live_generation"] = lambda menv, sc=None: json.loads(json.dumps(self.live))
        real_run = ed["run"]

        def fake_run(argv, **kw):
            if argv[0] in (GENERATOR, "systemd-analyze") or argv[:2] == ["podman", "secret"]:
                return real_run(argv, **kw) if argv[0] != "podman" else (1, "", "")
            self.calls.append(argv)
            if argv[:3] == ["systemctl", "--user", "start"]:
                self.active.update(a for a in argv[4:] if a not in self.fail_start)
                return (1, "", "start failed") if set(argv[4:]) & self.fail_start else (0, "", "")
            if argv[:3] == ["systemctl", "--user", "stop"]:
                self.active.difference_update(argv[4:])
            return 0, "", ""
        self.fail_start = set()
        ed["run"] = fake_run

        def show(names, props):
            out = {}
            for n in names:
                d = {"Id": n, "ActiveState": "active" if n in self.active else "inactive"}
                d["RequiredBy"] = " ".join(self.closure.get(n, []))
                out[n] = d
            return out
        ed["show_units"] = show
        ed["emit"] = lambda obj: None
        return ed

    def unit(self, rel, text, root=None):
        write(os.path.join(root or self.qdir, rel), text)
        return os.path.join(root or self.qdir, rel)

    def change(self, files=(), **kw):
        c = {"label": "edit", "files": [{"path": p, "original": read(p) if os.path.exists(p) else None,
                                         "content": content} for p, content in files]}
        c.update(kw)
        return c

    def test_fix_one_file_while_another_stays_broken(self):
        a = self.unit("a/a.container", "[Container]\nImage=docker.io/x:1\nPorts=1\n")
        self.unit("b/b.container", "[Container\nImage=docker.io/x:1\n")
        self.unit("b/b2.container", "[Container]\nImage=docker.io/x:1\n")
        v = self.ed()["op_validate"](self.change([(a, "[Container]\nImage=docker.io/x:1\nPublishPort=1\n")]))
        self.assertTrue(v["ok"], v["errors"])
        self.assertEqual([f["file"] for f in v["fixed"]], ["a/a.container"])
        existing = [e for e in v["existing"] if e["file"] == "b/b.container"]
        self.assertEqual(len(existing), 1)
        self.assertIn("podman skips b2.service", existing[0]["message"])
        self.assertEqual(v["services"], {a: "a.service"})

    def test_breaking_a_file_loses_its_siblings(self):
        a = self.unit("a/a.container", "[Container]\nImage=docker.io/x:1\n")
        self.unit("a/sib.container", "[Container]\nImage=docker.io/x:1\n")
        v = self.ed()["op_validate"](self.change([(a, "[Container\nImage=docker.io/x:1\n")]))
        self.assertFalse(v["ok"])
        msgs = " ".join(e["message"] for e in v["errors"])
        self.assertIn("sib.service would be lost", msgs)
        self.assertIn("a.service would be lost", msgs)

    def test_broken_higher_copy_substitutes_the_lower(self):
        x = self.unit("x.container", "[Container]\nImage=docker.io/x:high\n")
        self.unit("x.container", "[Container]\nImage=docker.io/x:low\n", root=self.other)
        v = self.ed()["op_validate"](self.change([(x, "[Container\n")]))
        self.assertFalse(v["ok"])
        self.assertTrue(any("instead of" in e["message"] for e in v["errors"]), v["errors"])

    def test_f2_written_dropins_touch_the_units_they_apply_to(self):
        """F2: editing a drop-in (own or shared) through the Edit dialog validates and checks every unit it
        applies to, before and after; a change nothing in the file operations explains still blocks."""
        a = self.unit("s/a.container", "[Container]\nImage=docker.io/x:1\n")
        b = self.unit("s/b.container", "[Container]\nImage=docker.io/x:1\n")
        own = self.unit("s/a.container.d/override.conf", "[Container]\nLabel=a=1\n")
        shared = self.unit("s/container.d/10.conf", "[Container]\nLabel=s=1\n")
        ed = self.ed()
        c = self.change([(own, "[Container]\nLabel=a=2\n")])
        v = ed["op_validate"](c)
        self.assertTrue(v["ok"], v["errors"])
        self.assertEqual(v["services"], {a: "a.service"})
        self.assertEqual(v["viaDropins"], ["a.service"])
        c["fingerprint"] = v["fingerprint"]
        ed["op_apply"](c)
        self.assertIn("a=2", read(own))
        v = ed["op_validate"](self.change([(shared, "[Container]\nLabel=s=2\n")]))
        self.assertTrue(v["ok"], v["errors"])
        self.assertEqual(v["services"], {a: "a.service", b: "b.service"})
        self.assertEqual(v["viaDropins"], ["a.service", "b.service"])
        # a new prefix drop-in (in the after tree only), and removing one (in the before tree only)
        self.unit("p/web-a.container", "[Container]\nImage=docker.io/x:1\n")
        v = ed["op_validate"](self.change([(self.qdir + "/p/web-.container.d/new.conf", "[Container]\nLabel=n=1\n")]))
        self.assertTrue(v["ok"], v["errors"])
        self.assertEqual(v["viaDropins"], ["web-a.service"])
        v = ed["op_validate"](self.change([(shared, None)]))  # a type drop-in: every .container, every directory
        self.assertTrue(v["ok"], v["errors"])
        self.assertEqual(v["viaDropins"], ["a.service", "b.service", "web-a.service"])
        # a service that changes through something the change doesn't write still blocks
        n = self.unit("n/front.network", "[Network]\nNetworkName=one\n")
        self.unit("n/web.container", "[Container]\nImage=docker.io/x:1\nNetwork=front.network\n")
        v = ed["op_validate"](self.change([(n, "[Network]\nNetworkName=two\n")]))
        self.assertFalse(v["ok"])
        self.assertIn("this change also changes web.service", " ".join(e["message"] for e in v["errors"]))

    def test_hold_expectation_checked_against_the_generator(self):
        a = self.unit("a/a.container", "[Container]\nImage=docker.io/x:1\n")
        self.unit("a/a.container.d/zz.conf", "[Container]\nPull=always\n")
        v = self.ed()["op_validate"](self.change([(a, "[Container]\nImage=docker.io/x:1\nPull=never\n")],
                                                 op={"kind": "hold", "units": [a]}))
        self.assertFalse(v["ok"])
        self.assertIn("Pull= would be 'always', not never", " ".join(e["message"] for e in v["errors"]))

    def test_hold_needs_a_unit_podman_runs_and_reads_like_this_page(self):
        """Sol 9: hold/unhold/pin only on an enabled unit whose reading the generator confirms."""
        a = self.unit("a/a.container", "[Container]\nImage=docker.io/x:1\n")
        low = self.unit("b/a.container", "[Container]\nImage=docker.io/x:1\n")  # shadowed by a/a.container
        ed = self.ed()
        held = "[Container]\nImage=docker.io/x:1\nPull=never\n"
        v = ed["op_validate"](self.change([(a, held)], op={"kind": "hold", "units": [a]}))
        self.assertTrue(v["ok"], v["errors"])
        v = ed["op_validate"](self.change([(low, held)], op={"kind": "hold", "units": [low]}))
        self.assertFalse(v["ok"])
        self.assertIn("not a unit podman runs (shadowed)", " ".join(e["message"] for e in v["errors"]))
        # podman's X-block disagreeing with the resolver (simulated): refused, also in apply
        ed["cross_check"] = lambda u, text: "mismatch"
        v = ed["op_validate"](self.change([(a, held)], op={"kind": "hold", "units": [a]}))
        self.assertIn("differs from this page's", " ".join(e["message"] for e in v["errors"]))
        c = self.change([(a, held)], op={"kind": "hold", "units": [a]})
        c["fingerprint"] = ed["fingerprint"](ed["full_scan"](ed["manager_env"]()))
        with self.assertRaisesRegex(ed["Failure"], "Nothing was changed: podman's reading of a/a.container"):
            ed["op_apply"](c)
        self.assertEqual(read(a), "[Container]\nImage=docker.io/x:1\n")

    def test_t3_hold_unhold_pin_edit_only_the_unit_file(self):
        """T3: a drop-in that sets the key decides, so the operation is refused (validation and apply), and no
        file other than the unit file may be written, whatever the client sends."""
        a = self.unit("s/a.container", "[Container]\nImage=docker.io/x:1\n")
        typ = self.unit("s/container.d/10.conf", "[Container]\nPull=always\n")
        ed = self.ed()
        held = "[Container]\nImage=docker.io/x:1\nPull=never\n"
        hold = self.change([(a, held)], op={"kind": "hold", "units": [a]}, label="hold")
        v = ed["op_validate"](hold)
        self.assertFalse(v["ok"])
        self.assertIn("Pull= of s/a.container is set in the drop-in %s" % typ, " ".join(e["message"] for e in v["errors"]))
        hold["fingerprint"] = v["fingerprint"]
        with self.assertRaisesRegex(ed["Failure"], "Nothing was changed: Pull= of s/a.container is set in the drop-in"):
            ed["op_apply"](hold)
        self.assertEqual(read(a), "[Container]\nImage=docker.io/x:1\n")
        os.unlink(typ)
        # the old way: our own hold drop-in
        own = self.qdir + "/s/a.container.d/zz-cockpit-quadlets-hold.conf"
        v = ed["op_validate"](self.change([(own, "[Container]\nPull=never\n")], op={"kind": "hold", "units": [a]},
                                          label="hold"))
        self.assertIn("isn't one of the unit files this hold changes", " ".join(e["message"] for e in v["errors"]))
        # unhold: Pull=never from an own drop-in stays effective
        self.unit("s/a.container", held)
        self.unit("s/a.container.d/h.conf", "[Container]\nPull=never\n")
        v = ed["op_validate"](self.change([(a, "[Container]\nImage=docker.io/x:1\n")], op={"kind": "unhold", "units": [a]},
                                          label="unhold"))
        self.assertIn("is set in the drop-in", " ".join(e["message"] for e in v["errors"]))
        # pin: Image= in a prefix drop-in
        p = self.unit("p/web-a.container", "[Container]\nImage=docker.io/x:1\n")
        self.unit("p/web-.container.d/img.conf", "[Container]\nImage=docker.io/x:1\n")
        v = ed["op_validate"](self.change([(p, "[Container]\nImage=docker.io/x:2\n")], label="pin-update",
                                          op={"kind": "pin", "units": [p], "images": {p: "docker.io/x:2"}}))
        self.assertIn("Image= of p/web-a.container is set in the drop-in", " ".join(e["message"] for e in v["errors"]))
        # the unit file alone: fine
        ok = self.unit("o/o.container", "[Container]\nImage=docker.io/x:1\nPull=always\n")
        v = ed["op_validate"](self.change([(ok, "[Container]\nImage=docker.io/x:1\nPull=never\n")], label="hold",
                                          op={"kind": "hold", "units": [ok]}))
        self.assertTrue(v["ok"], v["errors"])

    def test_pending_unload_needs_exact_ack(self):
        a = self.unit("a/a.container", "[Container]\nImage=docker.io/x:1\nPorts=1\n")
        self.unit("b/b.container", "[Container\nImage=docker.io/x:1\n")  # broken outside, no reload since
        self.live["services"] = {"b.service": {"loaded": "loaded", "active": "active", "key": "r0:b/b.container",
                                               "source": self.qdir + "/b/b.container", "needReload": True,
                                               "text": None}}
        ed = self.ed()
        c = self.change([(a, "[Container]\nImage=docker.io/x:1\nPublishPort=1\n")])
        v = ed["op_validate"](c)
        self.assertEqual([p["service"] for p in v["pendingUnloads"]], ["b.service"])
        self.assertIn("can't be stopped cleanly", v["pendingUnloads"][0]["consequence"])
        self.assertIn("b/b.container", v["pendingUnloads"][0]["source"])
        c["fingerprint"] = v["fingerprint"]
        c["stop"] = ["a.service"]
        self.active = {"a.service"}
        mtime = os.stat(a).st_mtime_ns
        with self.assertRaisesRegex(ed["Failure"], "state changed since the review.*Nothing was changed"):
            ed["op_apply"](c)
        # F4: refused before anything: no stop, no write, no reload
        self.assertEqual(self.calls, [])
        self.assertEqual(os.stat(a).st_mtime_ns, mtime)
        self.assertEqual([f for f in os.listdir(self.qdir + "/a") if ".before-" in f], [])
        del c["stop"]
        c["ack"] = {"unloads": ["b.service"], "switches": []}
        ed["op_apply"](c)
        self.assertIn("PublishPort=1", read(a))
        self.assertIn(["systemctl", "--user", "daemon-reload"], self.calls)

    def test_f4_live_state_changed_since_the_review_refuses_before_anything(self):
        """F4: something broke outside Cockpit between review and apply (the reload would now unload a running
        service nobody acknowledged): refused before the first stop or write."""
        a = self.unit("a/a.container", "[Container]\nImage=docker.io/x:1\nPorts=1\n")
        ed = self.ed()
        c = self.change([(a, "[Container]\nImage=docker.io/x:1\nPublishPort=1\n")], stop=["a.service"])
        v = ed["op_validate"](c)
        self.assertEqual(v["pendingUnloads"], [])
        c["fingerprint"] = v["fingerprint"]
        c["ack"] = {"unloads": [], "switches": []}
        self.active = {"a.service"}
        self.live["services"] = {"gone.service": {"loaded": "loaded", "active": "active", "key": "r1:gone.container",
                                                  "source": self.other + "/gone.container", "needReload": True,
                                                  "text": None}}
        with self.assertRaisesRegex(ed["Failure"], "would now also affect gone.service.*Nothing was changed"):
            ed["op_apply"](c)
        self.assertEqual(self.calls, [])
        self.assertIn("Ports=1", read(a))

    def test_f4_recovery_reloads_only_when_safe(self):
        """F4: when the change's own reload fails, recovery reloads again only if that unloads or switches
        nothing unacknowledged; otherwise the files go back without a reload and the message says so."""
        a = self.unit("a/a.container", "[Container]\nImage=docker.io/x:1\n")
        ed = self.ed()
        c = self.change([(a, "[Container]\nImage=docker.io/x:2\n")])
        c["fingerprint"] = ed["op_validate"](c)["fingerprint"]
        real_run = ed["run"]
        reloads = []

        def failing_reload(argv, **kw):
            if argv == ["systemctl", "--user", "daemon-reload"]:
                reloads.append(1)
                # meanwhile b breaks outside Cockpit: the next reload would unload it
                self.live["services"] = {"b.service": {"loaded": "loaded", "active": "active", "key": "r1:b.container",
                                                       "source": self.other + "/b.container", "needReload": True,
                                                       "text": None}}
                return 1, "", "Failed to reload daemon"
            return real_run(argv, **kw)
        ed["run"] = failing_reload
        with self.assertRaisesRegex(ed["Failure"], "daemon-reload failed. The files were put back; systemd was not "
                                                   "reloaded because a reload would also unload or switch b.service"):
            ed["op_apply"](c)
        self.assertEqual(len(reloads), 1)
        self.assertIn("x:1", read(a))
        # nothing unacknowledged: the recovery reload runs
        self.live["services"] = {}
        c["fingerprint"] = ed["op_validate"](c)["fingerprint"]
        reloads.clear()
        ed["run"] = lambda argv, **kw: (reloads.append(1), (1, "", "nope"))[1] if argv[-1] == "daemon-reload" \
            else real_run(argv, **kw)
        with self.assertRaisesRegex(ed["Failure"], "Reloading systemd afterwards failed"):
            ed["op_apply"](c)
        self.assertEqual(len(reloads), 2)

    @unittest.skipIf(os.getuid() == 0, "root reads everything")
    def test_l8_other_uids_data_dirs_are_notes_not_problems(self):
        """L8 (normal layout): pg/ belongs to a container's sub-UID and can't be read. podman reports it on every
        run; the review lists it as a note, not as a problem the quadlet files have."""
        a = self.unit("app/app.container", "[Container]\nImage=docker.io/x:1\nVolume=./pg:/var/lib/pg\n")
        os.makedirs(self.qdir + "/app/pg")
        os.chmod(self.qdir + "/app/pg", 0)
        try:
            ed = self.ed()
            ed["_owner_note"] = lambda e: e["dir"].endswith("/pg")
            v = ed["op_validate"](self.change([(a, "[Container]\nImage=docker.io/x:2\nVolume=./pg:/var/lib/pg\n")]))
            self.assertTrue(v["ok"], v["errors"])
            self.assertEqual([e for e in v["existing"] if "pg" in (e["file"] or "") + e["message"]], [])
            self.assertTrue(any("/app/pg" in n and "podman can't read it either" in n for n in v["notes"]), v)
        finally:
            os.chmod(self.qdir + "/app/pg", 0o755)

    def test_pending_unload_inactive_and_external_edit(self):
        a = self.unit("a/a.container", "[Container]\nImage=docker.io/x:1\n")
        self.unit("c/c.container", "[Container]\nImage=docker.io/x:2\n")
        self.live["services"] = {
            "gone.service": {"loaded": "loaded", "active": "inactive", "key": "r0:g/gone.container",
                             "source": self.qdir + "/g/gone.container", "needReload": True, "text": None},
            "c.service": {"loaded": "loaded", "active": "active", "key": "r0:c/c.container",
                          "source": self.qdir + "/c/c.container", "needReload": True, "text": None}}
        v = self.ed()["op_validate"](self.change([(a, "[Container]\nImage=docker.io/x:3\n")]))
        self.assertTrue(v["ok"], v["errors"])
        self.assertIn("disappear", v["pendingUnloads"][0]["consequence"])
        self.assertEqual([p["service"] for p in v["pendingExternal"]], ["c.service"])

    def test_live_state_unknown_blocks(self):
        a = self.unit("a/a.container", "[Container]\nImage=docker.io/x:1\n")
        ed = self.ed()

        def broken(menv, sc=None):
            raise ed["Failure"]("The systemd user manager's live state is unknown")
        ed["live_generation"] = broken
        with self.assertRaisesRegex(ed["Failure"], "live state is unknown"):
            ed["op_validate"](self.change([(a, "x")]))

    def test_manager_env_unknown_blocks(self):
        a = self.unit("a/a.container", "[Container]\nImage=docker.io/x:1\n")
        ed = self.ed()

        def no_env():
            raise ed["Failure"]("no env")
        ed["manager_env"] = no_env
        with self.assertRaisesRegex(ed["Failure"], "no env"):
            ed["op_validate"](self.change([(a, "x")]))

    def test_fingerprint_drift_refuses_apply(self):
        a = self.unit("a/a.container", "[Container]\nImage=docker.io/x:1\n")
        ed = self.ed()
        c = self.change([(a, "[Container]\nImage=docker.io/x:2\n")])
        c["fingerprint"] = ed["op_validate"](c)["fingerprint"]
        self.unit("a/a.container.d/new.conf", "[Container]\nLabel=x\n")  # a new drop-in since the review
        with self.assertRaisesRegex(ed["Failure"], "changed since this change was reviewed"):
            ed["op_apply"](c)
        del c["fingerprint"]
        with self.assertRaisesRegex(ed["Failure"], "changed since this change was reviewed"):
            ed["op_apply"](c)
        self.assertIn("x:1", read(a))

    def test_guard_before_reload_undoes(self):
        a = self.unit("a/a.container", "[Container]\nImage=docker.io/x:1\n")
        self.unit("a/sib.container", "[Container]\nImage=docker.io/x:1\n")
        ed = self.ed()
        c = self.change([(a, "[Container]\nImage=docker.io/x:2\n")], stop=["a.service"])
        c["fingerprint"] = ed["op_validate"](c)["fingerprint"]
        self.active = {"a.service"}
        real = ed["real_generation"]
        n = []

        def flaky(menv, sc):  # something else breaks the directory between the write and the reload
            n.append(1)
            if len(n) == 2:
                write(self.qdir + "/a/zz.container", "[Container\n")
            return real(menv, sc)
        ed["real_generation"] = flaky
        with self.assertRaisesRegex(ed["Failure"], "doesn't accept the result.*Everything was put back"):
            ed["op_apply"](c)
        self.assertIn("x:1", read(a))
        # F4: systemd never saw the change, so putting the files back is enough: no reload at all
        self.assertEqual(self.calls.count(["systemctl", "--user", "daemon-reload"]), 0)
        self.assertLess(self.calls.index(["systemctl", "--user", "stop", "--", "a.service"]),
                        self.calls.index(["systemctl", "--user", "start", "--", "a.service"]))

    def test_h7_external_dependent_refuses_before_anything(self):
        a = self.unit("a/a.container", "[Container]\nImage=docker.io/x:1\n")
        ed = self.ed()
        c = self.change([], renames=[{"from": a, "to": a + ".disabled"}], stop=["a.service"], label="disable")
        c["fingerprint"] = ed["op_validate"](c)["fingerprint"]
        self.active = {"a.service", "dep.service"}
        self.closure = {"a.service": ["dep.service"]}
        with self.assertRaisesRegex(ed["Failure"], "would also stop dep.service"):
            ed["op_apply"](c)
        self.assertEqual([x for x in self.calls if x[2] == "stop"], [])
        self.assertTrue(os.path.exists(a))

    def test_h7_failed_rename_starts_the_cascade_again(self):
        a = self.unit("a/a.container", "[Container]\nImage=docker.io/x:1\n")
        ed = self.ed()
        c = self.change([], renames=[{"from": a, "to": a + ".disabled"}], stop=["a.service", "dep.service"],
                        label="disable")
        c["fingerprint"] = ed["op_validate"](c)["fingerprint"]
        self.active = {"a.service", "dep.service"}
        self.closure = {"a.service": ["dep.service"]}
        real_rename = os.rename
        ed["os"] = type("osproxy", (), {})()
        for k in dir(os):
            if not k.startswith("__"):
                setattr(ed["os"], k, getattr(os, k))

        def failing_rename(src, dst):
            if dst.endswith(".disabled") and src.startswith(self.qdir):  # the real one, not the staged copy
                raise PermissionError(13, "Permission denied", src)
            return real_rename(src, dst)
        ed["os"].rename = failing_rename
        with self.assertRaisesRegex(ed["Failure"], "Everything was put back"):
            ed["op_apply"](c)
        starts = [x for x in self.calls if x[2] == "start"]
        self.assertEqual(starts, [["systemctl", "--user", "start", "--", "a.service", "dep.service"]])
        # the same, but a service doesn't come back: no "put back" claim
        self.active = {"a.service", "dep.service"}
        self.fail_start = {"dep.service"}
        try:
            ed["op_apply"](c)
            self.fail("no failure")
        except ed["Failure"] as e:
            self.assertNotIn("Everything was put back", str(e))
            self.assertIn("dep.service did not start again", str(e))

    def test_restored_service_is_reported(self):
        a = self.unit("a/a.container", "[Container\nImage=docker.io/x:1\n")
        self.unit("a/sib.container", "[Container]\nImage=docker.io/x:1\n")
        v = self.ed()["op_validate"](self.change([(a, "[Container]\nImage=docker.io/x:1\n")]))
        self.assertTrue(v["ok"], v["errors"])
        self.assertEqual([r["service"] for r in v["restored"]], ["sib.service"])

    def test_symlinked_directory_is_refused(self):
        os.makedirs(self.tmp + "/elsewhere")
        write(self.tmp + "/elsewhere/l.container", "[Container]\nImage=docker.io/x:1\n")
        os.symlink(self.tmp + "/elsewhere", self.qdir + "/lnk")
        ed = self.ed()
        with self.assertRaisesRegex(ed["Failure"], "linked directories"):
            ed["op_validate"](self.change([(self.qdir + "/lnk/l.container", "x")]))


def hid(name):
    import hashlib
    return hashlib.sha256(name.encode()).hexdigest()


class FakeHost(object):
    """podman (tags, pulls, containers) and systemctl, recorded. Starting or restarting a service runs its
    unit's tag."""

    def __init__(self, tags, newer, units):
        self.tags = {k: hid(v) for k, v in tags.items()}
        self.newer = {k: hid(v) for k, v in newer.items()}
        self.units = dict(units)  # service -> image spelling it runs, or the unit file to read it from
        self.running = {s: self.tags.get(self.image_of(s)) for s in self.units}
        self.bad = set()  # image IDs whose containers report unhealthy
        self.active = set(self.units)
        self.calls, self.pulls, self.restarts = [], [], []
        self.exists_rc, self.reload_rc, self.health = {}, 0, {}
        self.required_by = {}  # service -> [services that Require= it]: systemd's RequiredBy=
        self.nrestarts = {}  # service -> NRestarts
        self.crashing = set()  # services systemd keeps restarting: NRestarts grows on every look
        self.on_start = None

    def image_of(self, svc):
        v = self.units.get(svc)
        if v and v.startswith("/"):
            return [l.split("=", 1)[1] for l in read(v).splitlines() if l.startswith("Image=")][-1]
        return v

    def __call__(self, argv, timeout=None, input_text=None, env=None):
        if argv[0] == GENERATOR:  # edit.py's staged validation inside an update (a pin): the real generator
            p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                               env=env, timeout=timeout)
            return p.returncode, p.stdout, p.stderr
        self.calls.append(argv)
        if argv[:3] == ["podman", "image", "exists"]:
            ref = argv[-1]
            if ref in self.exists_rc:  # once: a transient failure
                return self.exists_rc.pop(ref), "", "Error: something went wrong"
            return (0 if ref in self.tags else 1), "", ""
        if argv[:3] == ["podman", "image", "inspect"]:
            refs = argv[argv.index("--") + 1:] if "--" in argv else argv[-1:]
            ref = refs[-1]
            if "RepoTags" in argv[4]:  # every tag of the image `ref` resolves to
                if ref not in self.tags:
                    return 125, "", "no such image"
                return 0, "".join(t + "\n" for t in sorted(self.tags) if self.tags[t] == self.tags[ref]), ""
            found = "".join(self.tags[r] + "\n" for r in refs if r in self.tags)
            if not all(r in self.tags for r in refs):
                return 125, found, "no such image"
            return 0, found, ""
        if argv[:2] == ["podman", "pull"]:
            self.pulls.append(argv[-1])
            if argv[-1] not in self.newer:
                return 125, "", "Error: manifest unknown"
            self.tags[argv[-1]] = self.newer[argv[-1]]
            return 0, "", ""
        if argv[:2] == ["podman", "ps"]:
            svc = [a for a in argv if a.startswith("label=")][0].split("=", 2)[2]
            rid = self.running.get(svc) if svc in self.active else None
            return 0, (rid + "\n") if rid else "", ""
        if argv[:3] == ["podman", "container", "inspect"]:
            svc = argv[-1] + ".service"
            h = "unhealthy" if self.running.get(svc) in self.bad else self.health.get(argv[-1])
            return 0, "running %s\n" % h if h else "running\n", ""
        if argv[:3] == ["systemctl", "--user", "daemon-reload"]:
            return self.reload_rc, "", "Failed to reload" if self.reload_rc else ""
        if argv[:3] == ["systemctl", "--user", "stop"]:
            self.active.difference_update(argv[4:])
            return 0, "", ""
        if argv[:3] == ["systemctl", "--user", "restart"]:
            self.restarts.append(argv[4:])
        if argv[:3] in (["systemctl", "--user", "start"], ["systemctl", "--user", "restart"]):
            for svc in argv[4:]:
                self.active.add(svc)
                self.running[svc] = self.tags.get(self.image_of(svc))
            if self.on_start:
                self.on_start(argv[4:])
            return 0, "", ""
        if argv[:3] == ["systemctl", "--user", "list-units"]:
            pattern = argv[-1] if argv[-2] == "--" else "*"
            import fnmatch
            return 0, "".join("%s loaded %s running x\n" % (u, "active" if u in self.active else "inactive")
                              for u in sorted(self.units) if fnmatch.fnmatch(u, pattern)), ""
        return 0, "", ""

    def show(self, names, props):
        for n in self.crashing:
            self.nrestarts[n] = self.nrestarts.get(n, 0) + 1
        return {n: {"Id": n, "ActiveState": "active" if n in self.active else "inactive",
                    "SubState": "running" if n in self.active else "dead", "NRestarts": str(self.nrestarts.get(n, 0)),
                    "RequiredBy": " ".join(self.required_by.get(n, []))} for n in names}


@unittest.skipUnless(GENERATOR, "needs podman's quadlet generator")
class Updates(Env):
    """One batch: pulled, restarted and reported; refused when it can't be done safely. Nothing is undone."""

    def host(self, tags, newer, units):
        self.h = FakeHost(tags, newer, units)
        return self.h

    def run_update(self, req, **patch):
        up = load("quadlet.py", "refs.py", "edit.py", "update.py", drop_last_call=True)
        up["GENERATORS"] = (GENERATOR,)
        up["run"] = self.h
        up["emit"] = lambda obj: None
        up["show_units"] = self.h.show
        up["manager_env"] = lambda: {"QUADLET_UNIT_DIRS": self.qdir, "HOME": os.environ["HOME"],
                                     "XDG_RUNTIME_DIR": os.environ["XDG_RUNTIME_DIR"]}
        up["live_generation"] = lambda menv, sc=None: {"dir": "/x", "services": {}}
        import time as real_time
        up["time"] = type("fasttime", (), {"time": staticmethod(real_time.time),
                                           "sleep": staticmethod(lambda s: real_time.sleep(0.05))})
        for k, v in patch.items():
            up[k] = v
        self.up = up
        return up["op_update"](req)

    def image(self, ref, services, pull=None, pin=False, files=()):
        return {"ref": ref, "spelling": ref, "pull": pull or ref, "pin": pin, "services": list(services),
                "files": list(files)}

    def tag(self, tag, consumers):
        return {"tag": tag, "pull": tag,
                "consumers": [{"unit": self.qdir + "/" + u, "service": u.rsplit("/", 1)[-1].split(".")[0] + ".service"}
                              for u in consumers]}

    def req(self, images, tags, **kw):
        r = {"images": images, "tags": tags, "pinChange": None,
             "restart": sorted(set(s for im in images for s in im["services"])), "watch": [],
             "watchSeconds": 1, "healthTimeout": 1}
        r.update(kw)
        return r

    def two_independent(self):
        write(self.qdir + "/a/a.container", "[Container]\nImage=docker.io/library/alpine:3\n")
        write(self.qdir + "/b/b.container", "[Container]\nImage=docker.io/library/redis:7\n")
        self.host({"docker.io/library/alpine:3": "alpine-old", "docker.io/library/redis:7": "redis-old"},
                  {"docker.io/library/alpine:3": "alpine-new", "docker.io/library/redis:7": "redis-new"},
                  {"a.service": "docker.io/library/alpine:3", "b.service": "docker.io/library/redis:7"})
        return self.req([self.image("docker.io/library/alpine:3", ["a.service"]),
                         self.image("docker.io/library/redis:7", ["b.service"])],
                        [self.tag("docker.io/library/alpine:3", ["a/a.container"]),
                         self.tag("docker.io/library/redis:7", ["b/b.container"])],
                        watch=[{"service": "a.service", "container": "a"}, {"service": "b.service", "container": "b"}])

    def test_success_updates_the_batch(self):
        res = self.run_update(self.two_independent())
        self.assertEqual([i["state"] for i in res["images"]], ["updated", "updated"])
        self.assertEqual(self.h.running["a.service"], hid("alpine-new"))
        self.assertEqual(self.h.restarts, [["a.service", "b.service"]])  # one call: systemd orders the jobs
        self.assertEqual([(r["service"], r["state"]) for r in res["services"]], [("a.service", "running"), ("b.service", "running")])
        self.assertEqual(res["images"][0]["command"], "podman tag %s docker.io/library/alpine:3 && systemctl --user "
                                                      "restart a.service" % hid("alpine-old")[:12])

    def test_go_back_command_names_a_short_image_in_full(self):
        """Image=alpine:3 is docker.io/library/alpine:3 in podman's store. `podman tag ID alpine:3` would
        create localhost/alpine:3 and leave the registry's tag on the new image, so the command names the
        tag in full; when the full tag can't be told, there is no command."""
        write(self.qdir + "/a/a.container", "[Container]\nImage=alpine:3\n")
        self.host({"alpine:3": "alpine-old"}, {"alpine:3": "alpine-new"}, {"a.service": "alpine:3"})
        self.h.tags, self.h.newer = NormTags(self.h.tags), NormTags(self.h.newer)
        req = self.req([dict(self.image("docker.io/library/alpine:3", ["a.service"]), spelling="alpine:3", pull="alpine:3")],
                       [dict(self.tag("docker.io/library/alpine:3", ["a/a.container"]), pull="alpine:3")])
        res = self.run_update(req)
        self.assertNotIn("error", res, res.get("error"))
        self.assertEqual(res["images"][0]["state"], "updated")
        self.assertEqual(res["images"][0]["command"], "podman tag %s docker.io/library/alpine:3 && systemctl --user "
                                                      "restart a.service" % hid("alpine-old")[:12])
        # the image has two tags that could be meant: no guess
        self.h.tags["quay.io/other/alpine:3"] = self.h.tags["alpine:3"]
        dict.pop(self.h.tags, "docker.io/library/alpine:3")
        self.h.tags["mirror.example/alpine:3"] = self.h.tags["quay.io/other/alpine:3"]
        self.assertIsNone(self.up["qualified_tag"]("alpine:3"))
        self.assertEqual(self.up["qualified_tag"]("quay.io/other/alpine:3"), "quay.io/other/alpine:3")

    def test_unchanged_image_is_up_to_date_and_not_restarted(self):
        req = self.two_independent()
        self.h.newer["docker.io/library/redis:7"] = hid("redis-old")
        res = self.run_update(req)
        self.assertEqual([i["state"] for i in res["images"]], ["updated", "up-to-date"])
        self.assertEqual(self.h.restarts, [["a.service"]])
        self.assertIsNone(res["images"][1]["command"])

    def test_previously_pulled_image_still_restarts_old_container(self):
        req = self.two_independent()
        self.h.tags.update(self.h.newer)
        res = self.run_update(req)
        self.assertEqual([i["state"] for i in res["images"]], ["updated", "updated"])
        self.assertEqual(self.h.restarts, [["a.service", "b.service"]])
        self.assertEqual(self.h.running["a.service"], hid("alpine-new"))

    def test_partial_pull_failure_has_recovery_command_and_retry_restarts(self):
        req = self.two_independent()
        redis = self.h.newer.pop("docker.io/library/redis:7")
        res = self.run_update(req)
        self.assertIn("error", res)
        self.assertEqual(self.h.restarts, [])
        self.assertEqual(res["images"][0]["command"],
                         "podman tag %s docker.io/library/alpine:3" % hid("alpine-old")[:12])
        self.assertIsNone(res["images"][1]["command"])
        self.h.newer["docker.io/library/redis:7"] = redis
        res = self.run_update(req)
        self.assertNotIn("error", res)
        self.assertEqual(self.h.restarts, [["a.service", "b.service"]])
        self.assertEqual(self.h.running["a.service"], hid("alpine-new"))

    def test_partial_pull_failure_restores_pin_destination_only(self):
        req = self.two_independent()
        im = req["images"][0]
        im.update(pin=True, pull="docker.io/library/alpine:4", files=[self.qdir + "/a/a.container"])
        req["pinChange"] = {"label": "pin-update", "files": []}
        self.h.tags[im["pull"]] = hid("destination-old")
        self.h.newer[im["pull"]] = hid("destination-new")
        del self.h.newer["docker.io/library/redis:7"]
        res = self.run_update(req, fingerprint=lambda sc: None, check_ack=lambda pend, change: None)
        self.assertIn("error", res)
        self.assertEqual(res["images"][0]["command"],
                         "podman tag %s docker.io/library/alpine:4" % hid("destination-old")[:12])
        self.assertEqual(self.h.restarts, [])
        self.assertIn("Image=docker.io/library/alpine:3", read(im["files"][0]))

    def test_new_dependency_during_pull_refuses_restart(self):
        req = self.two_independent()
        real = self.h.__call__

        def pull_adds_dependency(argv, **kw):
            result = real(argv, **kw)
            if argv[:2] == ["podman", "pull"]:
                self.h.required_by["a.service"] = ["c.service"]
                self.h.active.add("c.service")
            return result

        res = self.run_update(req, run=pull_adds_dependency)
        self.assertIn("c.service would also restart", res["error"]["message"])
        self.assertEqual(self.h.restarts, [])
        self.assertEqual([i["state"] for i in res["images"]], ["not-restarted", "not-restarted"])
        self.assertTrue(res["images"][0]["command"].startswith("podman tag "))
        self.assertNotIn("restart", res["images"][0]["command"])

    def test_health_timeout_reports_service_failure(self):
        req = self.two_independent()
        self.h.health = {"a": "starting", "b": "healthy"}
        res = self.run_update(req)
        self.assertEqual([i["state"] for i in res["images"]], ["service-failing", "updated"])
        a = next(s for s in res["services"] if s["service"] == "a.service")
        self.assertEqual(a["state"], "failed")
        self.assertIn("no healthy status within", a["detail"])

    def test_stopped_service_is_not_started(self):
        """A service in the review that stopped since isn't started by the update."""
        req = self.two_independent()
        self.h.active.discard("b.service")
        res = self.run_update(req)
        self.assertEqual(self.h.restarts, [["a.service"]])
        self.assertIn({"service": "b.service", "state": "not-restarted", "detail": "not running; not started"},
                      res["services"])
        self.assertNotIn("b.service", self.h.active)

    def test_lookup_error_means_previous_image_unknown(self):
        """A failed image lookup doesn't stop the update; the result says the previous image is unknown and
        offers no command for it."""
        req = self.two_independent()
        self.h.exists_rc = {"docker.io/library/redis:7": 125}
        res = self.run_update(req)
        self.assertNotIn("error", res)
        redis = res["images"][1]
        self.assertIsNone(redis["oldId"])
        self.assertIsNone(redis["command"])
        self.assertTrue(any("previous image of docker.io/library/redis:7 is unknown" in n for n in res["notes"]), res["notes"])

    def test_closure_outside_the_review_is_refused(self):
        """H7: restarting a also restarts c (Requires=a), which the review didn't list: refused before any pull."""
        req = self.two_independent()
        self.h.required_by = {"a.service": ["c.service"]}
        self.h.active.add("c.service")
        with self.assertRaisesRegex(Exception, "Restarting a.service, b.service would also restart c.service"):
            self.run_update(req)
        self.assertEqual(self.h.pulls, [])

    def test_short_name_pull_failure_says_how_to_fix_it(self):
        write(self.qdir + "/a/a.container", "[Container]\nImage=aaa/app:1\n")
        self.host({"aaa/app:1": "a-old"}, {}, {"a.service": "aaa/app:1"})
        real = self.h.__call__

        def ambiguous(argv, **kw):
            if argv[:2] == ["podman", "pull"]:
                self.h.pulls.append(argv[-1])
                return 125, "", "Error: short-name resolution enforced but cannot prompt without a TTY"
            return real(argv, **kw)
        res = self.run_update(self.req([self.image("aaa/app:1", ["a.service"])], [self.tag("docker.io/aaa/app:1", ["a/a.container"])]),
                              run=ambiguous)
        self.assertIn("write Image= fully qualified, e.g. docker.io/aaa/app:1", res["pulls"][0]["error"])
        self.assertEqual(self.h.restarts, [])

    def test_missing_consumer_or_unreadable_file_is_refused(self):
        req = self.two_independent()
        write(self.qdir + "/c/c.container", "[Container]\nImage=docker.io/library/alpine:3\n")
        with self.assertRaisesRegex(Exception, "c/c.container.*not part of the review"):
            self.run_update(req)
        os.unlink(self.qdir + "/c/c.container")
        if os.getuid() != 0:
            write(self.qdir + "/d/d.container", "[Container]\nImage=docker.io/library/nginx:1\n")
            os.chmod(self.qdir + "/d/d.container", 0)
            try:
                with self.assertRaisesRegex(Exception, "Not every quadlet file could be read"):
                    self.run_update(req)
            finally:
                os.chmod(self.qdir + "/d/d.container", 0o644)
        self.assertEqual(self.h.pulls, [])

    def test_kube_unit_is_a_warning_not_a_refusal(self):
        """KUBE-SCOPE: any .kube source (enabled, disabled, shadowed) is a note in the result: its pod isn't
        restarted. The update itself goes ahead."""
        for state, make in References.KUBE_STATES.items():
            req = self.two_independent()
            for p in ("/k", "/0k"):
                shutil.rmtree(self.qdir + p, ignore_errors=True)
            make(self.qdir)
            res = self.run_update(req)
            self.assertNotIn("error", res, state)
            self.assertEqual([i["state"] for i in res["images"]], ["updated", "updated"], state)
            self.assertTrue(any(re.match(r"Kube units are present \(.*k/pod\.kube.*\)\. Their YAML isn't inspected, so "
                                         r"a pod using one of these images isn't restarted; restart it yourself\.$", n)
                                for n in res["notes"]), (state, res["notes"]))
        for p in ("/k", "/0k"):
            shutil.rmtree(self.qdir + p, ignore_errors=True)
        res = self.run_update(self.two_independent())
        self.assertEqual(res["notes"], [])

    def test_a9_digest_refused(self):
        req = self.two_independent()
        req["images"][0]["pull"] = "docker.io/library/alpine@sha256:" + "0" * 64
        with self.assertRaisesRegex(Exception, "digest"):
            self.run_update(req)

    def test_held_unit_blocks_pull_of_its_tag(self):
        req = self.two_independent()
        write(self.qdir + "/o/o.container", "[Container]\nImage=docker.io/library/redis:7\n")
        write(self.qdir + "/o/o.container.d/hold.conf", "[Container]\nPull=never\n")
        with self.assertRaisesRegex(Exception, "held"):
            self.run_update(req)
        self.assertEqual(self.h.pulls, [])

    def test_shared_destination_is_pulled_once(self):
        """H5: a pin app:v1 -> v2 while another stack floats on app:v2: one pull, both restarted."""
        write(self.qdir + "/p/p.container", "[Container]\nImage=docker.io/x/app:v1\n")
        write(self.qdir + "/f/f.container", "[Container]\nImage=docker.io/x/app:v2\n")
        self.host({"docker.io/x/app:v1": "v1", "docker.io/x/app:v2": "v2-old"}, {"docker.io/x/app:v2": "v2-new"},
                  {"p.service": "docker.io/x/app:v1", "f.service": "docker.io/x/app:v2"})
        req = self.req([self.image("docker.io/x/app:v1", ["p.service"], pull="docker.io/x/app:v2", pin=True,
                                   files=[self.qdir + "/p/p.container"]),
                        self.image("docker.io/x/app:v2", ["f.service"])],
                       [self.tag("docker.io/x/app:v2", ["f/f.container"])],
                       pinChange={"label": "pin-update", "files": []})
        res = self.run_update(req, op_apply=lambda change: {"backups": [self.qdir + "/p/p.container.before-pin-update-x"]},
                              fingerprint=lambda sc: None, check_ack=lambda pend, change: None)
        self.assertEqual(self.h.pulls, ["docker.io/x/app:v2"])
        self.assertEqual(self.h.restarts, [["f.service", "p.service"]])
        self.assertEqual([i["state"] for i in res["images"]], ["updated", "updated"])

    def test_l3_broken_or_shadowed_hold_still_protects_its_tag(self):
        """L3: fixing or unshadowing a held unit is a file operation away; its tag must not move meanwhile."""
        for files in ({"/o/o.container": "[Container\nImage=docker.io/library/redis:7\nPull=never\n"},  # broken
                      {"/0/o.container": "[Container]\nImage=docker.io/library/nginx:1\n",  # claims o.container
                       "/z/o.container": "[Container]\nImage=docker.io/library/redis:7\nPull=never\n"}):
            req = self.two_independent()
            shutil.rmtree(self.qdir + "/o", ignore_errors=True)
            shutil.rmtree(self.qdir + "/0", ignore_errors=True)
            shutil.rmtree(self.qdir + "/z", ignore_errors=True)
            for path, text in files.items():
                write(self.qdir + path, text)
            with self.assertRaisesRegex(Exception, "held"):
                self.run_update(req)
            self.assertEqual(self.h.pulls, [])

NODE = shutil.which("node")
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")


@unittest.skipUnless(GENERATOR and NODE, "needs podman's quadlet generator and node")
class RealRequests(Env):
    """T-req: the inventory comes from helper.py on the test tree, the request from the page's own
    updateplan.ts (test/unit/update-request.ts), and update.py runs it against the fake host. No request
    shape is written by hand."""

    def setUp(self):
        super().setUp()
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "systemd-analyze"), "w") as f:
            f.write("#!/bin/sh\n" + CANARY + "exit 0\n")
        os.chmod(os.path.join(bindir, "systemd-analyze"), 0o755)
        os.environ["PATH"] = bindir + os.pathsep + os.environ.get("PATH", "")

    host = Updates.host
    run_update = Updates.run_update

    def menv(self):
        return {"QUADLET_UNIT_DIRS": self.qdir, "HOME": os.environ["HOME"], "XDG_RUNTIME_DIR": os.environ["XDG_RUNTIME_DIR"]}

    def inventory(self):
        """helper.py's inventory of the test tree, with systemd and podman answered by the fake host."""
        import io
        h = self.h
        ns = load("quadlet.py", "refs.py", "helper.py")
        ns["GENERATORS"] = (GENERATOR,)
        ns["manager_env"] = self.menv
        ns["live_generation"] = lambda menv, sc=None: {"dir": "/x", "services": {}, "orphans": []}
        ns["show_units"] = h.show

        def run(argv, timeout=60):
            if argv[:3] == ["systemctl", "--user", "show"]:
                names = [a for a in argv[3:] if not a.startswith("-")]
                return 0, "".join("Id=%s\nLoadState=loaded\nActiveState=%s\nSubState=%s\nUnitFileState=generated\n\n" % (
                    n, "active" if n in h.active else "inactive", "running" if n in h.active else "dead")
                    for n in names), ""
            if argv[:4] == ["podman", "ps", "-a", "--format"]:
                return 0, json.dumps([{"Names": [svc[:-len(".service")]], "Id": hid(svc), "State": "running",
                                       "Status": "Up", "Image": h.image_of(svc), "ImageID": h.running[svc],
                                       "Labels": {"PODMAN_SYSTEMD_UNIT": svc}}
                                      for svc in sorted(h.active) if h.running.get(svc)]), ""
            if argv[:2] == ["podman", "images"]:
                ids = sorted(set(h.tags.values()))
                return 0, json.dumps([{"Id": i, "Names": sorted(t for t in h.tags if h.tags[t] == i)} for i in ids]), ""
            if argv[1:3] in (["network", "ls"], ["volume", "ls"]):
                return 0, "[]", ""
            return h(argv)
        ns["run"] = run
        out = io.StringIO()
        ns["sys"] = type("fakesys", (), {"stdout": out, "argv": ["helper"]})
        ns["main"]()
        return json.loads(out.getvalue())

    def report(self, entries):
        """An update check's report: [(Image= as written, status, availableTag)]"""
        inv = self.inventory()
        images = []
        for ref, status, tag in entries:
            name = normalize(ref)
            units = [u["rel"] for u in inv["units"] if u.get("image") == ref]
            images.append({"ref": ref, "name": name, "registry": name.split("/")[0], "repository": "x", "tag": None,
                           "tagKind": "exact" if status == "pin-update" else "floating", "units": units,
                           "status": status, "bump": "patch", "local": {"imageId": self.h.tags[ref][:12], "digests": [],
                                                                        "created": None, "version": None},
                           "remote": None, "current": "1", "available": "2", "availableTag": tag, "newerMajors": [],
                           "isDatabase": False, "links": {"source": None, "releases": None}, "message": None})
        return inv, {"images": images}

    def plan(self, entries, select=None):
        inv, report = self.report(entries)
        p = subprocess.run([NODE, "--import", os.path.join(ROOT, "test/unit/resolve-ts.mjs"),
                            os.path.join(ROOT, "test/unit/update-request.ts")], cwd=ROOT,
                           input=json.dumps({"inventory": inv, "report": report, "select": select}),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        out = json.loads(p.stdout)
        if out["pinChange"]:  # reviewed as UpdateDialog does: validated, then sent with its fingerprint and ack
            ed = load("quadlet.py", "refs.py", "edit.py")
            ed["GENERATORS"] = (GENERATOR,)
            ed["manager_env"] = self.menv
            ed["live_generation"] = lambda menv, sc=None: {"dir": "/x", "services": {}}
            ed["emit"] = lambda obj: None
            v = ed["op_validate"](out["pinChange"])
            self.assertTrue(v["ok"], v["errors"])
            out["request"]["pinChange"].update(fingerprint=v["fingerprint"], ack={"unloads": [], "switches": []})
        return out

    def test_f3_pin_goes_through_the_edit_path(self):
        """F3: p pins app:v1 -> v2 while f already runs app:v2. The pin rewrites Image= through edit.py's
        apply (a backup of the unit file is kept), and f is restarted with the batch. The command to go
        back puts the unit file back and app:v2 where it was."""
        write(self.qdir + "/p/p.container", "[Container]\nImage=docker.io/x/app:v1\n")
        write(self.qdir + "/f/f.container", "[Container]\nImage=docker.io/x/app:v2\n")
        self.host({"docker.io/x/app:v1": "v1", "docker.io/x/app:v2": "v2-old"}, {"docker.io/x/app:v2": "v2-new"},
                  {"p.service": self.qdir + "/p/p.container", "f.service": self.qdir + "/f/f.container"})
        for select in (["docker.io/x/app:v1"], None):  # the pin alone, and with f's own update
            out = self.plan([("docker.io/x/app:v1", "pin-update", "v2"), ("docker.io/x/app:v2", "update", None)],
                            select=select)
            pin = [im for im in out["request"]["images"] if im["pin"]][0]
            self.assertEqual(sorted(pin["services"]), ["f.service", "p.service"])
            res = self.run_update(out["request"])
            self.assertNotIn("error", res, res.get("error"))
            self.assertEqual(self.h.pulls, ["docker.io/x/app:v2"])
            self.assertEqual(self.h.running["p.service"], hid("v2-new"))
            self.assertEqual(self.h.running["f.service"], hid("v2-new"))
            self.assertIn("Image=docker.io/x/app:v2", read(self.qdir + "/p/p.container"))
            self.assertEqual(self.h.restarts, [["f.service", "p.service"]])
            backups = [f for f in os.listdir(self.qdir + "/p") if f.startswith("p.container.before-pin-update-")]
            self.assertEqual(len(backups), 1)
            backup = self.qdir + "/p/" + backups[0]
            self.assertEqual(read(backup), "[Container]\nImage=docker.io/x/app:v1\n")
            self.assertEqual([i["command"] for i in res["images"] if i["pin"]], [
                "cp -p %s %s && podman tag %s docker.io/x/app:v2 && systemctl --user daemon-reload && systemctl "
                "--user restart f.service p.service" % (backup, self.qdir + "/p/p.container", hid("v2-old")[:12])])
            os.unlink(backup)
            write(self.qdir + "/p/p.container", "[Container]\nImage=docker.io/x/app:v1\n")
            self.host({"docker.io/x/app:v1": "v1", "docker.io/x/app:v2": "v2-old"}, {"docker.io/x/app:v2": "v2-new"},
                      {"p.service": self.qdir + "/p/p.container", "f.service": self.qdir + "/f/f.container"})

    def two_with_a_dependent(self):
        write(self.qdir + "/s/a.container", "[Container]\nImage=docker.io/library/alpine:3\n")
        write(self.qdir + "/s/b.container", "[Unit]\nRequires=a.service\nAfter=a.service\n"
                                            "[Container]\nImage=docker.io/library/redis:7\n")
        self.host({"docker.io/library/alpine:3": "alpine-old", "docker.io/library/redis:7": "redis"},
                  {"docker.io/library/alpine:3": "alpine-new"},
                  {"a.service": "docker.io/library/alpine:3", "b.service": "docker.io/library/redis:7"})
        out = self.plan([("docker.io/library/alpine:3", "update", None)])
        self.assertEqual(out["cascadeOnly"], ["b.service"])
        self.assertEqual(out["request"]["restart"], ["a.service", "b.service"])
        return out

    def test_success_restarts_the_closure_in_dependency_order(self):
        """b Requires=a: updating a restarts a and b in one call, a first; each is reported, with the
        previous image and how to go back."""
        out = self.two_with_a_dependent()
        self.h.required_by = {"a.service": ["b.service"]}
        self.h.health = {"b": "healthy"}
        res = self.run_update(out["request"])
        self.assertNotIn("error", res, res.get("error"))
        self.assertEqual(self.h.restarts, [["a.service", "b.service"]])
        self.assertEqual([(r["service"], r["state"]) for r in res["services"]], [("a.service", "running"), ("b.service", "healthy")])
        im = res["images"][0]
        self.assertEqual((im["state"], im["oldId"], im["newId"]), ("updated", hid("alpine-old"), hid("alpine-new")))
        self.assertEqual(im["command"], "podman tag %s docker.io/library/alpine:3 && systemctl --user restart a.service"
                         % hid("alpine-old")[:12])

    def test_pull_failure_restarts_nothing(self):
        """One pull fails: nothing restarts, and the result says which pulls worked; their tags already moved
        and are left there."""
        write(self.qdir + "/a/a.container", "[Container]\nImage=docker.io/library/alpine:3\n")
        write(self.qdir + "/c/c.container", "[Container]\nImage=docker.io/library/redis:7\n")
        self.host({"docker.io/library/alpine:3": "alpine-old", "docker.io/library/redis:7": "redis-old"},
                  {"docker.io/library/alpine:3": "alpine-new"},  # redis:7 isn't in the registry
                  {"a.service": "docker.io/library/alpine:3", "c.service": "docker.io/library/redis:7"})
        out = self.plan([("docker.io/library/alpine:3", "update", None), ("docker.io/library/redis:7", "update", None)])
        res = self.run_update(out["request"])
        self.assertEqual(self.h.restarts, [])
        self.assertEqual(res["error"]["message"], "Pulling docker.io/library/redis:7 failed; nothing was restarted")
        self.assertEqual([(p["image"], p["ok"], p["error"]) for p in res["pulls"]],
                         [("docker.io/library/alpine:3", True, None), ("docker.io/library/redis:7", False, "Error: manifest unknown")])
        alpine, redis = res["images"]
        self.assertEqual(alpine["state"], "not-restarted")
        self.assertIn("will run the new image at their next restart", alpine["detail"])
        self.assertEqual(redis["state"], "failed")
        self.assertEqual(self.h.tags["docker.io/library/alpine:3"], hid("alpine-new"))  # moved, not put back
        self.assertEqual(self.h.running["a.service"], hid("alpine-old"))

    def test_hold_on_the_host_is_refused(self):
        """A unit held after the review (Pull=never on a unit that runs the tag): refused, nothing pulled."""
        out = self.two_with_a_dependent()
        write(self.qdir + "/o/o.container", "[Container]\nImage=docker.io/library/alpine:3\nPull=never\n")
        with self.assertRaisesRegex(Exception, r"Pulling docker.io/library/alpine:3 would move the image of "
                                               r"\S*o/o.container, which is held \(Pull=never\)"):
            self.run_update(out["request"])
        self.assertEqual(self.h.pulls, [])

    def test_failed_pin_edit_restarts_nothing(self):
        """The pin's Image= change fails in edit.py's apply (daemon-reload fails): its file is put back by
        the edit path, and nothing is restarted."""
        original = "[Container]\nImage=docker.io/x/app:v1\n"
        write(self.qdir + "/p/p.container", original)
        self.host({"docker.io/x/app:v1": "v1"}, {"docker.io/x/app:v2": "v2"}, {"p.service": self.qdir + "/p/p.container"})
        out = self.plan([("docker.io/x/app:v1", "pin-update", "v2")])
        self.h.reload_rc = 1
        res = self.run_update(out["request"])
        self.assertEqual(self.h.pulls, ["docker.io/x/app:v2"])
        self.assertEqual(self.h.restarts, [])
        self.assertTrue(res["error"]["message"].startswith("Changing Image= of the pinned units failed; nothing was "
                                                           "restarted."), res["error"])
        self.assertEqual(res["images"][0]["state"], "failed")
        self.assertEqual(read(self.qdir + "/p/p.container"), original)
        self.assertEqual(self.h.running["p.service"], hid("v1"))

    def test_failing_service_is_reported_and_nothing_undone(self):
        """a fails its health check after the restart, or crash-loops: reported, the new image stays."""
        for crash in (False, True):
            out = self.two_with_a_dependent()
            self.h.required_by = {"a.service": ["b.service"]}
            self.h.health = {"a": "healthy", "b": "healthy"}
            if crash:
                self.h.crashing = {"a.service"}
            else:
                self.h.bad = {hid("alpine-new")}
            res = self.run_update(out["request"])
            self.assertNotIn("error", res)
            states = {r["service"]: (r["state"], r["detail"]) for r in res["services"]}
            self.assertEqual(states["a.service"], ("restarting", "exited and was restarted 1 time") if crash else
                             ("failed", "health check reports unhealthy"))
            self.assertEqual(states["b.service"][0], "healthy")
            im = res["images"][0]
            self.assertEqual((im["state"], im["detail"]), ("service-failing", "a.service not running properly"))
            self.assertTrue(im["command"].startswith("podman tag %s " % hid("alpine-old")[:12]))
            # nothing undone: one pull, one restart, the tag and the container on the new image
            self.assertEqual(self.h.restarts, [["a.service", "b.service"]])
            self.assertEqual(self.h.tags["docker.io/library/alpine:3"], hid("alpine-new"))
            self.assertEqual(self.h.running["a.service"], hid("alpine-new"))
            self.assertFalse([c for c in self.h.calls if c[:2] == ["podman", "tag"]])

    def test_drift_is_a_note_not_a_refusal(self):
        """a runs another image than its tag (pulled but not restarted): a note in the review; the update
        goes ahead and the restart puts a on the new image."""
        write(self.qdir + "/a/a.container", "[Container]\nImage=docker.io/library/alpine:3\n")
        self.host({"docker.io/library/alpine:3": "alpine-old"}, {"docker.io/library/alpine:3": "alpine-new"},
                  {"a.service": "docker.io/library/alpine:3"})
        self.h.running["a.service"] = hid("alpine-older")
        out = self.plan([("docker.io/library/alpine:3", "update", None)])
        self.assertEqual(out["blockers"], [])
        self.assertEqual(len(out["notes"]), 1)
        self.assertIn("a runs %s, not docker.io/library/alpine:3's current image (%s): it was pulled but not "
                      "restarted" % (hid("alpine-older")[:12], hid("alpine-old")[:12]), out["notes"][0])
        res = self.run_update(out["request"])
        self.assertNotIn("error", res)
        self.assertEqual(self.h.running["a.service"], hid("alpine-new"))

    def test_kube_unit_is_a_warning_in_the_review(self):
        write(self.qdir + "/a/a.container", "[Container]\nImage=docker.io/library/alpine:3\n")
        References.KUBE_STATES["enabled"](self.qdir)
        self.host({"docker.io/library/alpine:3": "alpine-old"}, {"docker.io/library/alpine:3": "alpine-new"},
                  {"a.service": "docker.io/library/alpine:3"})
        out = self.plan([("docker.io/library/alpine:3", "update", None)])
        note = ("Kube units are present (k/pod.kube). Their YAML isn't inspected, so a pod using one of these images "
                "isn't restarted; restart it yourself.")
        self.assertEqual((out["blockers"], out["kube"]), ([], note))
        res = self.run_update(out["request"])
        self.assertNotIn("error", res)
        self.assertEqual(res["notes"], [note])
        self.assertEqual(self.h.restarts, [["a.service"]])

    def test_l9_running_service_missing_from_restart_is_refused(self):
        out = self.two_with_a_dependent()
        out["request"]["restart"].remove("a.service")  # a client that would leave a stopped
        with self.assertRaisesRegex(Exception, "a.service runs one of these images and isn't in the review"):
            self.run_update(out["request"])
        self.assertEqual(self.h.pulls, [])

    def test_f9_template_instances_are_consumers(self):
        """F9: the generator writes web@.service only; the running web@one.service is restarted and checked."""
        write(self.qdir + "/w/web@.container", "[Container]\nImage=docker.io/library/nginx:1\n")
        self.host({"docker.io/library/nginx:1": "nginx-old"}, {"docker.io/library/nginx:1": "nginx-new"},
                  {"web@one.service": "docker.io/library/nginx:1"})
        inv = self.inventory()
        tmpl = [u for u in inv["units"] if u["service"] == "web@.service"][0]
        self.assertEqual(tmpl["instances"], [{"service": "web@one.service", "activeState": "active", "container": "web@one"}])
        out = self.plan([("docker.io/library/nginx:1", "update", None)])
        self.assertEqual(out["request"]["restart"], ["web@one.service"])
        self.assertEqual(out["request"]["images"][0]["services"], ["web@one.service"])
        res = self.run_update(out["request"])
        self.assertNotIn("error", res, res.get("error"))
        self.assertEqual(self.h.running["web@one.service"], hid("nginx-new"))
        # a request that leaves the instance out is refused
        self.host({"docker.io/library/nginx:1": "nginx-old"}, {"docker.io/library/nginx:1": "nginx-new"},
                  {"web@one.service": "docker.io/library/nginx:1"})
        out["request"]["images"][0]["services"] = []
        out["request"]["restart"] = []
        with self.assertRaisesRegex(Exception, "web@one.service runs one of these images and isn't in the review"):
            self.run_update(out["request"])

    def test_l2_load_error_stays_with_its_file(self):
        """L2: a broken a/x.container (it claims nothing) and the healthy b/x.container podman runs instead:
        the error shows on the broken file only."""
        write(self.qdir + "/a/x.container", "[Container\nImage=docker.io/x:1\n")
        write(self.qdir + "/b/x.container", "[Container]\nImage=docker.io/x:1\n")
        self.host({}, {}, {})
        units = {u["rel"]: u for u in self.inventory()["units"]}
        self.assertTrue(units["a/x.container"]["generatorErrors"])
        self.assertEqual(units["b/x.container"]["generatorErrors"], [])

    def test_l6_one_pull_per_destination_however_spelled(self):
        """L6: a pin to x/app:v2 (short) and a unit floating on docker.io/x/app:v2 pull it once."""
        write(self.qdir + "/p/p.container", "[Container]\nImage=x/app:v1\n")
        write(self.qdir + "/f/f.container", "[Container]\nImage=docker.io/x/app:v2\n")
        self.host({"x/app:v1": "v1", "docker.io/x/app:v2": "v2-old"}, {"docker.io/x/app:v2": "v2-new"},
                  {"p.service": self.qdir + "/p/p.container", "f.service": self.qdir + "/f/f.container"})
        self.h.tags, self.h.newer = NormTags(self.h.tags), NormTags(self.h.newer)
        out = self.plan([("x/app:v1", "pin-update", "v2"), ("docker.io/x/app:v2", "update", None)])
        self.assertEqual(sorted(im["spelling"] for im in out["request"]["images"]), ["docker.io/x/app:v2", "x/app:v1"])
        self.assertEqual(sorted(im["pull"] for im in out["request"]["images"]), ["docker.io/x/app:v2", "docker.io/x/app:v2"])
        res = self.run_update(out["request"])
        self.assertNotIn("error", res, res.get("error"))
        self.assertEqual(self.h.pulls, ["docker.io/x/app:v2"])
        self.assertEqual(self.h.running["p.service"], hid("v2-new"))

class Helper(unittest.TestCase):
    def test_active_since_is_an_epoch_in_the_hosts_time_zone(self):
        """systemctl prints local time; the page's browser may be elsewhere, so the helper sends an epoch."""
        import time
        ns = load("quadlet.py", "refs.py", "helper.py")
        old = os.environ.get("TZ")
        try:
            for tz, want in (("UTC", 1793792831), ("America/Chicago", 1793792831 + 6 * 3600)):
                os.environ["TZ"] = tz
                time.tzset()
                self.assertEqual(ns["timestamp_epoch"]("Wed 2026-11-04 11:47:11 %s" % time.tzname[0]), want)
            self.assertIsNone(ns["timestamp_epoch"]("n/a"))
            self.assertIsNone(ns["timestamp_epoch"](""))
            self.assertIsNone(ns["timestamp_epoch"](None))
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()


class LocalImageIds(unittest.TestCase):
    """helper.py resolves each Image= to the local image podman runs, so the page can tell when the update
    report's record of local images is out of date (pulled, tagged or removed by hand)."""

    def resolve(self, refs, names, ids):
        ns = load("quadlet.py", "refs.py", "helper.py")
        calls = []

        def fake_run(argv, timeout=60):  # podman image inspect --format {{.Id}} -- REF...
            calls.append(argv[6:])
            self.assertEqual(argv[:6], ["podman", "image", "inspect", "--format", "{{.Id}}", "--"])
            found = [ids[r] for r in argv[6:] if r in ids]
            if len(found) < len(argv[6:]):
                return 125, "".join(i + "\n" for i in found), "Error: image not known"
            return 0, "".join(i + "\n" for i in found), ""
        ns["run"] = fake_run
        return ns["local_image_ids"](refs, [{"Names": names}]), calls

    def test_one_batched_inspect(self):
        out, calls = self.resolve(["alpine:3", "docker.io/library/busybox:1.38.0"],
                                  ["docker.io/library/alpine:3", "docker.io/library/busybox:1.38.0"],
                                  {"alpine:3": "a" * 64, "docker.io/library/busybox:1.38.0": "b" * 64})
        self.assertEqual(out, {"alpine:3": "a" * 12, "docker.io/library/busybox:1.38.0": "b" * 12})
        self.assertEqual(len(calls), 1)

    def test_an_image_that_isnt_pulled_is_none_and_stays_out_of_the_batch(self):
        out, calls = self.resolve(["alpine:3", "grafana/grafana:12.4.11"], ["docker.io/library/alpine:3"],
                                  {"alpine:3": "a" * 64})
        self.assertEqual(out, {"alpine:3": "a" * 12, "grafana/grafana:12.4.11": None})
        self.assertEqual(calls, [["alpine:3"]])

    def test_a_short_name_resolves_as_podman_does(self):
        """`podman tag <id> postgres:16` makes localhost/postgres:16, which podman runs for postgres:16"""
        out, calls = self.resolve(["postgres:16"], ["localhost/postgres:16", "docker.io/library/postgres:16"],
                                  {"postgres:16": "c" * 64})
        self.assertEqual(out, {"postgres:16": "c" * 12})

    def test_a_name_podman_cant_resolve_falls_back_to_one_call_each(self):
        out, calls = self.resolve(["alpine:3", "x/app:v2"], ["docker.io/library/alpine:3", "docker.io/x/app:v2"],
                                  {"alpine:3": "a" * 64})
        self.assertEqual(out, {"alpine:3": "a" * 12, "x/app:v2": None})
        self.assertEqual(calls, [["alpine:3", "x/app:v2"], ["alpine:3"], ["x/app:v2"]])


class FakeRegistry(object):
    def __init__(self, tags, digest_of, tags_error=None):
        self.blocked = set()
        self.tag_list, self.digest_of, self.tags_error = tags, digest_of, tags_error
        self.heads = []

    def tags(self, registry, repo):
        if self.tags_error:
            raise self.tags_error
        return list(self.tag_list)

    def head_digest(self, registry, repo, tag):
        self.heads.append(tag)
        return self.digest_of.get(tag)

    def config(self, registry, repo, digest, arch, cache):
        return {"labels": {}, "env": [], "created": None}


class DigestVersion(unittest.TestCase):
    """An image without a version label is named by finding a tag with its digest. alpine:3 pulled when it
    was 3.20.6 is 28 tags behind 3.24.6: past the 8 newest the remote digest is matched against."""

    TAGS = ["3"] + ["3.%d.%d" % (minor, patch) for minor in range(25) for patch in range(7)]

    def check(self, local_tag, tag_cache, tags_error=None):
        ns = load("updates.py")
        digests = dict((t, "sha256:" + t) for t in self.TAGS[1:])
        digests["3"] = digests["3.24.6"]
        reg = FakeRegistry(self.TAGS, digests, tags_error and ns["RegistryError"](tags_error))
        img = {"Id": "f" * 64, "RepoDigests": ["docker.io/library/alpine@sha256:" + local_tag],
               "RepoTags": ["docker.io/library/alpine:3"], "Created": None, "Config": {"Labels": None, "Env": []}}
        r = ns["check_image"](reg, {"ref": "alpine:3", "units": ["canary/canary.container"]}, img, ("amd64", None),
                              {}, tag_cache)
        return r, reg.heads

    def test_an_old_image_is_named_once_then_from_the_cache(self):
        cache = {}
        r, heads = self.check("3.20.6", cache)
        self.assertEqual((r["current"], r["available"], r["status"], r["bump"]), ("3.20.6", "3.24.6", "update", "minor"))
        self.assertIn("3.20.6", heads)
        self.assertEqual(cache, {"docker.io/library/alpine@sha256:3.20.6": "3.20.6"})
        r, heads = self.check("3.20.6", cache)
        self.assertEqual(r["current"], "3.20.6")
        self.assertNotIn("3.20.6", heads)
        self.assertLessEqual(len(heads), 1 + 8)  # the tag itself, then the newest 8 for the remote digest

    def test_too_old_to_find_is_remembered_too(self):
        cache = {}
        r, heads = self.check("3.0.0", cache)
        self.assertIsNone(r["current"])
        self.assertEqual(len(heads), 1 + 64)
        self.assertEqual(cache, {"docker.io/library/alpine@sha256:3.0.0": None})
        r, heads = self.check("3.0.0", cache)
        self.assertLessEqual(len(heads), 1 + 8)

    def test_nothing_is_remembered_when_the_tags_couldnt_be_listed(self):
        cache = {}
        r, heads = self.check("3.20.6", cache, tags_error="tags/list HTTP 500")
        self.assertIsNone(r["current"])
        self.assertEqual(cache, {})


class HelperFixes(Env):
    def test_plaintext_secret_lint_handles_single_and_midword_quotes(self):
        ns = load("quadlet.py", "refs.py", "helper.py")
        u = {"type": "container", "generatorErrors": [], "stack": "app", "name": "app"}
        sections = {"Container": {"Environment": [
            "'PASSWORD=my secret'",
            'DB_PASSWORD="other secret" USER=alice',
            'API_KEY="unclosed secret',
        ]}}
        ctx = {"selinux": "disabled", "home": os.environ["HOME"], "quadletDir": self.qdir,
               "noiseDirs": [], "unitPaths": []}
        lints = ns["lints_for"](u, sections, "Container", [], [], ctx)
        sec_lint = [l for l in lints if l["id"] == "plaintext-secret"]
        self.assertEqual(len(sec_lint), 1)
        self.assertEqual(sec_lint[0]["fix"]["toSecret"], ["API_KEY", "DB_PASSWORD", "PASSWORD"])

    def test_walk_does_not_descend_into_app_data_dirs(self):
        ns = load("quadlet.py", "refs.py", "helper.py")
        write(self.qdir + "/app/app.container", "[Container]\nImage=docker.io/library/alpine:3\n")
        write(self.qdir + "/app/data/deep/secret.txt", "nested")
        write(self.qdir + "/app/nested/sub/unit.container", "[Container]\nImage=docker.io/library/alpine:3\n")
        # Make app/data/deep unreadable: walk() must not descend into depth >= 2, so unreadable stays empty
        deep = self.qdir + "/app/data/deep"
        os.chmod(deep, 0)
        try:
            unit_paths = [self.qdir + "/app/app.container", self.qdir + "/app/nested/sub/unit.container"]
            others, datadirs, unreadable = ns["walk"](self.qdir, unit_paths)
            self.assertEqual(unreadable, [])
            self.assertEqual(datadirs, [self.qdir + "/app/data"])
            self.assertEqual(others, [])
        finally:
            os.chmod(deep, 0o755)

    def test_quadlet_dir_prefers_manager_env_over_process_env(self):
        ed = load("quadlet.py", "refs.py", "edit.py")
        os.environ.pop("QUADLET_DIR", None)
        os.environ["XDG_CONFIG_HOME"] = "/from/process"
        self.assertEqual(ed["quadlet_dir"]({"XDG_CONFIG_HOME": "/from/manager", "HOME": "/home/m"}),
                         "/from/manager/containers/systemd")
        self.assertEqual(ed["quadlet_dir"]({"HOME": "/home/m"}),
                         "/home/m/.config/containers/systemd")

    def test_updates_write_json_cleans_tmp_on_error(self):
        ns = load("updates.py")
        target = os.path.join(self.tmp, "cache", "out.json")
        ns["write_json"](target, {"ok": True})
        self.assertEqual(json.loads(read(target)), {"ok": True})
        with self.assertRaises(TypeError):
            ns["write_json"](target, {"bad": object()})
        leftover = [f for f in os.listdir(os.path.dirname(target)) if f.endswith(".tmp")]
        self.assertEqual(leftover, [])

    def test_write_atomic_and_copy_backup_modes(self):
        ed = load("quadlet.py", "refs.py", "edit.py")
        p = os.path.join(self.qdir, "s", "app.container")
        os.makedirs(os.path.dirname(p))
        ed["write_atomic"](p, "[Container]\nImage=alpine:3\n", 0o600)
        self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)
        os.chmod(p, 0o644)
        b = p + ".before-secrets-20261207T000000Z"
        ed["copy_backup"](p, b, 0o600)
        self.assertEqual(os.stat(b).st_mode & 0o777, 0o600)
        self.assertEqual(read(b), read(p))
        with self.assertRaises(FileExistsError):
            ed["copy_backup"](p, b, 0o600)

    def test_registry_refuses_basic_auth_over_http_realm(self):
        ns = load("updates.py")
        reg = ns["Registry"]()
        reg.auths = {"registry.example.com": {"username": "u", "password": "p"}}
        with self.assertRaisesRegex(ns["RegistryError"], "non-HTTPS"):
            reg._authenticate("registry.example.com", "org/app",
                              'Bearer realm="http://auth.example.com/token",service="reg"')
        with self.assertRaisesRegex(ns["RegistryError"], "unsupported auth realm scheme"):
            reg._authenticate("registry.example.com", "org/app",
                              'Bearer realm="file:///etc/passwd",service="reg"')
        # HTTPS -> HTTP downgrade on the same host must also strip Authorization
        import urllib.request
        req = urllib.request.Request("https://auth.example.com/token", headers={"Authorization": "Basic abc"})
        redir = ns["_Redirect"]().redirect_request(req, None, 302, "Found", {}, "http://auth.example.com/token")
        self.assertFalse(redir.has_header("Authorization"))
        same_https = ns["_Redirect"]().redirect_request(req, None, 302, "Found", {}, "https://auth.example.com/v2/token")
        self.assertEqual(same_https.get_header("Authorization"), "Basic abc")

    def test_tildify_and_normalize_image_edge_cases(self):
        ns = load("quadlet.py", "refs.py", "helper.py")
        self.assertEqual(ns["tildify"]("/home/ed/.config/containers/systemd", "/home/ed"), "~/.config/containers/systemd")
        self.assertEqual(ns["tildify"]("/home/ed", "/home/ed"), "~")
        self.assertEqual(ns["tildify"]("/home/edward/data", "/home/ed"), "/home/edward/data")
        self.assertEqual(ns["tildify"]("/etc/foo", "/"), "/etc/foo")
        self.assertEqual(ns["normalize_image"]("$MY_IMAGE"), "$MY_IMAGE")
        self.assertEqual(ns["normalize_image"]("app.image"), "app.image")
        self.assertEqual(ns["normalize_image"]("postgres:16"), "docker.io/library/postgres:16")


class NormTags(dict):
    """Tags as podman resolves them when short names go to docker.io: x/app:v2 is docker.io/x/app:v2."""

    def _k(self, k):
        return k if re.match(r"^[0-9a-f]{64}$", k) else normalize(k)

    def __init__(self, d):
        dict.__init__(self, ((self._k(k), v) for k, v in d.items()))

    def __getitem__(self, k):
        return dict.__getitem__(self, self._k(k))

    def __setitem__(self, k, v):
        dict.__setitem__(self, self._k(k), v)

    def __contains__(self, k):
        return dict.__contains__(self, self._k(k))

    def get(self, k, d=None):
        return dict.get(self, self._k(k), d)

    def pop(self, k, *d):
        return dict.pop(self, self._k(k), *d)


def normalize(ref):
    return load("quadlet.py", "refs.py")["normalize_image"](ref)


if __name__ == "__main__":
    unittest.main(verbosity=2)
