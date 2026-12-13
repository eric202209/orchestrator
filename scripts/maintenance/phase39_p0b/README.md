# Phase 39 P0B maintenance tooling and release candidates

## Responsibility boundary

The current dependency inputs have a semantic identity. The canonical Worker
import graph records roots, local edges, imported distribution/module facts,
dynamic-import classification and external-command facts; source file paths
and line numbers are diagnostic observations, not dependency identity. Direct
requirement identity is the canonical package name, extras, constraints and
marker, not its source line or spelling whitespace.

`worker-import-graph.json`, `worker-dependency-classification.json`,
`worker-resolution-inputs.json`, and
`worker-metadata-resolution-config.json` are the active semantic inputs. Their
semantic bindings still reject an actual dependency, requirement,
classification, or policy change. The metadata resolver remains metadata-only
and fail-closed.

Verification generates a fresh import graph with
`validate_reviewed_dependency_contract()` and evaluates it against the
independently reviewed classification and proposed Worker requirements. Its
digest is not repeated in the classification or metadata-resolution input
chain. The metadata resolver binds only its actual resolution inputs and the
resolution-input document itself.

Ownership of the committed `worker-import-graph.json` (P48-ARCH-05):

- Every change must keep its review surface current
  (`import_graph_review_surface()`): Celery roots, third-party and
  standard-library imports, dynamic-import sites and external-command sites.
  A change there fails the Phase 39 tests until the graph is regenerated and
  the difference reviewed.
- Internal topology (`local_modules`, `local_edges`) is not required to be
  current between reviews. No dependency decision reads it from the committed
  file, and dynamic-import targets are checked against a fresh graph.
- `runtime_resolution_approval_packet` regenerates the graph and refuses a
  committed review surface that differs (`import_graph_stale`). The packet's
  semantic binding covers that review surface, not incidental internal
  topology bytes. Regenerate the graph when a reviewed root, dependency,
  dynamic-import, or external-command observation changes:

  ```bash
  venv/bin/python3 -c "from pathlib import Path; from scripts.maintenance.phase39_p0b.worker_dependency_resolution import build_import_graph, canonical_json_bytes; Path('scripts/maintenance/phase39_p0b/worker-import-graph.json').write_bytes(canonical_json_bytes(build_import_graph(Path('.')).as_dict()))"
  ```

`runtime-resolution-approval-packet.json`,
`worker-runtime-resolution-evidence-ledger.json`, and
`worker-runtime-metadata-resolution.json` are retained Phase-39 historical
evidence. Their v1 source identities and packet/ledger digests are preserved;
ordinary current-source development does not regenerate or rewrite them. The
v2 packet builder is an explicit future review operation and records semantic
dependency identity. It is not runtime authorization.

This boundary is intentionally separate from exact protected-release
identity. Release manifests, signed approvals, APT/dpkg verification,
receipt/pidfd authority, and Worker identity checks continue to bind the exact
candidate source/package/runtime and are unaffected by the semantic input
identity.

This package carries the pidfd-bound worker refresh, protected receipt
authority, Gate A verifier, and release checks. Source in this shared checkout
is not a root execution boundary.

## R1 package candidate

`release_packaging.py` builds a release-specific Ubuntu Noble arm64 `.deb`
under `/usr/lib/orchestrator-maintenance/phase39-p0b/<release-id>/`. The Debian
package name is `orchestrator-phase39-p0b-<release-id>` and the package version
is `39.1.0+<release-id>`. Package files are normalized to root-owned `0444` or
`0555` on installation. The canonical `release-package-manifest.json` binds
source HEAD/tree and tracked-worktree-delta identity to every payload file
hash, ABI requirements, package identity, and the explicit
`NOT_ACTIVATABLE` state.

R1 has one `preinst` guard because dpkg otherwise unpacks over an existing
release path. It rejects an existing or partial release ID and unsafe existing
parents. It cannot enable, start, stop, or restart services; change APT trust;
write approvals or pins; or invoke Gate A/B. The package has no postinst,
prerm, postrm, config, triggers, or conffiles. The guard is reviewed package
code and is not an artifact authenticator.

An offline publishable-source build requires an explicit expected HEAD and a
clean worktree, including no untracked source files. It builds from a Git
archive, verifies each archive blob and mode against the committed tree, and
records the exact commit object. Dirty or untracked source is rejected. The
result remains `NOT_ACTIVATABLE`; the builder does not create keys or
approvals.

## Repository trust and installation boundary

`publish_repository()` uses an already provisioned signing key. Tests generate
only disposable `TEST ONLY` keys in temporary directories. The resulting
repository contains canonical `Packages`, dated `Release`, and signed
`InRelease`; the package SHA-256 is in `Packages`, whose SHA-256 is signed in
`Release`. `verify_repository()` checks the dedicated keyring fingerprint,
InRelease signature, origin, Noble suite/codename, arm64 architecture,
validity window, canonical index, exact package/version/release ID, and
package bytes. A generated APT source uses an explicit `signed-by=` keyring;
the pin policy matches the package and signed Release origin. No host APT
source or keyring is changed.

The production order is distinct:

1. An independently provisioned `Signed-By` key authenticates APT metadata;
   signed metadata binds the exact `.deb` bytes and version.
2. APT selects that exact package/version and asks dpkg to unpack it. Bare
   `dpkg -i` is not an approved authentication path.
3. A separate post-install verifier checks the package manifest and installed
   files and confirms dpkg reports the exact package/version installed. Dpkg
   status alone does not prove current file integrity or APT origin.
4. A separate operator approval key authorizes a release-specific action.
   The APT key does not create or replace that approval.
5. A later worker-only activation step uses a protected release and an
   unprivileged worker identity. R1 cannot activate.

The old custom `release_manager.py install` production route is disabled;
the direct install helper remains only for isolated legacy test fixtures and
rejects the production path. `release-install.sh` is a fail-closed compatibility
stub. APT/dpkg is the sole selected production installation authority.

## Runtime and worker boundary

The package declares Ubuntu 24.04 Noble arm64, CPython 3.12, glibc 2.39 or
newer, Bash, and runtime pidfd capability requirements. R1 does not bundle or
close over Python wheels, native extensions, the full standard library, or ELF
dependencies; these are R2. No service unit or activation hook is shipped.

The application source is copied into the protected release tree, so a future
worker can load code from a versioned path instead of the writable checkout.
That is not sufficient by itself: R2 must provide its complete runtime, and R3
must launch the worker from the protected release under a dedicated
unprivileged service identity. The current `start.sh` is a development/full
stack launcher and remains unsuitable as a production service boundary.

Existing `release_manager.verify_installed_release()` and the signed-approval
checks remain useful for the later approval/runtime contract. The release
entry point now rejects a package manifest not explicitly marked
`ACTIVATABLE`; this candidate is `NOT_ACTIVATABLE`. Package manifest integrity
is not a signature: trust starts only with the independently authenticated APT
metadata and then the dpkg payload.

Historical approvals `P39-P0B-GATEB-001` and `P39-P0B-GATEB-002` remain
invalid. Do not create or reuse an approval, worksheet, pin, signing key, or
repository source from this checkout.

## Offline commands

Build an inert package to a disposable directory with a fixed source epoch:

```bash
SOURCE_HEAD="$(git rev-parse HEAD)"
venv/bin/python3 -m scripts.maintenance.phase39_p0b.release_packaging build \
  --checkout "$PWD" --output-dir /tmp/phase39-p0b-packages \
  --expected-source-head "$SOURCE_HEAD" \
  --release-id auto
```

Verify package and signed repository fixtures with:

```bash
venv/bin/python3 -m unittest -q app.tests.test_phase39_p0b_signed_apt_packaging
```

These commands do not install the package. Do not run mutable checkout code as
root. Production source/key provisioning, APT installation, approval, worker
identity and launch policy, and activation are separate operator-controlled
missions.
