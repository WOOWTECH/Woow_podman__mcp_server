#!/usr/bin/env python3
"""Check the release image bindings that installs and upgrades rely on.

Since 2026-11-17 this repository owns the product source (decision 10 in
docs/plans/2026-11-14-multi-profile-alignment.md), so pull requests here review
it and there is no vendored-source snapshot to refresh. This check keeps the
bindings that snapshot also guarded: the Headscale Quadlet runs only the image
the release gate resolved, the Headscale installer is wired to that gate, and
the shared image version names the PaaS fork base recorded in the catalog.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]


def check() -> dict[str, str]:
    catalog = json.loads((ROOT / "deploy/catalog.json").read_text())
    fork_base = catalog["paas_source_commit"]
    version = (ROOT / "deploy/headscale/VERSION").read_text().strip()
    quadlet = (ROOT / "deploy/headscale/quadlet/headscale-mcp-admin.container").read_text()
    image_lines = [line for line in quadlet.splitlines()
                   if re.match(r"^\s*Image\s*=", line)]
    if image_lines != ["Image=@@IMAGE@@"]:
        raise ValueError("Headscale Quadlet must have exactly one signed image placeholder")
    install = (ROOT / "deploy/headscale/scripts/install.sh").read_text()
    render_vars = (ROOT / "deploy/headscale/quadlet/render-vars").read_text().splitlines()
    if ("mcp_release_gate \"$APP\" headscale" not in install
            or "IMAGE=$IMAGE" not in install
            or "IMAGE" not in render_vars):
        raise ValueError("Headscale signed image renderer is not wired to release gate")
    if not re.fullmatch(r"[0-9a-f]{40}", fork_base):
        raise ValueError("invalid PaaS fork base")
    versions = {"shared": catalog["image_version"]}
    for name, item in catalog.get("products", {}).items():
        if "image_version" in item:
            if name == "headscale":
                raise ValueError("Headscale uses its VERSION, not an image_version override")
            versions[name] = item["image_version"]
    for name, image_version in versions.items():
        if (not isinstance(image_version, str)
                or not re.fullmatch(rf"paas-{fork_base[:7]}-podman\.[1-9][0-9]*", image_version)):
            raise ValueError(f"{name} image version must name the PaaS fork base and release number")
    return {
        "fork_base": fork_base,
        "headscale_version": version,
        "shared_image_version": catalog["image_version"],
    }


def main() -> int:
    try:
        state = check()
    except (OSError, KeyError, ValueError) as exc:
        print(f"release wiring check failed: {exc}", file=sys.stderr)
        return 1
    print(f"release wiring ok: Headscale {state['headscale_version']}, shared images "
          f"{state['shared_image_version']}, PaaS fork base {state['fork_base']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
