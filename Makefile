# extract name from package.json
PACKAGE_NAME := $(shell awk '/"name":/ {gsub(/[",]/, "", $$2); print $$2}' package.json)
RPM_NAME := cockpit-$(PACKAGE_NAME)
VERSION := $(shell T=$$(git describe --tags 2>/dev/null) || T=1; echo $${T#v} | tr '-' '.')
TARFILE=$(RPM_NAME)-$(VERSION).tar.xz
NODE_CACHE=$(RPM_NAME)-node-$(VERSION).tar.xz
SPEC=$(RPM_NAME).spec
PREFIX ?= /usr/local
APPSTREAMFILE=org.cockpit_project.$(subst -,_,$(PACKAGE_NAME)).metainfo.xml
# stamp file to check for node_modules/
NODE_MODULES_TEST=package-lock.json
# build.js ran in non-watch mode
DIST_TEST=runtime-npm-modules.txt
# build.js ran in production mode (cockpitCompressPlugin only writes .gz in production)
PROD_DIST_TEST=dist/index.js.gz
# one example file in pkg/lib to check if it was already checked out
COCKPIT_REPO_STAMP=pkg/lib/cockpit-po-plugin.js
# common arguments for tar, mostly to make the generated tarballs reproducible
TAR_ARGS = --sort=name --mtime "@$(shell git show --no-patch --format='%at')" --mode=go=rX,u+rw,a-s --numeric-owner --owner=0 --group=0

all: $(DIST_TEST)

# checkout common files from Cockpit repository required to build this project;
# this has no API stability guarantee, so check out a stable tag when you start
# a new project, use the latest release, and update it from time to time
COCKPIT_REPO_FILES = \
	pkg/lib \
	test/common \
	tools/node-modules \
	$(NULL)

COCKPIT_REPO_URL = https://github.com/cockpit-project/cockpit.git
COCKPIT_REPO_COMMIT = 124d811c4519312a43d1ab630c2d9f6ebbba43f7 # 370 + 18 commits, same pin as cockpit-podman

$(COCKPIT_REPO_FILES): $(COCKPIT_REPO_STAMP)
COCKPIT_REPO_TREE = '$(strip $(COCKPIT_REPO_COMMIT))^{tree}'
$(COCKPIT_REPO_STAMP): Makefile
	@git rev-list --quiet --objects $(COCKPIT_REPO_TREE) -- 2>/dev/null || \
	    git fetch --no-tags --no-write-fetch-head --depth=1 $(COCKPIT_REPO_URL) $(COCKPIT_REPO_COMMIT)
	git archive $(COCKPIT_REPO_TREE) -- $(COCKPIT_REPO_FILES) | tar x

#
# Build/Install/dist
#

$(SPEC): packaging/$(SPEC).in $(DIST_TEST)
	provides=$$(awk '{print "Provides: bundled(npm(" $$1 ")) = " $$2}' runtime-npm-modules.txt); \
	awk -v p="$$provides" '{gsub(/%{VERSION}/, "$(VERSION)"); gsub(/%{NPM_PROVIDES}/, p)}1' $< > $@

packaging/arch/PKGBUILD: packaging/arch/PKGBUILD.in
	sed 's/VERSION/$(VERSION)/; s/SOURCE/$(TARFILE)/' $< > $@

$(DIST_TEST): $(NODE_MODULES_TEST) $(COCKPIT_REPO_STAMP) $(shell find src/ -type f) package.json build.js
	NODE_ENV=$(NODE_ENV) ./build.js

$(PROD_DIST_TEST): $(NODE_MODULES_TEST) $(COCKPIT_REPO_STAMP) $(shell find src/ -type f) package.json build.js
	NODE_ENV=production ./build.js

watch: $(NODE_MODULES_TEST) $(COCKPIT_REPO_STAMP)
	NODE_ENV=$(NODE_ENV) ./build.js --watch

clean:
	rm -rf dist/ el9-build/ el10-build/
	rm -f $(SPEC) packaging/arch/PKGBUILD
	rm -f metafile.json runtime-npm-modules.txt
	rm -f $(RPM_NAME)-*.tar.xz $(RPM_NAME)-*.rpm

# English only: the metainfo is installed as it is (no po/ translations)
install: $(DIST_TEST)
	mkdir -p $(DESTDIR)$(PREFIX)/share/cockpit/$(PACKAGE_NAME)
	cp -r dist/* $(DESTDIR)$(PREFIX)/share/cockpit/$(PACKAGE_NAME)
	mkdir -p $(DESTDIR)$(PREFIX)/share/metainfo/
	install -m 644 $(APPSTREAMFILE) $(DESTDIR)$(PREFIX)/share/metainfo/$(APPSTREAMFILE)

# this requires a built source tree and avoids having to install anything system-wide
devel-install: $(DIST_TEST)
	mkdir -p ~/.local/share/cockpit
	ln -s `pwd`/dist ~/.local/share/cockpit/$(PACKAGE_NAME)

# assumes that there was symlink set up using the above devel-install target,
# and removes it
devel-uninstall:
	rm -f ~/.local/share/cockpit/$(PACKAGE_NAME)

print-version:
	@echo "$(VERSION)"

dist: $(TARFILE)
	@ls -1 $(TARFILE)

# when building a distribution tarball, call bundler with a 'production' environment
# we don't ship node_modules for license and compactness reasons; we ship a
# pre-built dist/ (so it's not necessary) and ship package-lock.json (so that
# node_modules/ can be reconstructed if necessary)
$(TARFILE): $(PROD_DIST_TEST) packaging/$(SPEC).in packaging/arch/PKGBUILD
	rm -f $(SPEC)
	$(MAKE) $(SPEC)
	if type appstream-util >/dev/null 2>&1; then appstream-util validate-relax --nonet *.metainfo.xml; fi
	tar --xz $(TAR_ARGS) -cf $(TARFILE) --transform 's,^,$(RPM_NAME)/,' \
		--exclude packaging/$(SPEC).in --exclude node_modules \
		$$(git ls-files) $(COCKPIT_REPO_FILES) $(NODE_MODULES_TEST) $(DIST_TEST) \
		$(SPEC) packaging/arch/PKGBUILD dist/

$(NODE_CACHE): $(NODE_MODULES_TEST)
	tools/node-modules runtime-tar $(NODE_CACHE)

node-cache: $(NODE_CACHE)

# convenience target for developers
srpm: $(TARFILE) $(NODE_CACHE)
	rpmbuild -bs \
	  --define "_sourcedir `pwd`" \
	  --define "_srcrpmdir `pwd`" \
	  $(SPEC)

# convenience target for developers
rpm: $(TARFILE) $(NODE_CACHE)
	mkdir -p "`pwd`/output"
	mkdir -p "`pwd`/rpmbuild"
	rpmbuild -bb \
	  --define "_sourcedir `pwd`" \
	  --define "_specdir `pwd`" \
	  --define "_builddir `pwd`/rpmbuild" \
	  --define "_srcrpmdir `pwd`" \
	  --define "_rpmdir `pwd`/output" \
	  --define "_buildrootdir `pwd`/build" \
	  $(SPEC)
	find `pwd`/output -name '*.rpm' -printf '%f\n' -exec mv {} . \;
	rm -r "`pwd`/rpmbuild"
	rm -r "`pwd`/output" "`pwd`/build"

# EL9 / EL10 RPMs (Rocky, Alma, RHEL 9 & 10), built in Rocky Linux containers so nothing depends on this host's distro.
# The version comes from `git describe --tags`: tag a release (e.g. git tag -a 1.3.0 -m 1.3.0) so dnf sees it as newer.
CONTAINER_RUNTIME ?= $(shell command -v podman >/dev/null 2>&1 && echo podman || echo docker)
CONTAINER_MOUNT_OPTS ?= $(if $(filter podman,$(CONTAINER_RUNTIME)),:Z,)
# docker.io/rockylinux/rockylinux:9
EL9_IMAGE ?= docker.io/rockylinux/rockylinux@sha256:bb5755f96bec05ff26165e779ec843d7167544be9e50770508f307019a6d05c4
# docker.io/rockylinux/rockylinux:10
EL10_IMAGE ?= docker.io/rockylinux/rockylinux@sha256:d24beedc58f79b9e0e9289fedaa4fcbcbe692b1438883a86f177fd7c51053ca8

define build_el_rpm
	rm -rf el$(1)-build && mkdir el$(1)-build
	cp $(TARFILE) $(NODE_CACHE) $(SPEC) el$(1)-build/
	$(CONTAINER_RUNTIME) run --rm -v "`pwd`/el$(1)-build":/src$(CONTAINER_MOUNT_OPTS) $(2) bash -ec '\
	  dnf -y -q install rpm-build make libappstream-glib >/dev/null; \
	  rpmbuild -bb --define "_topdir /tmp/rpm" --define "_sourcedir /src" --define "_rpmdir /src" \
	    --define "_build_name_fmt %%{NAME}-%%{VERSION}-%%{RELEASE}.%%{ARCH}.rpm" /src/$(SPEC)'
	mv el$(1)-build/*.el$(1).noarch.rpm .
	rm -rf el$(1)-build
	@ls -1 $(RPM_NAME)-$(VERSION)-*.el$(1).noarch.rpm
endef

rpm-el9: $(TARFILE) $(NODE_CACHE)
	$(call build_el_rpm,9,$(EL9_IMAGE))

rpm-el10: $(TARFILE) $(NODE_CACHE)
	$(call build_el_rpm,10,$(EL10_IMAGE))

rpm-el: rpm-el9 rpm-el10

codecheck: test/common $(NODE_MODULES_TEST)
	test/common/static-code

# pure-logic regression tests: no VM, no podman (test/unit/)
# (node --test takes files: a directory argument is resolved as a module on Node 24)
unit-check:
	python3 test/unit/test_compat.py
	python3 test/unit/test_quadlet.py
	python3 test/unit/test_backend.py
	node --import ./test/unit/resolve-ts.mjs --test test/unit/*.test.ts

$(NODE_MODULES_TEST): package.json
	# if it exists already, npm install won't update it; force that so that we always get up-to-date packages
	rm -f package-lock.json
	# unset NODE_ENV, skips devDependencies otherwise; this often hangs, so try a few times
	for _ in `seq 3`; do timeout 10m env -u NODE_ENV npm install --ignore-scripts && exit 0; done; exit 1
	env -u NODE_ENV npm prune

.PHONY: all clean install devel-install devel-uninstall print-version dist node-cache srpm rpm rpm-el9 rpm-el10 rpm-el codecheck unit-check
