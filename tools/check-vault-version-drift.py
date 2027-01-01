#!/usr/bin/env python3
"""Report when the Vault client and pinned server versions drift apart.

The server and injector agent tags live in the chart values, the unseal client
image in the CronJob, and nothing but convention moves them together. A client
one patch release behind is reported as a warning, since a server patch may
land first. Anything further apart fails.

Usage:
    python3 tools/check-vault-version-drift.py

Exit codes: 0 = aligned, or the client trails by one patch; 1 = drifted, or a
version could not be read.
"""
import re
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
VALUES = Path("tenants/platform/services/vault/values.yaml")
CRONJOB = Path("tenants/platform/services/vault/postInstall/vault-unseal-cronjob.yaml")
TAG_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
CLIENT_RE = re.compile(r"^hashicorp/vault:([^@]+)(?:@sha256:[a-f0-9]+)?$")


def parse(tag: object, where: str) -> tuple:
    match = TAG_RE.match(str(tag))
    if not match:
        raise ValueError(f"{where}: {tag!r} is not a X.Y.Z version")
    return tuple(int(part) for part in match.groups())


def client_tags(cronjob: dict) -> set:
    containers = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"]
    tags = set()
    for container in containers:
        match = CLIENT_RE.match(container["image"])
        if match:
            tags.add(match.group(1))
    if not tags:
        raise ValueError(f"{CRONJOB}: no hashicorp/vault image found")
    return tags


def check(values: dict, cronjob: dict) -> tuple:
    """Return (errors, warnings)."""
    server = values["server"]["image"]["tag"]
    agent = values["injector"]["agentImage"]["tag"]
    server_version = parse(server, f"{VALUES} server.image.tag")
    errors, warnings = [], []
    if parse(agent, f"{VALUES} injector.agentImage.tag") != server_version:
        errors.append(f"injector agent {agent} differs from server {server}")
    for client in sorted(client_tags(cronjob)):
        version = parse(client, str(CRONJOB))
        if version == server_version:
            continue
        message = f"unseal client {client} differs from server {server}"
        one_patch_behind = (
            version[:2] == server_version[:2] and server_version[2] - version[2] == 1
        )
        (warnings if one_patch_behind else errors).append(message)
    return errors, warnings


def main(root: Path = REPO_ROOT) -> int:
    try:
        values = yaml.safe_load((root / VALUES).read_text(encoding="utf-8"))
        cronjob = yaml.safe_load((root / CRONJOB).read_text(encoding="utf-8"))
        errors, warnings = check(values, cronjob)
    except (OSError, KeyError, TypeError, ValueError, yaml.YAMLError) as exc:
        print(f"::error::vault-version-drift: could not read the pinned versions: {exc!r}")
        return 1
    for message in warnings:
        print(f"::warning file={CRONJOB}::{message}")
    for message in errors:
        print(f"::error file={CRONJOB}::{message}")
    if not errors and not warnings:
        print("vault-version-drift: server, agent and unseal client versions match")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
