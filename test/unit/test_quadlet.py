#!/usr/bin/python3
# quadlet.py against podman's own generator: `make unit-check`. Each tree is generated for real (when the
# generator is installed) and the resolver's view must match: which units generate, the merged [X-<Type>]
# entries, the mounts. The expected values are also written out, so the tests mean something without podman.

import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import time
import unittest

LIB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src", "lib")
GEN = next((g for g in ("/usr/libexec/podman/quadlet",) if os.access(g, os.X_OK)), None)


def load(*names):
    parts = []
    for n in names:
        with open(os.path.join(LIB, n), encoding="utf-8") as f:
            parts.append(f.read())
    src = "AS_LIBRARY = True\n" + "\n".join(parts)
    ns = {"__name__": "quadlets_test"}
    exec(compile(src, "+".join(names), "exec"), ns)
    return ns


Q = load("quadlet.py")


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(textwrap.dedent(text).lstrip())


class Tree(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="quadlet-test-")
        self.r = [os.path.join(self.tmp, "r%d" % i) for i in range(3)]
        for r in self.r:
            os.makedirs(r)

    def tearDown(self):
        for root, dirs, _ in os.walk(self.tmp):
            for d in dirs:
                try:
                    os.chmod(os.path.join(root, d), 0o755)
                except OSError:
                    pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def roots(self, n=2):
        return [{"path": p, "users": False} for p in self.r[:n]]

    def scan(self, n=2):
        return Q["scan"](self.roots(n), Q["base_context"]({"HOME": self.tmp}))

    def generate(self, n=2):
        """(services {name: text}, parsed stderr) from the real generator, or None without podman"""
        if not GEN:
            return None
        env = dict(os.environ, QUADLET_UNIT_DIRS=":".join(self.r[:n]))
        p = subprocess.run([GEN, "--user", "--dryrun"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, env=env, timeout=60)
        return Q["parse_dryrun_blocks"](p.stdout), Q["parse_generator"](p.returncode, p.stderr)

    def generating(self, sc):
        """Services the resolver says the generator writes (conversion errors aside)."""
        return {u["service"]: u for u in sc["units"] if u["state"] == "enabled"}

    def check_against_generator(self, sc, n=2, converting_fails=()):
        res = self.generate(n)
        if res is None:
            return None
        blocks, parsed = res
        mine = {s: u for s, u in self.generating(sc).items() if u["name"] not in converting_fails}
        self.assertEqual(sorted(blocks), sorted(mine))
        for svc, text in blocks.items():
            u = mine[svc]
            self.assertEqual(Q["source_path"](text), u["path"])
            self.assertEqual(Q["cross_check"](u, text), "matched", "%s: %r vs %r" % (
                svc, Q["xblock"](text, u["ext"]), [(e["key"], e["value"]) for e in u["entries"]]))
            argv = Q["exec_start_argv"](text)
            vols = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
            for m, v in zip([m for m in u["mounts"] if m["key"] == "Volume" and m["kind"] != "anonymous"],
                            [v for v in vols if ":" in v]):
                src = v.split(":", 1)[0]
                if m["kind"] == "bind" and m["spelling"] in ("relative", "absolute"):
                    self.assertEqual(src, m["path"])
                elif m["kind"] in ("named", "volume-unit") and m["name"]:
                    self.assertEqual(src, m["name"])
        return blocks, parsed


class Precedence(Tree):
    def test_dropin_order_specificity_then_search_order(self):
        r0, r1 = self.r[0], self.r[1]
        write(r1 + "/t/x.container", "[Container]\nImage=docker.io/a:1\n")
        write(r1 + "/t/x.container.d/10.conf", "[Container]\nLabel=own\n")
        write(r1 + "/t/container.d/10.conf", "[Container]\nLabel=type-r1\n")
        write(r0 + "/s/container.d/10.conf", "[Container]\nLabel=type-r0\n")
        write(r0 + "/s/container.d/20.conf", "[Container]\nLabel=type-r0-20\n")
        write(r1 + "/t/foo-bar.container", "[Container]\nImage=docker.io/b:1\n")
        write(r1 + "/t/foo-.container.d/a.conf", "[Container]\nLabel=dash\n")
        write(r1 + "/t/tpl@.container", "[Container]\nImage=docker.io/c:1\n")
        write(r1 + "/t/tpl@.container.d/a.conf", "[Container]\nLabel=tpl\n")
        os.symlink("tpl@.container", r1 + "/t/tpl@inst.container")
        sc = self.scan()
        by = {u["name"]: u for u in sc["units"]}
        labels = lambda n: Q["effective"](by[n]["entries"], "Container", "Label")
        self.assertEqual(labels("x.container"), ["own", "type-r0-20"])
        self.assertEqual(labels("foo-bar.container"), ["type-r0", "type-r0-20", "dash"])
        self.assertEqual(labels("tpl@inst.container"), ["type-r0", "type-r0-20", "tpl"])
        self.assertEqual(by["tpl@inst.container"]["service"], "tpl@inst.service")
        self.check_against_generator(sc)

    def test_dropin_dir_names(self):
        self.assertEqual(Q["dropin_dir_names"]("foo-bar-baz.container"),
                         ["foo-bar-baz.container.d", "foo-bar-.container.d", "foo-.container.d", "container.d"])
        self.assertEqual(Q["dropin_dir_names"]("web@1.container"),
                         ["web@1.container.d", "web@.container.d", "container.d"])

    def test_resets_quotes_and_continuations(self):
        write(self.r[0] + "/a/a.container", """
            [Container]
            Image=docker.io/a:1
            Volume=one:/one
            Volume=
            Volume=two:/two
            ContainerName="quoted"
            Environment=A=1\\
            B=2
            Environment=C=1 \\
              D=2
            PodmanArgs=--x \\
            # comment inside
              --y
            Pull=always
            """)
        write(self.r[0] + "/a/a.container.d/z.conf", "[Container]\nPull=\n")
        sc = self.scan()
        u = next(u for u in sc["units"] if u["name"] == "a.container")
        self.assertEqual(Q["effective"](u["entries"], "Container", "Volume"), ["two:/two"])
        self.assertEqual(Q["effective"](u["entries"], "Container", "ContainerName", True), "quoted")
        self.assertEqual(Q["effective"](u["entries"], "Container", "Environment"), ["A=1B=2", "C=1 D=2"])
        self.assertEqual(Q["effective"](u["entries"], "Container", "PodmanArgs"), ["--x --y"])
        self.assertEqual(Q["effective"](u["entries"], "Container", "Pull", True), "")
        self.check_against_generator(sc)

    def test_broken_file_claims_nothing_good_file_in_dropped_dir_claims(self):
        r0, r1 = self.r[0], self.r[1]
        write(r0 + "/a/bad.container", "[Container\nImage=docker.io/a:1\n")
        write(r0 + "/a/good.container", "[Container]\nImage=docker.io/a:1\n")
        write(r1 + "/b/bad.container", "[Container]\nImage=docker.io/a:low\n")
        write(r1 + "/b/good.container", "[Container]\nImage=docker.io/a:low\n")
        sc = self.scan()
        st = {(u["root"], u["name"]): u["state"] for u in sc["units"]}
        self.assertEqual(st[(0, "bad.container")], "error")
        self.assertEqual(st[(0, "good.container")], "dropped")
        self.assertEqual(st[(1, "bad.container")], "enabled")  # the broken copy above doesn't shadow it
        self.assertEqual(st[(1, "good.container")], "shadowed")
        res = self.check_against_generator(sc)
        if res:
            self.assertEqual([os.path.basename(p) for p, _ in res[1]["loadErrors"]], ["bad.container"])

    def test_devnull_unit_and_dropin(self):
        write(self.r[0] + "/a/x.container", "[Container]\nImage=docker.io/a:1\nLabel=keep\n")
        os.makedirs(self.r[0] + "/a/x.container.d")
        write(self.r[0] + "/a/container.d/10.conf", "[Container]\nLabel=masked-away\n")
        os.symlink("/dev/null", self.r[0] + "/a/x.container.d/10.conf")
        write(self.r[1] + "/b/v.volume", "[Volume]\n")
        os.symlink("/dev/null", self.r[0] + "/a/v.volume")
        sc = self.scan()
        x = next(u for u in sc["units"] if u["name"] == "x.container")
        self.assertEqual(Q["effective"](x["entries"], "Container", "Label"), ["keep"])
        v = [u for u in sc["units"] if u["name"] == "v.volume"]
        self.assertEqual([u["state"] for u in v], ["enabled", "shadowed"])
        self.check_against_generator(sc)

    def test_hidden_dotd_stack_symlinked_stack(self):
        r0 = self.r[0]
        write(r0 + "/t/.hidden.container", "[Container]\nImage=docker.io/h:1\n")
        write(r0 + "/stack.d/sd.container", "[Container]\nImage=docker.io/sd:1\n")
        write(self.tmp + "/elsewhere/lnk/l.container", "[Container]\nImage=docker.io/l:1\nVolume=./data:/d\n")
        os.symlink(self.tmp + "/elsewhere/lnk", r0 + "/lnk")
        os.symlink(r0 + "/loop", r0 + "/loop")  # a symlink loop is not followed forever
        sc = self.scan()
        names = {u["name"]: u for u in sc["units"]}
        self.assertIn(".hidden.container", names)
        self.assertNotIn("sd.container", names)
        self.assertEqual(names["l.container"]["path"], self.tmp + "/elsewhere/lnk/l.container")
        self.assertEqual(names["l.container"]["rel"], "lnk/l.container")
        self.assertEqual(names["l.container"]["mounts"][0]["path"], self.tmp + "/elsewhere/lnk/data")
        self.check_against_generator(sc)

    def test_directory_named_like_a_unit_is_a_load_error(self):
        write(self.r[0] + "/a/ok.container", "[Container]\nImage=docker.io/a:1\n")
        os.makedirs(self.r[0] + "/a/dir.container")
        sc = self.scan()
        st = {u["name"]: u["state"] for u in sc["units"]}
        self.assertEqual(st, {"dir.container": "error", "ok.container": "dropped"})
        self.check_against_generator(sc)

    def test_root_order(self):
        write(self.r[0] + "/x.container", "[Container]\nImage=docker.io/a:first\n")
        write(self.r[1] + "/x.container", "[Container]\nImage=docker.io/a:second\n")
        sc = self.scan()
        self.assertEqual(sc["winners"]["x.container"]["root"], 0)
        self.check_against_generator(sc)

    @unittest.skipIf(os.getuid() == 0, "root reads everything")
    def test_unreadable_directory(self):
        write(self.r[0] + "/a/a.container", "[Container]\nImage=docker.io/a:1\n")
        os.makedirs(self.r[0] + "/a/data/inner")
        os.chmod(self.r[0] + "/a/data", 0)
        sc = self.scan()
        self.assertEqual([e["dir"] for e in sc["dirErrors"]], [self.r[0] + "/a/data"])
        self.assertEqual([p["what"] for p in sc["problems"]], ["unreadable-dir"])  # our own dir: incomplete
        res = self.generate()
        if res:
            blocks, parsed = res
            self.assertIn("a.service", blocks)
            self.assertIn(self.r[0] + "/a/data", [d for d, _ in parsed["unreadable"]])

    def test_users_root_skips_numeric_children(self):
        users = self.r[0]
        write(users + "/1000/x.container", "[Container]\nImage=docker.io/a:1\n")
        write(users + "/shared/y.container", "[Container]\nImage=docker.io/a:1\n")
        dirs, _ = Q["search_dirs"]([{"path": users, "users": True}, {"path": users + "/1000", "users": False}])
        self.assertEqual([(d["root"], d["rel"]) for d in dirs], [(0, ""), (0, "shared"), (1, "")])


class Sources(unittest.TestCase):
    def ctx(self, **kw):
        c = {"unitDir": "/home/u/.config/containers/systemd/app", "home": "/home/u", "uid": 1000, "gid": 1000,
             "user": "u", "group": "u", "runtime": "/run/user/1000", "service": "app.service",
             "volumeNames": {"db.volume": "custom-db"}}
        c.update(kw)
        return c

    def test_table(self):
        cases = [
            ("Volume", "data:/d", "named", "data"),
            ("Volume", "./data:/d", "bind", "/home/u/.config/containers/systemd/app/data"),
            ("Volume", ".hidden:/d", "bind", "/home/u/.config/containers/systemd/app/.hidden"),
            ("Volume", "../up:/d", "bind", "/home/u/.config/containers/systemd/up"),
            ("Volume", "%h/x:/d", "bind", "/home/u/x"),
            ("Volume", "%N-data:/d", "named", "app-data"),
            ("Volume", "db.volume:/d", "volume-unit", "custom-db"),
            ("Volume", "other.volume:/d", "volume-unit", "systemd-other"),
            ("Volume", "/abs:/d:ro,Z", "bind", "/abs"),
            ("Volume", "/anon", "anonymous", None),
            ("Volume", "data/sub:/d", "invalid", None),
            ("Volume", "~/t:/d", "invalid", None),
            ("Mount", "type=bind,source=./c,destination=/c", "bind", "/home/u/.config/containers/systemd/app/c"),
            ("Mount", "type=bind,src=rel,dst=/c", "invalid", None),
            ("Mount", "type=volume,source=mv,destination=/m", "named", "mv"),
            ("Mount", "source=mv2,destination=/m", "named", "mv2"),
            ("Mount", "type=volume,source=./x,destination=/m", "invalid", None),
            ("Mount", "type=image,source=docker.io/x:1,destination=/i", "image", "docker.io/x:1"),
            ("Mount", "type=tmpfs,destination=/t", "other", None),
            ("Mount", '"type=bind","source=/q,x",destination=/q', "bind", "/q,x"),
        ]
        for key, raw, kind, value in cases:
            m = Q["classify_source"](key, raw, self.ctx())
            self.assertEqual(m["kind"], kind, raw)
            if value:
                self.assertEqual(m["path"] if kind == "bind" else m["name"], value, raw)

    def test_patterns(self):
        m = Q["classify_source"]("Volume", "%H-x:/d", self.ctx())
        self.assertEqual((m["kind"], m["name"]), ("named", None))
        self.assertRegex("myhost-x", m["pattern"])
        self.assertNotRegex("other", m["pattern"])
        m = Q["classify_source"]("Volume", "%N-data:/d", self.ctx(service=None))
        self.assertEqual(m["kind"], "named")
        self.assertRegex("anything-data", m["pattern"])
        m = Q["classify_source"]("Mount", "type=glob,source=/dev/dri/*,destination=/dev/dri", self.ctx())
        self.assertEqual(m["kind"], "bind")
        self.assertTrue(m["pattern"])

    def test_span_rewrites_in_place(self):
        raw = "./data:/var/lib/x:Z"
        m = Q["classify_source"]("Volume", raw, self.ctx())
        self.assertEqual(raw[m["start"]:m["end"]], "./data")
        raw = "type=bind,source=./c,destination=/c"
        m = Q["classify_source"]("Mount", raw, self.ctx())
        self.assertEqual(raw[m["start"]:m["end"]], "./c")


class GeneratorOutput(unittest.TestCase):
    def test_line_classes(self):
        err = "\n".join([
            'quadlet-generator[1]: Loading source unit file /q/a.container',
            'quadlet-generator[1]: error loading "/q/b.container", file contains line 1: "[x" which is not',
            'error loading "/q/c.container", key file does not start with a group',
            'quadlet-generator[1]: converting "d.container": unsupported key \'Ports\' in group \'Container\' in /q/d.container',
            'quadlet-generator[1]: Error occurred walking sub directories "/q/data": open /q/data: permission denied',
            'quadlet-generator[1]: open /q/data: permission denied',
            'quadlet-generator[1]: error reading directory "/q/data/a.container.d", open /q/data/a.container.d: permission denied',
            'quadlet-generator[1]: Warning: d.container specifies the image "x"',
            'quadlet-generator[1]: processing encountered some errors',
        ])
        r = Q["parse_generator"](1, err)
        self.assertEqual([p for p, _ in r["loadErrors"]], ["/q/b.container", "/q/c.container"])
        self.assertEqual([n for n, _ in r["convertErrors"]], ["d.container"])
        self.assertEqual(sorted(set(d for d, _ in r["unreadable"])), ["/q/data"])
        self.assertEqual([d for d, _ in r["dropinDirErrors"]], ["/q/data/a.container.d"])
        self.assertEqual(r["unknown"], [])

    def test_exit_status_rules(self):
        F = Q["Failure"]
        with self.assertRaises(F):
            Q["parse_generator"](1, "quadlet-generator[1]: something odd\n")
        with self.assertRaises(F):  # an explained error next to one we don't understand
            Q["parse_generator"](1, 'converting "a.container": bad\nsomething odd\n')
        with self.assertRaises(F):
            Q["parse_generator"](2, 'converting "a.container": bad\n')
        r = Q["parse_generator"](0, "something new\n")
        self.assertEqual(r["warnings"], ["something new"])

    def test_exec_split(self):
        self.assertEqual(Q["exec_start_argv"]('ExecStart=/usr/bin/podman run -v "\\"q\\":/q" --name x a:1\n'),
                         ["/usr/bin/podman", "run", "-v", '"q":/q', "--name", "x", "a:1"])

    def test_normalize_ignores_generator_option_order(self):
        """podman 5.8.2 emits --label and --env groups in either order for the same tree (test VM)."""
        a = ('[Unit]\nSourcePath=/q/p.container\n\n[X-Container]\nEnvironment=A=1\nLabel=l=1\n[Service]\n'
             'ExecStart=/usr/bin/podman run --name p --rm -d -v d:/x --env A=1 --env B=2 --label l=1 '
             '--health-cmd "x\\x20y" img:1 sleep infinity\n')
        b = a.replace("--env A=1 --env B=2 --label l=1", "--label l=1 --env A=1 --env B=2")
        n = lambda t: Q["normalize_text"](t, [("/q", "<r1:>")])
        self.assertNotEqual(a, b)
        self.assertEqual(n(a), n(b))
        self.assertNotEqual(n(a), n(a.replace("--env B=2", "--env B=3")))
        self.assertNotEqual(n(a), n(a.replace("img:1", "img:2")))
        self.assertNotEqual(n(a), n(a.replace("Environment=A=1\nLabel=l=1", "Label=l=1\nEnvironment=A=1")))
        self.assertEqual(Q["canonical_exec"]("ExecStop=/bin/true"), "ExecStop=/bin/true")

    def test_tree_paths_replaced_like_one_regex_per_dir(self):
        """replace_tree_paths gives what the old re.sub per dir (longest first) gave, on the paths units hold."""
        dirs = {"/h/q": "r0:", "/h/q/forgejo": "r0:forgejo", "/h/q/forgejo/data": "r0:forgejo/data",
                "/h/q/plausible": "r0:plausible", "/h/q2": "r1:"}

        def old(t):
            for p, k in sorted(dirs.items(), key=lambda x: -len(x[0])):
                t = re.sub(re.escape(p) + r"(?=/|\s|$|\"|:)", "<%s>" % k, t)
            return t
        for t in ["SourcePath=/h/q/forgejo/forgejo.container\n",
                  "ExecStart=/usr/bin/podman run -v /h/q/forgejo/data:/data:Z -v /h/q/forgejo/datax:/x img\n",
                  'Environment="A=/h/q/plausible" B=/h/q2/c.env\n',
                  "X=/h/q/forgejo/data/\nY=/h/q\nZ=/h/qq /h/q/plausible-conf.env /h/q2\n",
                  "--mount=type=bind,source=/h/q/forgejo,destination=/d\n"]:
            self.assertEqual(Q["replace_tree_paths"](t, dirs), old(t), t)

    def test_normalize_is_fast_with_thousands_of_dirs(self):
        """App data inside the stacks gives thousands of tree dirs; the inventory took minutes."""
        dirs = [("/home/u/.config/containers/systemd/s%d/data/d%d" % (i % 20, i), "r0:s%d/data/d%d" % (i % 20, i))
                for i in range(6000)]
        text = "".join("[Unit]\nSourcePath=/home/u/.config/containers/systemd/s%d/a.container\n"
                       "ExecStart=/usr/bin/podman run -v /home/u/.config/containers/systemd/s%d/data/d%d:/d img\n"
                       % (i, i, i * 20 + i) for i in range(20))
        start = time.time()
        for _ in range(100):
            out = Q["normalize_text"](text, dirs)
        self.assertLess(time.time() - start, 5)
        self.assertIn("-v <r0:s3/data/d63>:/d", out)

    def test_live_generation_keeps_running_units_whose_configuration_is_gone(self):
        """D1: after a reload dropped b.service it still runs (not-found, active); systemd keeps no SourcePath."""
        rt = tempfile.mkdtemp(prefix="quadlet-live-")
        try:
            os.makedirs(rt + "/systemd/generator")
            with open(rt + "/systemd/generator/a.service", "w") as f:
                f.write("[Unit]\nSourcePath=/q/a.container\n[Service]\nExecStart=/bin/true\n")
            saved = Q["_qrun"], Q["show_units"]
            Q["_qrun"] = lambda argv, **kw: (0, "a.service loaded active running a\nb.service not-found active "
                                                "running b\nc.service not-found inactive dead c\n", "")
            Q["show_units"] = lambda names, props: {
                "a.service": {"Id": "a.service", "LoadState": "loaded", "ActiveState": "active",
                              "SourcePath": "/q/a.container", "FragmentPath": rt + "/systemd/generator/a.service"},
                "b.service": {"Id": "b.service", "LoadState": "not-found", "ActiveState": "active"},
                "c.service": {"Id": "c.service", "LoadState": "not-found", "ActiveState": "inactive"}}
            try:
                live = Q["live_generation"]({"XDG_RUNTIME_DIR": rt})
            finally:
                Q["_qrun"], Q["show_units"] = saved
            self.assertEqual(sorted(live["services"]), ["a.service"])
            self.assertEqual(live["orphans"], ["b.service"])
        finally:
            shutil.rmtree(rt, ignore_errors=True)

    def test_f9_running_template_instance_is_not_a_pending_unload(self):
        """F9: systemd runs web@one.service from the generated web@.service; it isn't unloaded by a reload."""
        A = {"web@.service": {"key": "r0:w/web@.container", "norm": "x"}}
        live = {"services": {
            "web@one.service": {"loaded": "loaded", "active": "active", "key": "r0:w/web@.container", "norm": None,
                                "needReload": False},
            "gone@one.service": {"loaded": "loaded", "active": "active", "key": "r0:g/gone@.container", "norm": None,
                                 "needReload": False}}}
        pend = Q["live_pending"](A, A, live)
        self.assertEqual([p["service"] for p in pend["pendingUnloads"]], ["gone@one.service"])
        self.assertEqual(pend["pendingSwitches"], [])
        live["services"]["web@one.service"]["needReload"] = True
        self.assertEqual([p["service"] for p in Q["live_pending"](A, A, live)["pendingExternal"]], ["web@one.service"])

    def test_env_unescape(self):
        self.assertEqual(Q["_unescape_env"]("$'a\\nb\\x41'"), "a\nbA")
        self.assertEqual(Q["_unescape_env"]("plain"), "plain")


class Fingerprint(Tree):
    """F1: the review's fingerprint covers podman's configuration, not the app data that lives next to it."""

    def fp(self):
        return Q["fingerprint"](Q["scan"]([{"path": self.r[0], "users": False}], Q["base_context"]({"HOME": self.tmp})))

    def test_app_data_churn_keeps_it(self):
        q = self.r[0]
        write(q + "/kuma/kuma.container", "[Container]\nImage=docker.io/x:1\nVolume=./data:/data\n")
        write(q + "/kuma/data/db.sqlite", "1")
        os.makedirs(q + "/kuma/data/conf.d")  # an app's own conf.d: never a drop-in directory
        write(q + "/kuma/data/conf.d/site.conf", "a")
        fp = self.fp()
        os.makedirs(q + "/kuma/data/cache/ab/cd")
        write(q + "/kuma/data/cache/ab/cd/blob", "x")
        write(q + "/kuma/data/db.sqlite-wal", "2")
        write(q + "/kuma/data/conf.d/site.conf", "b")
        os.chmod(q + "/kuma/data", 0o700)
        os.chmod(q + "/kuma/data/cache", 0o750)
        os.makedirs(q + "/newdir/sub")  # a directory without units
        self.assertEqual(self.fp(), fp)

    def test_configuration_changes_change_it(self):
        q = self.r[0]
        unit = q + "/s/a.container"
        write(unit, "[Container]\nImage=docker.io/x:1\n")
        os.makedirs(self.tmp + "/t1")
        os.makedirs(self.tmp + "/t2")
        os.symlink(self.tmp + "/t1", q + "/lnk")
        fp = self.fp()
        changes = [
            lambda: write(q + "/s/a.container.d/10.conf", "[Container]\nLabel=x=1\n"),  # a new drop-in
            lambda: os.chmod(q + "/s/a.container.d/10.conf", 0o600),  # its mode
            lambda: os.chmod(unit, 0o600),  # the unit's mode
            lambda: write(q + "/s/container.d/20.conf", "[Container]\nLabel=y=1\n"),  # a type drop-in
            lambda: (os.unlink(q + "/lnk"), os.symlink(self.tmp + "/t2", q + "/lnk")),  # a directory link target
            lambda: write(q + "/s/b.container.disabled", "[Container]\nImage=docker.io/x:1\n"),  # a disabled unit
            lambda: write(q + "/t/c.container", "[Container]\nImage=docker.io/x:1\n"),  # a new stack
            lambda: os.chmod(q + "/s", 0o700),  # a stack directory's mode
        ]
        for i, change in enumerate(changes):
            change()
            new = self.fp()
            self.assertNotEqual(new, fp, i)
            fp = new


class AppDataLinks(Tree):
    """L7: a looping or unreadable link among app data is a note; it makes nothing incomplete or untrusted."""

    @unittest.skipIf(os.getuid() == 0, "root reads everything")
    def test_links_in_app_data(self):
        q = self.r[0]
        write(q + "/s/a.container", "[Container]\nImage=docker.io/x:1\nVolume=./data:/data\n")
        os.makedirs(q + "/s/data")
        os.symlink("loop", q + "/s/data/loop")
        os.symlink("/root/.bashrc" if not os.access("/root", os.X_OK) else "/nonexistent/x", q + "/s/data/secret")
        sc = Q["scan"]([{"path": q, "users": False}], Q["base_context"]({"HOME": self.tmp}))
        self.assertEqual(sc["problems"], [])
        self.assertEqual(sorted(os.path.basename(n["dir"]) for n in sc["notes"] if n["what"] == "unresolvable"),
                         ["loop"] if os.access("/root", os.X_OK) else ["loop", "secret"])
        a = [u for u in sc["units"] if u["name"] == "a.container"][0]
        self.assertEqual(a["dropinErrors"] + a["dropinDirErrors"], [])
        refs = load("quadlet.py", "refs.py")["quadlet_references"](sc, {"services": {}, "parsed": {"unreadable": []}}, q)
        self.assertEqual(refs["complete"], {"volumes": True, "networks": True, "images": True})
        # a link named like a unit is something podman would read: still a problem
        os.symlink("x.container", q + "/s/x.container")
        sc = Q["scan"]([{"path": q, "users": False}], Q["base_context"]({"HOME": self.tmp}))
        self.assertTrue(sc["problems"])


class Kube(unittest.TestCase):
    """KUBE-SCOPE: .kube sources are listed in every state; their YAML is never opened."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="quadlet-kube-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_sources_and_refusal(self):
        q = self.tmp
        os.makedirs(q + "/a")
        os.makedirs(q + "/b")
        os.makedirs(q + "/c")
        with open(q + "/a/x.kube", "w") as f:
            f.write("[Kube]\nYaml=missing.yaml\n")
        with open(q + "/b/x.kube", "w") as f:  # shadowed by a/x.kube
            f.write("[Kube]\nYaml=x.yaml\n")
        with open(q + "/c/y.kube.disabled", "w") as f:
            f.write("[Kube]\nYaml=y.yaml\n")
        os.symlink("/dev/null", q + "/c/z.kube")
        with open(q + "/c/app.container", "w") as f:
            f.write("[Container]\nImage=x\n")
        sc = Q["scan"]([{"path": q, "users": False}], Q["base_context"]())
        self.assertEqual(Q["kube_sources"](sc), [q + "/a/x.kube", q + "/b/x.kube", q + "/c/y.kube.disabled",
                                                 q + "/c/z.kube"])
        self.assertEqual(Q["kube_refusal"](sc, "removing volumes and images", q),
                         "Kube units are present (a/x.kube, b/x.kube, c/y.kube.disabled, c/z.kube). Their YAML isn't "
                         "inspected, so removing volumes and images can't be proven safe.")
        self.assertFalse(sc["problems"])  # the missing Yaml= file isn't looked at
        for k in ("kube_yaml", "yaml_tokens", "yaml_refs", "kube_files"):
            self.assertNotIn(k, Q)
        shutil.rmtree(q + "/a")
        shutil.rmtree(q + "/b")
        os.unlink(q + "/c/y.kube.disabled")
        os.unlink(q + "/c/z.kube")
        self.assertIsNone(Q["kube_refusal"](Q["scan"]([{"path": q, "users": False}], Q["base_context"]()), "x", q))


if __name__ == "__main__":
    unittest.main(verbosity=2)
