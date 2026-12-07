#!/usr/bin/python3
# cockpit-quadlets update checker: read-only.
# Compares the images the quadlets use against their registries and prints one JSON UpdatesReport
# (see types.ts). Runs as the logged-in user. Python 3.6+ stdlib only.
#
# argv[1]: JSON [{"ref": "<Image= as written>", "units": ["stack/file.container", ...]}]
# --cached-only: print the last report from the cache (or null) without touching the network.
#
# Registry etiquette: HEAD requests (free on Docker Hub) find the tag's digest; manifests and configs
# (counted as pulls) are only fetched when the remote digest differs from every local one, and configs
# are cached by digest forever since they are immutable. Naming an image without a version label by its
# digest HEADs the newest tags of its family; for the local image that can mean up to LOCAL_SCAN_LIMIT
# tags (one pulled long ago is far back), once: the tag a digest was found under is cached by digest.

import base64
import collections
import hashlib
import json
import os
import platform
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

CACHE_DIR = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "cockpit-quadlets")
REPORT_CACHE = os.path.join(CACHE_DIR, "updates.json")
CONFIG_CACHE = os.path.join(CACHE_DIR, "configs.json")
# "registry/repo@digest" -> the tag the digest was found under (null: not among the tags searched)
DIGEST_TAGS_CACHE = os.path.join(CACHE_DIR, "digest-tags.json")
# Candidate tags HEADed to name a digest: the remote one is a recent build, the local one can be old
REMOTE_SCAN_LIMIT = 8
LOCAL_SCAN_LIMIT = 64
TIMEOUT = 15
UA = "cockpit-quadlets"
MANIFEST_ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])
DOCKER_ALIASES = ("docker.io", "index.docker.io", "registry-1.docker.io", "registry.hub.docker.com")
DATABASES = {"mysql", "mariadb", "postgres", "postgis", "mongo", "mongodb", "redis", "valkey", "keydb",
             "clickhouse-server", "clickhouse", "cassandra", "couchdb", "influxdb", "timescaledb",
             "elasticsearch", "opensearch", "memcached", "percona-server", "cockroach", "neo4j"}
# Env vars that carry the app version, by repo basename (besides the generic <BASENAME>_VERSION)
ENV_ALIASES = {"postgres": ["PG_VERSION"], "postgis": ["PG_VERSION"], "timescaledb": ["PG_VERSION"],
               "mariadb": ["MARIADB_VERSION"], "mysql": ["MYSQL_VERSION"], "percona-server": ["PERCONA_VERSION"],
               "mongo": ["MONGO_VERSION"], "redis": ["REDIS_VERSION"], "valkey": ["VALKEY_VERSION"],
               "nginx": ["NGINX_VERSION"], "httpd": ["HTTPD_VERSION"], "node": ["NODE_VERSION"],
               "python": ["PYTHON_VERSION"], "golang": ["GOLANG_VERSION"], "php": ["PHP_VERSION"],
               "rabbitmq": ["RABBITMQ_VERSION"], "memcached": ["MEMCACHED_VERSION"],
               "elasticsearch": ["ELASTIC_VERSION"], "influxdb": ["INFLUXDB_VERSION"]}
VENDOR_LABELS = ("com.clickhouse.build.version", "org.label-schema.version")
GOARCH = {"x86_64": ("amd64", None), "amd64": ("amd64", None), "aarch64": ("arm64", "v8"),
          "arm64": ("arm64", "v8"), "armv7l": ("arm", "v7"), "armv6l": ("arm", "v6"), "i686": ("386", None),
          "i386": ("386", None), "ppc64le": ("ppc64le", None), "s390x": ("s390x", None),
          "riscv64": ("riscv64", None)}

# optional "v", dotted numbers, optional suffix that starts with a letter: 16-alpine, v1.55.1, 8.4.13-oraclelinux9
TAG_RE = re.compile(r"^(v?)(\d+(?:\.\d+)*)(-[A-Za-z][A-Za-z0-9.\-]*)?$")
NUMS_RE = re.compile(r"^v?(\d+(?:\.\d+)*)")


class RegistryError(Exception):
    pass


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def nums_of(s):
    m = NUMS_RE.match(s or "")
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def parse_tag(tag):
    """'16-alpine' -> ('', (16,), '-alpine'); None for non-version tags like 'latest'."""
    m = TAG_RE.match(tag or "")
    if not m:
        return None
    return m.group(1), tuple(int(x) for x in m.group(2).split(".")), m.group(3) or ""


def bump_of(old, new):
    if old == new:
        return "rebuild"
    for i, (a, b) in enumerate(zip(old, new)):
        if a != b:
            return ("major", "minor")[i] if i < 2 else "patch"
    return "patch"  # 8.4 -> 8.4.1


def split_ref(ref):
    """Image reference -> (registry, repository, tag, digest), normalizing short names to docker.io."""
    digest = None
    if "@" in ref:
        ref, digest = ref.split("@", 1)
    tag = None
    if ":" in ref.rsplit("/", 1)[-1]:
        ref, tag = ref.rsplit(":", 1)
    parts = ref.split("/")
    if len(parts) > 1 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        registry, repo = parts[0], "/".join(parts[1:])
    else:
        registry, repo = "docker.io", ref
    if registry in DOCKER_ALIASES:
        registry = "docker.io"
        if "/" not in repo:
            repo = "library/" + repo
    return registry, repo, tag, digest


def run(argv, timeout=120):
    try:
        p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, "", str(e)


def read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d.tmp" % (path, os.getpid())
    try:
        with open(tmp, "w") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.lexists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


# ---------- credentials (containers-auth.json(5)) ----------

def _norm_auth_key(key):
    key = re.sub(r"^https?://", "", key.strip().lower()).rstrip("/")
    key = re.sub(r"/v[12]$", "", key)
    host, _, path = key.partition("/")
    if host in DOCKER_ALIASES:
        host = "docker.io"
    return host + ("/" + path if path else "")


def load_auths():
    paths = [os.environ.get("REGISTRY_AUTH_FILE"),
             os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/run/user/%d" % os.getuid(), "containers/auth.json"),
             os.path.expanduser("~/.config/containers/auth.json"),
             os.path.expanduser("~/.docker/config.json")]
    auths = {}
    for p in paths:
        if not p:
            continue
        for key, entry in (read_json(p, {}).get("auths") or {}).items():
            auths.setdefault(_norm_auth_key(key), entry)  # first file wins, like podman
    return auths


def basic_for(auths, registry, repo):
    """'Basic …' header value for the most specific matching auth.json key, or None.
    Entries managed by credHelpers have no 'auth' field and are skipped."""
    path = (registry + "/" + repo).lower()
    while True:
        entry = auths.get(path)
        if entry:
            if entry.get("auth"):
                return "Basic " + entry["auth"]
            if entry.get("username") and entry.get("password"):
                raw = "%s:%s" % (entry["username"], entry["password"])
                return "Basic " + base64.b64encode(raw.encode()).decode()
        if "/" not in path:
            return None
        path = path.rsplit("/", 1)[0]


# ---------- registry v2 client ----------

class _Redirect(urllib.request.HTTPRedirectHandler):
    # Blob downloads redirect to S3/CDN URLs that carry their own signature; sending our registry
    # token there makes S3 reject the request ("only one auth mechanism allowed"). Also strip
    # Authorization on an HTTPS -> HTTP downgrade redirect even on the same host.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = urllib.request.HTTPRedirectHandler.redirect_request(self, req, fp, code, msg, headers, newurl)
        if new is not None:
            old_u = urllib.parse.urlsplit(req.full_url)
            new_u = urllib.parse.urlsplit(newurl)
            if new_u.netloc != old_u.netloc or (old_u.scheme.lower() == "https" and new_u.scheme.lower() != "https"):
                new.remove_header("Authorization")
        return new


class Registry:
    def __init__(self):
        self.opener = urllib.request.build_opener(_Redirect)
        self.auths = load_auths()
        self.tokens = {}  # (registry, repo) -> Authorization header value
        self.blocked = set()  # registries that answered 429
        self.lock = threading.Lock()
        self.tag_cache = {}
        self.tag_locks = {}
        self.auth_locks = {}
        self.config_locks = {}

    def _key_lock(self, table, key):
        with self.lock:
            lk = table.get(key)
            if lk is None:
                lk = table[key] = threading.Lock()
            return lk

    @staticmethod
    def base(registry):
        return "https://" + ("registry-1.docker.io" if registry == "docker.io" else registry)

    def _authenticate(self, registry, repo, challenge, prev_auth=None):
        with self._key_lock(self.auth_locks, (registry, repo)):
            with self.lock:
                cur = self.tokens.get((registry, repo))
            if cur is not None and cur != prev_auth:
                return
            scheme, _, params = challenge.partition(" ")
            basic = basic_for(self.auths, registry, repo)
            if scheme.lower() == "basic":
                if not basic:
                    raise RegistryError("%s: login required (podman login %s)" % (registry, registry))
                with self.lock:
                    self.tokens[(registry, repo)] = basic
                return
            if scheme.lower() != "bearer":
                raise RegistryError("%s: unsupported auth challenge %r" % (registry, scheme))
            p = dict(re.findall(r'(\w+)="([^"]*)"', params))
            realm = p.get("realm")
            if not realm:
                raise RegistryError("%s: auth challenge without realm" % registry)
            scheme_realm = urllib.parse.urlsplit(realm).scheme.lower()
            if scheme_realm not in ("http", "https"):
                raise RegistryError("%s: unsupported auth realm scheme %r" % (registry, scheme_realm))
            if basic and scheme_realm != "https":
                raise RegistryError("%s: refusing to send credentials to non-HTTPS auth realm %s" % (registry, realm))
            query = {"scope": "repository:%s:pull" % repo}
            if p.get("service"):
                query["service"] = p["service"]
            headers = {"User-Agent": UA}
            if basic:
                headers["Authorization"] = basic
            url = realm + ("&" if "?" in realm else "?") + urllib.parse.urlencode(query)
            try:
                with self.opener.open(urllib.request.Request(url, headers=headers), timeout=TIMEOUT) as r:
                    data = json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                e.close()
                raise RegistryError("%s: token request failed (HTTP %d)%s" % (
                    registry, e.code, "" if basic else "; try podman login " + registry))
            except (urllib.error.URLError, OSError, ValueError) as e:
                raise RegistryError("%s: token request failed: %s" % (registry, getattr(e, "reason", e)))
            token = data.get("token") or data.get("access_token")
            if not token:
                raise RegistryError("%s: token response without a token" % registry)
            with self.lock:
                self.tokens[(registry, repo)] = "Bearer " + token

    def call(self, registry, repo, url, method="GET", accept=None):
        """-> (status, headers, body). Raises RegistryError on network errors and 429."""
        for attempt in (0, 1):
            with self.lock:
                if registry in self.blocked:
                    raise RegistryError("%s: rate limited (429)" % registry)
                auth = self.tokens.get((registry, repo))
            headers = {"User-Agent": UA}
            if accept:
                headers["Accept"] = accept
            if auth:
                headers["Authorization"] = auth
            req = urllib.request.Request(url, headers=headers, method=method)
            try:
                with self.opener.open(req, timeout=TIMEOUT) as r:
                    return r.getcode(), r.headers, (r.read() if method != "HEAD" else b"")
            except urllib.error.HTTPError as e:
                e.close()
                if e.code == 401 and attempt == 0 and e.headers.get("WWW-Authenticate"):
                    self._authenticate(registry, repo, e.headers["WWW-Authenticate"], auth)
                    continue
                if e.code == 429:
                    with self.lock:
                        self.blocked.add(registry)
                    raise RegistryError("%s: rate limited (429)" % registry)
                return e.code, e.headers, b""
            except (urllib.error.URLError, socket.timeout, OSError) as e:
                raise RegistryError("%s: %s" % (registry, getattr(e, "reason", e)))
        return 401, {}, b""

    def head_digest(self, registry, repo, ref):
        url = "%s/v2/%s/manifests/%s" % (self.base(registry), repo, ref)
        code, h, _ = self.call(registry, repo, url, "HEAD", MANIFEST_ACCEPT)
        if code == 404:
            return None
        if code == 200 and h.get("Docker-Content-Digest"):
            return h["Docker-Content-Digest"]
        # Some registries omit the digest header on HEAD (or reject HEAD): GET and hash the body
        code, h, body = self.call(registry, repo, url, "GET", MANIFEST_ACCEPT)
        if code == 404:
            return None
        if code != 200:
            raise RegistryError("%s: manifest %s:%s HTTP %d" % (registry, repo, ref, code))
        return h.get("Docker-Content-Digest") or "sha256:" + hashlib.sha256(body).hexdigest()

    def tags(self, registry, repo):
        key = (registry, repo)
        with self._key_lock(self.tag_locks, key):
            if key not in self.tag_cache:
                self.tag_cache[key] = self._tags(registry, repo)
            return self.tag_cache[key]

    def _tags(self, registry, repo):
        base = self.base(registry)
        url, out = "%s/v2/%s/tags/list?n=1000" % (base, repo), []
        for _ in range(20):
            code, h, body = self.call(registry, repo, url)
            if code != 200:
                raise RegistryError("%s: listing tags of %s failed (HTTP %d)" % (registry, repo, code))
            out.extend(json.loads(body.decode()).get("tags") or [])
            m = re.search(r'<([^>]+)>\s*;\s*rel="?next"?', h.get("Link") or "")
            if not m:
                break
            url = urllib.parse.urljoin(base, m.group(1))
        return out

    def config(self, registry, repo, digest, arch, cache):
        """Labels/env/created of the host-platform image behind a tag digest (cached by digest)."""
        key = "%s/%s@%s" % (registry, repo, digest)
        with self._key_lock(self.config_locks, key):
            if key in cache:
                return cache[key]
            base = self.base(registry)
            manifest = self._json(registry, repo, "%s/v2/%s/manifests/%s" % (base, repo, digest), MANIFEST_ACCEPT)
            if "manifests" in manifest:  # index / manifest list: pick the host platform, skip attestations
                goarch, variant = arch
                entries = [m for m in manifest["manifests"]
                           if (m.get("platform") or {}).get("os") == "linux"
                           and (m.get("platform") or {}).get("architecture") == goarch]
                entries.sort(key=lambda m: (m["platform"].get("variant") or variant) != variant)
                real = [m for m in manifest["manifests"] if (m.get("platform") or {}).get("os") != "unknown"]
                if not entries and len(real) == 1:
                    entries = real
                if not entries:
                    raise RegistryError("%s/%s: no linux/%s image" % (registry, repo, goarch))
                manifest = self._json(registry, repo, "%s/v2/%s/manifests/%s" % (base, repo, entries[0]["digest"]),
                                      MANIFEST_ACCEPT)
            cfg_digest = (manifest.get("config") or {}).get("digest")
            if not cfg_digest:
                raise RegistryError("%s/%s: unsupported manifest format" % (registry, repo))
            cfg = self._json(registry, repo, "%s/v2/%s/blobs/%s" % (base, repo, cfg_digest))
            c = cfg.get("config") or {}
            result = {"labels": c.get("Labels") or {}, "env": c.get("Env") or [], "created": cfg.get("created")}
            cache[key] = result
            return result

    def _json(self, registry, repo, url, accept=None):
        code, _, body = self.call(registry, repo, url, "GET", accept)
        if code != 200:
            raise RegistryError("%s: %s HTTP %d" % (registry, url.split("/v2/", 1)[-1], code))
        return json.loads(body.decode())


# ---------- local images ----------

def inspect_local(refs):
    """ref -> podman image inspect dict (or None). One batched call; per-ref retry if any name is missing."""
    rc, out, _ = run(["podman", "image", "inspect"] + list(refs))
    if rc == 0:
        try:
            items = json.loads(out)
            if len(items) == len(refs):
                return dict(zip(refs, items))
        except ValueError:
            pass
    result = {}
    for ref in refs:
        rc, out, _ = run(["podman", "image", "inspect", ref])
        try:
            result[ref] = json.loads(out)[0] if rc == 0 else None
        except (ValueError, IndexError):
            result[ref] = None
    return result


def qualified_name(ref, img):
    """Prefer podman's own fully-qualified name for a short ref (it applied registries.conf aliases)."""
    if img:
        short = ref.split("@")[0]
        if ":" not in short.rsplit("/", 1)[-1]:
            short += ":latest"
        for t in img.get("RepoTags") or []:
            if t == short or t.endswith("/" + short):
                return t
    return ref


# ---------- version resolution ----------

def env_dict(env):
    return dict(e.split("=", 1) for e in env or [] if "=" in e)


def plausible(version, tagnums, tagset):
    """A version string is believable if it extends the tag's numbers (tag 15 -> 15.0.11), or, for tags
    without numbers (latest), if it exists as a tag in the repo. Rejects base-image leaks like '24.04'."""
    n = nums_of(version)
    if not n:
        return False
    if tagnums:
        return n[:len(tagnums)] == tagnums
    if tagset is None:
        return False
    return version in tagset or ("v" + version) in tagset or version.lstrip("v") in tagset


def version_from_config(cfg, basename, tagnums, tagset):
    """Steps 1-3 of the resolution chain. -> (VersionInfo or None, rejected OCI label or None)"""
    labels = cfg.get("labels") or {}
    rejected = None
    label = (labels.get("org.opencontainers.image.version") or "").strip()
    if label:
        if plausible(label, tagnums, tagset):
            return vinfo(label, "oci-label", None, None), None
        rejected = label
    env = env_dict(cfg.get("env"))
    generic = re.sub(r"[^A-Z0-9]", "_", basename.upper()) + "_VERSION"
    for name in ENV_ALIASES.get(basename, []) + [generic]:
        value = env.get(name)
        if value and nums_of(value) and plausible(value, tagnums, None if tagnums else tagset):
            return vinfo(".".join(map(str, nums_of(value))), "env", name, rejected), rejected
    for name in VENDOR_LABELS:
        value = (labels.get(name) or "").strip()
        if value and plausible(value, tagnums, tagset):
            return vinfo(value, "vendor-label", name, rejected), rejected
    return None, rejected


def vinfo(version, source, detail, rejected):
    return {"version": version, "source": source, "detail": detail, "rejectedLabel": rejected}


def source_links(labels, registry, repo):
    src = (labels.get("org.opencontainers.image.source") or labels.get("org.opencontainers.image.url") or "").strip()
    src = re.sub(r"\.git$", "", src).rstrip("/") or None
    if src and not re.match(r"^https?://[^\s/]", src):  # a label is the image author's text: only web links
        src = None
    if not src and registry == "docker.io":
        src = ("https://hub.docker.com/_/" + repo[8:]) if repo.startswith("library/") \
            else "https://hub.docker.com/r/" + repo
    releases = None
    if src:
        m = re.match(r"^https?://(github\.com|codeberg\.org|gitlab\.com|[^/]*gitlab[^/]*)/([^/]+/[^/#?]+)", src)
        if m:
            sep = "/-/releases" if "gitlab" in m.group(1) else "/releases"
            releases = "https://%s/%s%s" % (m.group(1), m.group(2), sep)
    return {"source": src, "releases": releases}


# ---------- per image ----------

def check_image(reg, item, img, arch, cfg_cache, tag_cache=None):
    """tag_cache: DIGEST_TAGS_CACHE's dict; read and extended in place."""
    if tag_cache is None:
        tag_cache = {}
    ref = item["ref"]
    name = qualified_name(ref, img)
    registry, repo, tag, pinned = split_ref(name)
    basename = repo.rsplit("/", 1)[-1]
    r = {"ref": ref, "name": name, "registry": registry, "repository": repo, "tag": tag,
         "tagKind": "other", "units": item.get("units") or [], "status": "skipped", "bump": None,
         "local": None, "remote": None, "current": None, "available": None, "availableTag": None,
         "newerMajors": [], "isDatabase": basename in DATABASES,
         "links": {"source": None, "releases": None}, "message": None}
    local_labels = {}
    if img:
        local_labels = (img.get("Labels") or (img.get("Config") or {}).get("Labels") or {})
        r["local"] = {"imageId": (img.get("Id") or "")[:12],
                      "digests": sorted({d.split("@", 1)[1] for d in img.get("RepoDigests") or [] if "@" in d}),
                      "created": img.get("Created"), "version": None}
    r["links"] = source_links(local_labels, registry, repo)

    if ref.endswith((".image", ".build")):
        r["message"] = "Image comes from %s, a quadlet unit" % ref
        return r
    if pinned:
        r["tagKind"] = "digest"
        r["message"] = "Pinned by digest; it never changes"
        return r
    if registry == "localhost" or "$" in ref or "%" in ref:
        r["message"] = "Local image, not from a registry" if registry == "localhost" else "Image name uses variables"
        return r
    if tag is None:
        tag = "latest"  # podman's default for an untagged name
        r["tag"] = tag

    try:
        remote_digest = reg.head_digest(registry, repo, tag)
        if remote_digest is None:
            r["status"], r["message"] = "error", "Tag %s not found in %s/%s" % (tag, registry, repo)
            return r
        try:
            tagset = set(reg.tags(registry, repo))
        except RegistryError as e:
            tagset, r["message"] = None, str(e)
        parsed = parse_tag(tag)
        tagnums = parsed[1] if parsed else None
        local_digests = set(r["local"]["digests"]) if r["local"] else set()

        # 1-3: labels and env, locally and (only when the digest changed) remotely
        lver = rver = None
        rejected = None
        if img:
            lver, rejected = version_from_config({"labels": local_labels, "env": (img.get("Config") or {}).get("Env")},
                                                 basename, tagnums, tagset)
        same = remote_digest in local_digests
        remote_created = r["local"]["created"] if same else None
        if same:
            rver = lver
        else:
            cfg = reg.config(registry, repo, remote_digest, arch, cfg_cache)
            rver, rrej = version_from_config(cfg, basename, tagnums, tagset)
            rejected = rejected or rrej
            remote_created = cfg.get("created")
            if not r["links"]["source"] or "hub.docker.com" in (r["links"]["source"] or ""):
                links = source_links(cfg.get("labels") or {}, registry, repo)
                if links["source"]:
                    r["links"] = links

        # Tag families: same "v" style and suffix; candidates have the family's full precision
        family = []
        if tagset is not None and (parsed or tag == "latest"):
            vstyle, suffix = (parsed[0], parsed[2]) if parsed else (None, "")
            for t in tagset:
                p = parse_tag(t)
                if p and p[2] == suffix and (vstyle is None or p[0] == vstyle):
                    family.append((p[1], t))
            big = tagnums and tagnums[0] >= 1000
            family = [f for f in family if big or f[0][0] < 1000]
        want = len(nums_of((lver or rver or {}).get("version")) or ()) if (lver or rver) else 0
        counts = collections.Counter(len(n) for n, _ in family)
        precision = want if counts.get(want) else (max(counts, key=lambda k: (counts[k], k)) if counts else 3)
        full = sorted(f for f in family if len(f[0]) == precision)
        if tag == "latest":
            r["tagKind"] = "latest"
        elif parsed:
            r["tagKind"] = "floating" if len(tagnums) < precision else "exact"
        within = [f for f in full if not tagnums or f[0][:len(tagnums)] == tagnums]

        # 4: match digests against the newest candidate tags (HEAD only)
        heads = {}

        def digest_tag(targets, limit):
            for _, t in sorted(within, reverse=True)[:limit]:
                if t not in heads:
                    heads[t] = reg.head_digest(registry, repo, t)
                if heads[t] in targets:
                    return t
            return None

        def local_tag():
            # A digest found under a tag keeps that version even after the tag moves on, so the answer is
            # kept; "not found" too, but only after a search that had candidates to look at
            keys = ["%s/%s@%s" % (registry, repo, d) for d in sorted(local_digests)]
            # Registry always provides .lock; the fallback is only for single-threaded test fakes
            cache_lock = getattr(reg, "lock", None) or threading.Lock()
            with cache_lock:
                known = [tag_cache[k] for k in keys if k in tag_cache]
            if known:
                return next((t for t in known if t), None)
            t = digest_tag(local_digests, LOCAL_SCAN_LIMIT)
            if t or within:
                with cache_lock:
                    for k in keys:
                        tag_cache[k] = t
            return t
        if r["tagKind"] == "exact":
            lver = lver or (vinfo(tag, "digest-tag", tag, rejected) if img else None)
            rver = rver or vinfo(tag, "digest-tag", tag, rejected)
        else:
            if lver is None and local_digests:
                t = local_tag()
                lver = vinfo(t, "digest-tag", t, rejected) if t else None
            if rver is None:
                if same:
                    rver = lver
                else:
                    t = digest_tag({remote_digest}, REMOTE_SCAN_LIMIT)
                    rver = vinfo(t, "digest-tag", t, rejected) if t else None

        if r["local"]:
            r["local"]["version"] = lver
        r["remote"] = {"digest": remote_digest, "created": remote_created, "version": rver}
        r["current"] = lver["version"] if lver else None
        lnums = nums_of(lver["version"]) if lver else None
        rnums = nums_of(rver["version"]) if rver else None

        # status
        if not img:
            r["status"], r["bump"] = "changed", "unknown"
            r["available"] = rver["version"] if rver else None
            r["message"] = r["message"] or "Image is not pulled on this host"
        elif same:
            r["status"] = "up-to-date"
        elif lnums and rnums:
            b = bump_of(lnums, rnums)
            r["status"] = "rebuild" if b == "rebuild" else ("update" if rnums > lnums else "changed")
            r["bump"] = b if rnums >= lnums else "unknown"
            r["available"] = rver["version"]
        else:
            r["status"], r["bump"] = "changed", "unknown"
            r["available"] = rver["version"] if rver else (within[-1][1] if within and r["tagKind"] != "exact" else None)

        if r["tagKind"] == "exact":  # a pin only moves when Image= is rewritten
            newer = [f for f in full if f[0][0] == tagnums[0] and f[0] > tagnums]
            if newer:
                r["status"], r["availableTag"], r["available"] = "pin-update", newer[-1][1], newer[-1][1]
                r["bump"] = bump_of(tagnums, newer[-1][0])

        if r["tagKind"] in ("floating", "exact"):
            major = tagnums[0]
            per = {}
            for n, t in full:
                if n[0] > major:
                    per[n[0]] = (n, t)
            r["newerMajors"] = [{"major": m, "newest": per[m][1]} for m in sorted(per)[-3:]]
    except RegistryError as e:
        r["status"], r["message"] = "error", str(e)
    except (ValueError, KeyError, TypeError) as e:
        r["status"], r["message"] = "error", "%s/%s: unexpected registry response (%s)" % (registry, repo, e)
    return r


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if "--cached-only" in sys.argv:
        json.dump(read_json(REPORT_CACHE, None), sys.stdout)
        return
    start = time.time()
    items = json.loads(args[0]) if args else []
    merged = collections.OrderedDict()
    for it in items:
        merged.setdefault(it["ref"], {"ref": it["ref"], "units": []})["units"].extend(it.get("units") or [])

    arch = GOARCH.get(platform.machine(), (platform.machine(), None))
    cfg_cache = read_json(CONFIG_CACHE, {})
    tag_cache = read_json(DIGEST_TAGS_CACHE, {})
    reg = Registry()
    local = inspect_local([r for r in merged if "$" not in r and not r.endswith((".image", ".build"))]) \
        if merged else {}
    with ThreadPoolExecutor(6) as ex:
        images = list(ex.map(lambda it: check_image(reg, it, local.get(it["ref"]), arch, cfg_cache, tag_cache),
                             merged.values()))
    # Only the digests of images still here are worth remembering
    present = {"%s/%s@%s" % (i["registry"], i["repository"], d) for i in images if i["local"]
               for d in i["local"]["digests"]}
    tag_cache = dict((k, v) for k, v in tag_cache.items() if k in present)

    errors = sorted({"%s: rate limited (429)" % r for r in reg.blocked})
    report = {"checkedAt": now_iso(), "durationMs": int((time.time() - start) * 1000), "arch": arch[0],
              "images": images, "errors": errors}
    try:
        write_json(CONFIG_CACHE, cfg_cache)
        write_json(DIGEST_TAGS_CACHE, tag_cache)
        write_json(REPORT_CACHE, report)
    except OSError:
        pass
    json.dump(report, sys.stdout)


if __name__ == "__main__":
    main()
