# Odoo 20-account Podman delivery

Base: `d3699b275cba2c31056fb2510e754276195f6fa6`; branch
`feat/odoo-20-accounts-20261202`. Only this Podman fork is changed.

1. Port the reviewed PaaS working-tree diff for the shared 19-extra-profile
   ceiling, Odoo policy, log capacity and associated tests. Keep the fork base
   and all existing Podman changes. Record the source file hashes locally.
2. Resolve optional per-product image versions consistently in the catalog,
   builder, release verifier and wiring checks. Bump only Odoo to
   `paas-48f394d-podman.4`; keep all other release references.
3. Default new Odoo installations to 3g. Preserve existing settings, including
   the legacy 1g fallback. Allow explicit upgrade `--memory`, validate it before
   backup/service changes, and restore the old environment as well as the old
   units and data on failure.
4. Extend tests for 20 profiles/rejection of 21, low-memory data preservation,
   restart persistence and restore-token revocation, plus installer/rollback
   and release-reference behavior. Extend the container smoke path for Odoo.
5. Update delivery docs and provenance; run isolated tests and record evidence.
   Reuse the source `.venv` read-only with Podman source paths first. Every pytest
   suite gets a distinct `.task-evidence/pytest-*` basetemp. No dependency sync,
   cache patching, external hosts, container deployment or agents.
6. Review the final diff and commit locally. Container verification and release
   require a separate rootless Podman/cgroup-v2/systemd test environment. Do not
   push, merge or deploy in this task.

The clone's 2 GiB storage preflight passed with about 137 GiB available after
the estimate (30 GiB reserve). No new runtime is needed. Task directories,
process IDs and test output are recorded in ignored `.task-evidence/`.
