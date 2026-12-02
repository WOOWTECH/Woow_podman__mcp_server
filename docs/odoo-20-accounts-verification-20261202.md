# Podman Odoo 20 accounts — 2026-12-02 verification

Branch: `feat/odoo-20-accounts-20261202`, based on
`d3699b275cba2c31056fb2510e754276195f6fa6`. Port source:
`84b26d34dfbfcef817cd3dc813aae9290e34dc23` and capacity fix
`98c2a1f14f957407e0bb5dc0da97ce3b105b56d7` of `WOOWTECH/woow-mcp-server`.
This is local source/harness evidence; no image was built or deployed.
Final focused suites below include the Odoo-specific 546 MiB reserve port.
The earlier full-core and UI runs are retained separately; the capacity fix
was followed by the focused suites below. The complete suite remains a CI gate.

## Observed results

| Suite | Result | Evidence under `.task-evidence/` |
| --- | --- | --- |
| Final core targeted: capacity, profiles, robustness, request budgets, launch policy, log buffers | 220 passed (36.31 s) | `core-p2-targeted/output.log`, `run.json` |
| Final Odoo full suite | 172 passed (5.52 s) | `odoo-p2-final/output.log`, `run.json` |
| Final shared deployment + release wiring/build/preflight + smoke matrix tests | 90 passed, 33 subtests passed, 5 skipped (48.35 s) | `deploy-p2-final/output.log`, `run.json` |
| Earlier core targeted: twenty profiles, profiles, gateway queue | 62 passed (24.03 s) | `core-targeted/output.log`, `run.json` |
| Earlier core full suite (before capacity fix) | **6412 passed, 7 skipped, 1 failed** (707.05 s) | `core-full/output.log`, `run.json` |
| Original-base reproduction of that failure | Same K8s metadata failure, 1 failed (0.76 s) | `baseline-k8s/output.log`, `baseline-k8s-proof.json` |
| Shared UI | 38 passed (Node 22.23.5) | `ui-reused-react/output.log`, `run.json` |
| Release wiring, shell syntax, changed Python AST, diff whitespace | passed | `static-checks.json` |

The core failure is
`tests/test_capabilities.py::test_all_apps_explicit_identity_and_capabilities[k8s]`:
expected `version=1.0.0`, got `unknown`. The reused PaaS venv has no
`woow-k8s-mcp-server` distribution metadata. The K8s app, manifest and failing
test are byte-for-byte unchanged from the Podman base; running the same test
against core source extracted from `d3699b27` reproduces it. No K8s source or
shared environment was changed to suppress the failure. A clean all-packages
CI environment must still run the full suite; this report does not call the
local full-core run green.

The five deployment skips are the real-Podman rollback cases (including the
new signed/unsigned explicit-memory variants). This host has neither Podman
nor Docker, so Quadlet generation, real volume rollback and container smoke
have **not** been executed here. The seven core skips are recorded in its log;
they are the fork's existing optional/runtime tests.

## Isolation and coverage

Every pytest invocation in `run.json` specifies its own evidence directory
with `--basetemp`, separate cache and TMPDIR. `.task-evidence/manifest.json`
records test directories and process IDs. All test processes have completed;
no service or container was started on another host. Storage guard passed
before the clone, bulk test runs and baseline source extraction, preserving
the required 30 GiB reserve.

Python 3.12.14 and the source repo `.venv` were reused read-only; `PYTHONPATH`
selected this Podman fork's core and applications. `environment.json` records
the actual import paths. FastAPI 0.162.0, httpx 0.28.1, Pydantic 2.14.1,
MCP 2.3.0, odoo-mcp 1.3.0, pytest 9.1.1, pytest-asyncio 1.4.0 and anyio 4.15.1
match the Podman lock. No uv sync, venv installation or shared-cache patch ran.
The PaaS-only `mcp_root_guard` pytest entry point was unavailable in the old
fork, so plugin autoload was disabled and asyncio/anyio loaded explicitly.
UID was 1000. UI tests read the existing React 19.2.7 through a task-owned
symlink after a space check; there was no npm install. CI still needs the
repository's pinned Node 26.12.1 environment.

The installer tests run real shell parsing, env updates, Quadlet rendering,
manifest handling, backup tar/checksum and restored GUI-session rotation,
with Podman/systemd/health boundaries replaced by local test doubles. They
cover new Odoo 3g versus other products' 1g; explicit overrides; unchanged
existing limits; legacy missing memory keys; invalid limits before mutations;
failure both before and after unit replacement; restoring old env bytes and
mode, image, data, 20 MCP tokens, and distinct snapshots for same-second
upgrades. Missing pre-existing env is restored as missing and correctly fails
the post-restore smoke instead of claiming health.

The final core and Odoo tests cover 20 independent profiles/ports/tokens,
rejection of 21, low-memory retention (20 stored, four enabled at 1g),
recovery at 3g, restore revocation, log retention and unchanged lower policies.
They verify 2g admits 15 and 2546 MiB admits 20; other products retain the
256 MiB reserve. The default profile's legacy startup below 646 MiB remains
an explicit exception to the full worst-case budget guarantee. A local
regression check also verifies the memory-refusal message reports 546 MiB
in both languages. The container smoke
now requires real sessions, checks all 380 directed crossings, and repeats
after a second container start, plus low-memory recovery and revoked restore.
Its local unit test checks the 380-pair coverage and refusal of placeholder
sessions or an accepted crossing; actual container execution is pending CI.

The source PaaS `ci_smoke_twenty_profiles.py` checks four patch conditions:
`_GLOBAL_WRITE_APPROVALS`, the four-write-switch decision marker,
`direct_writes_enabled`, and absence of `PATCH_HIDE_3STEP`. The unchanged
Podman Odoo Dockerfile explicitly verifies the same four conditions and more.
That is static compatibility evidence, not proof of any built image's state.
The owner's PaaS image evidence is separate and is not counted as a Podman run.

Initial attempts and their logs remain: pytest collection failed before
explicit plugin selection; UI initially lacked React; one test initially
expected a healthy rollback from an already missing env. Those issues were
resolved as described, and affected tests were rerun. No failures were deleted
or silently counted as passes.

Release environment and commands are in [the delivery runbook](odoo-20-accounts.md).
The clean merged-main gate is preserved. Build and publication remain queued
by the owner; no push, merge, production action or additional agent was used.

## Changed paths

All paths below are relative to this Podman repository.

```text
README.md
README_zh-TW.md
docs/odoo-20-accounts-verification-20261202.md
docs/odoo-20-accounts.md
docs/plans/2026-12-02-odoo-20-accounts.md
docs/release-provenance-guard.md
products/PROVENANCE.md
products/README.md
products/apps/odoo/README.md
products/apps/odoo/odoo_mcp_admin/main.py
products/apps/odoo/tests/test_multi_profiles.py
products/deploy/build-release-images.sh
products/deploy/catalog.json
products/deploy/manage.sh
products/deploy/release_preflight.py
products/deploy/shared/catalog.py
products/deploy/shared/lifecycle.sh
products/deploy/shared/tests/container-smoke.sh
products/deploy/shared/tests/profile-smoke.py
products/deploy/shared/tests/quadlet-dryrun.sh
products/deploy/shared/tests/test_build_release_images.py
products/deploy/shared/tests/test_deploy.py
products/deploy/shared/tests/test_installer_memory.py
products/deploy/shared/tests/test_profile_smoke.py
products/deploy/shared/tests/test_release_rollback.py
products/packages/mcp-admin-core/mcp_admin_core/launch_policy.py
products/packages/mcp-admin-core/mcp_admin_core/profiles.py
products/packages/mcp-admin-core/mcp_admin_core/request_budget.py
products/packages/mcp-admin-core/mcp_admin_core/routers/logs.py
products/packages/mcp-admin-core/tests/test_gateway_queue.py
products/packages/mcp-admin-core/tests/test_profiles.py
products/packages/mcp-admin-core/tests/test_twenty_profiles.py
products/scripts/check-release-wiring.py
products/scripts/tests/test_check_release_wiring.py
```
