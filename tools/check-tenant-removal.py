#!/usr/bin/env python3
"""Fail when a change would make Argo CD delete or replace what a tenant runs.

The ApplicationSets read tenants/<tenant>/tenant.yaml, and a shorter list or a
missing file is valid input to them: they delete whatever is no longer there.
So an entry may only disappear, or change where it deploys, when the same
change adds a line to tenants/removals.txt:

    remove <id>: <reason>   (removed or renamed)
    move <id>: <reason>     (where or what it deploys changed)
    repair <path>: <reason> (the base branch's copy cannot be read)

where <id> is tenant/<tenant>, namespace/<tenant>/<name>,
service/<tenant>/<name>, deploymentRepo/<tenant> or platformSource/<tenant>.
Removing a tenant covers everything in it. What is compared is what the chart
renders: fields it does not read for an entry are ignored, and its own defaults
are read from its values.yaml on each side. A repaired file is compared with its
last readable version.

A service's revision is not guarded: it is how a service is upgraded. Only a line the change itself adds counts, so an old line
permits nothing.

Exit codes: 0 pass, 1 undeclared or invalid, 2 the base could not be read.
"""

import argparse
import collections
import re
import subprocess
import sys
from pathlib import Path

import yaml

DECLARATIONS = "tenants/removals.txt"
CHART_VALUES = "helm-charts/tenant-envelope/values.yaml"
CONFIG = re.compile(r"tenants/([^/]+)/tenant\.yaml")
DECLARATION = re.compile(r"(remove|move|repair) (\S+): *(\S.*)")
# A change to one of these makes Argo CD prune what the service deployed.
MOVE_FIELDS = ("namespace", "repo", "chart", "chartPath", "rawManifests", "postInstall")
# The generator runs "git ls-files", whose "*" also matches "/".
READ_BY_ARGO = re.compile(r"tenants/.+/tenant\.yaml")


class BaseUnreadable(Exception):
    pass


def clean(value):
    # Pull request content reaches the job log, where a newline could start a
    # workflow command.
    return str(value).encode("unicode_escape").decode().replace("%", "%25")


def git(repo, *args):
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, errors="replace")
    if result.returncode != 0:
        raise BaseUnreadable(f"git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout


def resolve_base(repo, event, before):
    if event == "pull_request":
        # The checkout is the merge of the head into the current base branch,
        # so its first parent isolates exactly what the pull request changes.
        git(repo, "rev-parse", "--verify", "HEAD^2^{commit}")
        ref = "HEAD^1"
    elif event == "push":
        if not re.fullmatch(r"[0-9a-f]{40}", before) or set(before) == {"0"}:
            raise BaseUnreadable("the push event names no previous commit")
        ref = before
    elif event == "workflow_dispatch":
        ref = git(repo, "merge-base", "refs/remotes/origin/main", "HEAD").strip()
    else:
        raise BaseUnreadable(f"unsupported event {event!r}")
    return git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()


def read_base(repo, base):
    paths = git(repo, "ls-tree", "-r", "-z", "--name-only", base, "--", "tenants").split("\0")
    files = {p: git(repo, "show", f"{base}:{p}") for p in paths if READ_BY_ARGO.fullmatch(p) or p == DECLARATIONS}
    if git(repo, "ls-tree", "--name-only", base, "--", CHART_VALUES):
        files[CHART_VALUES] = git(repo, "show", f"{base}:{CHART_VALUES}")
    return files


def read_head(repo):
    paths = [*repo.glob("tenants/**/tenant.yaml"), repo / DECLARATIONS, repo / CHART_VALUES]
    return {p.relative_to(repo).as_posix(): p.read_text(errors="replace") for p in paths if p.is_file()}


def parse_defaults(text):
    """What the envelope chart uses when a tenant.yaml does not set it, or None."""
    try:
        document = yaml.safe_load(text)
        platform, deployment = document["_platform"], document["deploymentRepo"]
        return {
            "_platform": {f: platform.get(f) for f in ("repoURL", "revision")},
            "revision": deployment.get("revision"),
        }
    except Exception:  # bad tags raise KeyError, AttributeError and others
        return None


def service_source(entry):
    """Reduce a services entry to what the chart renders from it."""
    values = {f: entry.get(f) or None for f in MOVE_FIELDS}
    raw = values["rawManifests"] = bool(values["rawManifests"])
    values["postInstall"] = bool(values["postInstall"]) and not raw
    if raw:
        values.update(repo=None, chart=None, chartPath=None)
    elif values["chartPath"]:
        values["chart"] = None
    return values


def parse_file(path, text, defaults):
    """Map each id to what decides where and what it deploys, or report why not."""
    tenant = CONFIG.fullmatch(path).group(1)
    try:
        document = yaml.safe_load(text)
    except Exception:  # bad tags raise KeyError, AttributeError and others
        return {}, [f"{clean(path)}: not valid YAML"]
    if not isinstance(document, dict):
        return {}, [f"{clean(path)}: not a mapping"]
    found, problems = {f"tenant/{tenant}": [{"name": document.get("name")}]}, []

    repository = document.get("deploymentRepo")
    if isinstance(repository, dict) and repository.get("url"):
        found[f"deploymentRepo/{tenant}"] = [
            {"url": repository.get("url"), "revision": repository.get("revision", defaults["revision"])}
        ]
    override = document.get("_platform")
    override = override if isinstance(override, dict) else {}
    found[f"platformSource/{tenant}"] = [{f: override.get(f, d) for f, d in defaults["_platform"].items()}]

    for key, kind, source in (("namespaces", "namespace", lambda _: {}), ("services", "service", service_source)):
        entries = document.get(key)
        if not isinstance(entries, list):
            problems.append(f"{clean(path)}: '{key}' is missing or is not a list")
            continue
        for index, entry in enumerate(entries):
            name = entry.get("name") if isinstance(entry, dict) else None
            if not isinstance(name, str) or not name:
                problems.append(f"{clean(path)}: {key}[{index}] has no name")
                continue
            found.setdefault(f"{kind}/{tenant}/{name}", []).append(source(entry))
    return found, problems


def changes(old, new):
    # Switching postInstall on only adds resources.
    return [(f, old[f], new[f]) for f in old if old[f] != new[f] and not (f == "postInstall" and new[f])]


def parse_declarations(text):
    """Count lines by (action, id), so rewording a reason declares nothing new."""
    found, unreadable = collections.Counter(), collections.Counter()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = DECLARATION.fullmatch(line)
        if match:
            found[match.group(1, 2)] += 1
        else:
            unreadable[line] += 1
    return found, unreadable


def last_readable(path, history, defaults):
    for text in history(path):
        entries, problems = parse_file(path, text, defaults)
        if not problems:
            return entries
    print(f"::warning::{clean(path)}: no readable version in history, nothing to compare with")
    return {}


def compare(base_files, head_files, history):
    errors = []
    old_lines, old_unreadable = parse_declarations(base_files.get(DECLARATIONS, ""))
    new_lines, new_unreadable = parse_declarations(head_files.get(DECLARATIONS, ""))
    declared = set(new_lines - old_lines)
    for line in new_unreadable:
        if new_unreadable[line] > old_unreadable[line]:
            errors.append(f"{DECLARATIONS}: cannot read line: {clean(line)}")
        else:
            print(f"::warning::{DECLARATIONS}: cannot read line: {clean(line)}")

    base_defaults = parse_defaults(base_files.get(CHART_VALUES, ""))
    head_defaults = parse_defaults(head_files.get(CHART_VALUES, ""))
    if head_defaults is None:
        message = f"{CHART_VALUES}: cannot read the _platform and deploymentRepo defaults"
        if base_defaults is not None or head_files.get(CHART_VALUES) != base_files.get(CHART_VALUES):
            return [*errors, message]
        print(f"::warning::{message} (already on the base branch, unchanged here)")
    empty = {"_platform": {}, "revision": None}
    head_defaults = head_defaults or base_defaults or empty
    base_defaults = base_defaults or head_defaults

    before, after = {}, {}
    for path in sorted(base_files.keys() | head_files.keys()):
        if path in (DECLARATIONS, CHART_VALUES):
            continue
        if not CONFIG.fullmatch(path):
            if path in head_files:
                errors.append(f"{clean(path)}: Argo CD reads this too, because its '*' matches '/'; keep tenant files at tenants/<tenant>/tenant.yaml")
            continue
        old, old_problems = parse_file(path, base_files[path], base_defaults) if path in base_files else ({}, [])
        new, new_problems = parse_file(path, head_files[path], head_defaults) if path in head_files else ({}, [])
        if old_problems:
            # Failing here unconditionally would leave no way to repair the base
            # branch, and would block every change that does not touch the file.
            if head_files.get(path) == base_files[path]:
                for problem in old_problems:
                    print(f"::warning::{problem} (already on the base branch, unchanged here)")
                continue
            if ("repair", path) not in declared:
                errors.extend(f"base branch: {p}" for p in old_problems)
                errors.append(
                    f"{clean(path)} cannot be compared. To repair it, add to {DECLARATIONS}: "
                    f"repair {clean(path)}: <reason>"
                )
                continue
            print(f"::warning::{clean(path)}: repair declared, comparing with its last readable version")
            old = last_readable(path, history, base_defaults)
        if new_problems:
            errors.extend(new_problems)
            continue
        for identifier, values in new.items():
            if len(values) > 1:
                message = f"{clean(path)}: {clean(identifier)} is listed twice"
                if len(values) > len(old.get(identifier, [])):
                    errors.append(message)
                else:
                    print(f"::warning::{message}")
        before.update(old)
        after.update(new)
    for identifier, old_values in sorted(before.items()):
        kind, tenant = identifier.split("/")[:2]
        if kind != "tenant" and f"tenant/{tenant}" not in after and f"tenant/{tenant}" in before:
            continue
        if identifier not in after:
            action, what = "remove", "is removed or renamed"
        else:
            changed = []
            for new_values in after[identifier]:
                differences = [changes(old, new_values) for old in old_values]
                if all(differences):
                    changed = differences[0]
                    break
            if not changed:
                continue
            action = "move"
            what = "changes " + ", ".join(
                f"{f} from {clean(a)} to {clean(b)}" for f, a, b in changed
            )
        if (action, identifier) in declared:
            print(f"declared: {clean(identifier)} {what}")
        else:
            errors.append(
                f"{clean(identifier)} {what}; Argo CD would delete what it deployed. "
                f"If intended, add to {DECLARATIONS}: {action} {clean(identifier)}: <reason>"
            )
    return errors


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--event", required=True, help="GitHub event name")
    parser.add_argument("--before", default="", help="previous commit of a push event")
    parser.add_argument("--repo", type=Path, default=Path("."))
    args = parser.parse_args(argv)
    def history(path):
        for commit in git(args.repo, "log", "--format=%H", base, "--", path).split():
            try:
                yield git(args.repo, "show", f"{commit}:{path}")
            except BaseUnreadable:
                continue  # the commit that deleted the file

    try:
        base = resolve_base(args.repo, args.event, args.before)
        errors = compare(read_base(args.repo, base), read_head(args.repo), history)
    except BaseUnreadable as exc:
        print(f"::error::cannot read the base to compare against: {clean(exc)}")
        return 2
    for error in errors:
        print(f"::error::{error}")
    if not errors:
        print(f"no undeclared tenant, namespace or service removals or moves since {base}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
