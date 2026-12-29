#!/usr/bin/env python3
"""Tests for tools/check-tenant-removal.py against real git repositories."""

import contextlib
import importlib.util
import io
import subprocess
import tempfile
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "check_tenant_removal", Path(__file__).resolve().parents[1] / "check-tenant-removal.py"
)
car = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(car)


def service(name, namespace="ns", chart="c", revision="1"):
    return f"  - name: {name}\n    namespace: {namespace}\n    chart: {chart}\n    revision: '{revision}'\n"


def block(key, items):
    return f"{key}: []\n" if not items else f"{key}:\n" + "".join(items)


def tenant(name="t", namespaces=("ns", "other"), services=(service("a"), service("b")), repo="https://x/r.git"):
    return (f"name: {name}\ndeploymentRepo:\n  url: '{repo}'\n"
            + block("namespaces", [f"  - name: {n}\n" for n in namespaces]) + block("services", services))


ONE = "tenants/one/tenant.yaml"
TWO = "tenants/two/tenant.yaml"
BOTH = (service("a"), service("b"))
CHART = "helm-charts/tenant-envelope/values.yaml"


def defaults(url="https://x/platform.git", revision="main", deployment="main"):
    return (f"deploymentRepo:\n  url: ''\n  revision: {deployment}\n"
            f"_platform:\n  repoURL: {url}\n  revision: {revision}\n")


class RepoCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.git("init", "-q", "-b", "main")
        self.base = self.commit({ONE: tenant(), TWO: tenant("two"), CHART: defaults()})

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t",
             "-c", "commit.gpgsign=false", *args],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

    def commit(self, files):
        for name, text in files.items():
            path = self.repo / name
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "c")
        return self.git("rev-parse", "HEAD")

    def run_check(self, event="push", before=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = car.main(["--repo", str(self.repo), "--event", event,
                             "--before", self.base if before is None else before])
        return code, out.getvalue()

    def check(self, files):
        self.commit(files)
        return self.run_check()


class Changes(RepoCase):
    def assert_fails(self, files, text):
        code, out = self.check(files)
        self.assertEqual(code, 1, out)
        self.assertIn(text, out)

    def assert_passes(self, files):
        code, out = self.check(files)
        self.assertEqual(code, 0, out)

    def test_emptied_services(self):
        self.assert_fails({ONE: tenant(services=())}, "service/one/a is removed")

    def test_missing_or_null_lists(self):
        for text in ("name: t\nnamespaces: []\n", "name: t\nnamespaces: []\nservices:\n"):
            self.assert_fails({ONE: text}, "'services' is missing")
        self.assert_fails({ONE: "name: t\nservices: []\n"}, "'namespaces' is missing")

    def test_removed_and_renamed_service(self):
        self.assert_fails({ONE: tenant(services=(service("a"),))}, "service/one/b is removed")
        self.assert_fails({ONE: tenant(services=(service("a"), service("c")))}, "service/one/b is removed")

    def test_removed_namespace(self):
        self.assert_fails({ONE: tenant(namespaces=("ns",))}, "namespace/one/other is removed")

    def test_deleted_tenant_reports_the_tenant_only(self):
        code, out = self.check({ONE: None})
        self.assertEqual(code, 1, out)
        self.assertIn("remove tenant/one: <reason>", out)
        self.assertNotIn("service/", out)

    def test_renamed_tenant_folder(self):
        self.assert_fails({ONE: None, "tenants/uno/tenant.yaml": tenant()}, "tenant/one is removed")

    def test_renamed_tenant(self):
        self.assert_fails({ONE: tenant("uno")}, "move tenant/one: <reason>")

    def test_moved_service(self):
        for changed in (service("a", namespace="other"), service("a", chart="d")):
            self.assert_fails({ONE: tenant(services=(changed, service("b")))}, "move service/one/a: <reason>")

    def test_changed_chart_path(self):
        self.base = self.commit({ONE: tenant(services=(flagged("a", chartPath="x"), service("b")))})
        self.assert_fails({ONE: tenant(services=(flagged("a", chartPath="y"), service("b")))},
                          "changes chartPath from x to y")

    def test_raw_manifests_switched_either_way(self):
        raw = tenant(services=(flagged("a", rawManifests="true"), service("b")))
        self.assert_fails({ONE: raw}, "rawManifests from False to True")
        self.base = self.git("rev-parse", "HEAD")
        self.assert_fails({ONE: tenant()}, "rawManifests from True to False")

    def test_yaml_that_crashes_the_parser(self):
        for text in ("name: !!bool maybe\n", "name: !!timestamp foo\n"):
            self.assert_fails({ONE: text}, "tenants/one/tenant.yaml: not valid YAML")

    def test_deployment_repo(self):
        self.assert_fails({ONE: tenant(repo="")}, "remove deploymentRepo/one: <reason>")
        self.assert_fails({ONE: tenant(repo="https://x/other.git")}, "move deploymentRepo/one: <reason>")

    def test_duplicate_name(self):
        self.assert_fails({ONE: tenant(services=BOTH + (service("a"),))}, "listed twice")

    def test_invalid_yaml(self):
        self.assert_fails({ONE: "name: [\n"}, "not valid YAML")

    def test_additions_reordering_and_changed_values(self):
        self.assert_passes({
            ONE: tenant(namespaces=("other", "ns", "new"),
                        services=(service("b", revision="2"), service("a"), service("c"))),
            "tenants/new/tenant.yaml": tenant("new", services=()),
        })

    def test_declared_removals(self):
        self.assert_passes({
            ONE: tenant(namespaces=("ns",), services=()),
            TWO: None,
            car.DECLARATIONS: "# h\nremove service/one/a: x\nremove service/one/b: x\n"
                              "remove namespace/one/other: x\nremove tenant/two: x\n",
        })

    def test_declared_move(self):
        self.assert_passes({
            ONE: tenant(services=(service("a", namespace="other"), service("b"))),
            car.DECLARATIONS: "move service/one/a: new namespace\n",
        })

    def test_wrong_action_does_not_count(self):
        self.assert_fails({ONE: tenant(services=(service("a"),)), car.DECLARATIONS: "move service/one/b: x\n"},
                          "service/one/b is removed")

    def test_declaration_without_reason(self):
        self.assert_fails({car.DECLARATIONS: "remove service/one/b:\n"}, "cannot read line")

    def test_old_declaration_permits_nothing(self):
        self.base = self.commit({car.DECLARATIONS: "remove service/one/b: earlier\n"})
        self.assert_fails({ONE: tenant(services=(service("a"),))}, "service/one/b is removed")

    def test_output_cannot_start_a_workflow_command(self):
        bad = service('"x\\n::warning::y"')
        code, out = self.check({ONE: tenant(services=BOTH + (bad, bad))})
        self.assertEqual(code, 1)
        self.assertNotIn("\n::warning", out)


class Base(RepoCase):
    def test_push_compares_the_whole_range(self):
        self.commit({ONE: tenant(services=(service("a"),))})
        self.commit({"x": "later commit\n"})
        self.assertEqual(self.run_check()[0], 1)

    def merge_of(self, branch_files, main_files=None):
        self.git("checkout", "-q", "-b", "pr")
        self.commit(branch_files)
        self.git("checkout", "-q", "main")
        if main_files:
            self.commit(main_files)
        self.git("merge", "-q", "--no-ff", "-m", "m", "pr")

    def test_pull_request_fails_on_its_own_removal(self):
        self.merge_of({ONE: tenant(services=(service("a"),))})
        self.assertEqual(self.run_check("pull_request", "")[0], 1)

    def test_pull_request_ignores_what_main_gained_meanwhile(self):
        self.merge_of({"x": "1\n"}, {ONE: tenant(services=BOTH + (service("z"),))})
        code, out = self.run_check("pull_request", "")
        self.assertEqual(code, 0, out)

    def test_pull_request_without_a_merge_commit_fails_closed(self):
        self.assertEqual(self.run_check("pull_request", "")[0], 2)

    def test_shallow_checkout_fails_closed(self):
        self.merge_of({"x": "1\n"})
        with tempfile.TemporaryDirectory() as clone:
            subprocess.run(["git", "clone", "-q", "--depth=1", f"file://{self.repo}", clone], check=True)
            self.repo = Path(clone)
            self.assertEqual(self.run_check("pull_request", "")[0], 2)
            self.assertEqual(self.run_check("push")[0], 2)

    def test_unknown_or_zero_previous_commit_fails_closed(self):
        for before in ("", "0" * 40, "1" * 40, "HEAD"):
            self.assertEqual(self.run_check("push", before)[0], 2, before)

    def test_unsupported_event_fails_closed(self):
        self.assertEqual(self.run_check("schedule")[0], 2)

    def test_dispatch_compares_with_the_merge_base(self):
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.commit({ONE: tenant(services=(service("a"),))})
        self.assertEqual(self.run_check("workflow_dispatch", "")[0], 1)



def flagged(name, **flags):
    return service(name) + "".join(f"    {k}: {v}\n" for k, v in flags.items())


class Sources(RepoCase):
    def one(self, **kwargs):
        return self.check({ONE: tenant(**kwargs)})

    def rebase_on(self, text):
        self.base = self.commit({ONE: text})

    def test_deployment_repo_revision(self):
        with_revision = tenant().replace("  url:", "  revision: main\n  url:")
        self.rebase_on(with_revision)
        code, out = self.check({ONE: with_revision.replace("revision: main", "revision: old-tag")})
        self.assertEqual(code, 1, out)
        self.assertIn("move deploymentRepo/one: <reason>", out)

    def test_post_install_switched_off_or_dropped(self):
        for after in (flagged("a", postInstall="false"), service("a")):
            self.rebase_on(tenant(services=(flagged("a", postInstall="true"), service("b"))))
            code, out = self.one(services=(after, service("b")))
            self.assertEqual(code, 1, out)
            self.assertIn("move service/one/a: <reason>", out)

    def test_post_install_switched_on_passes(self):
        code, out = self.one(services=(flagged("a", postInstall="true"), service("b")))
        self.assertEqual(code, 0, out)

    def test_raw_manifests_false_is_the_same_as_absent(self):
        code, out = self.one(services=(flagged("a", rawManifests="false"), service("b")))
        self.assertEqual(code, 0, out)

    def test_service_repo(self):
        code, out = self.one(services=(flagged("a", repo="https://x/charts"), service("b")))
        self.assertEqual(code, 1, out)
        self.assertIn("changes repo", out)

    def test_platform_source_override(self):
        for override in ("  revision: old\n", "  repoURL: https://x/fork.git\n"):
            code, out = self.check({ONE: tenant() + "_platform:\n" + override})
            self.assertEqual(code, 1, out)
            self.assertIn("move platformSource/one: <reason>", out)

    def test_platform_source_spelled_out_as_default_passes(self):
        code, out = self.check({ONE: tenant() + "_platform:\n  revision: main\n"})
        self.assertEqual(code, 0, out)


class EffectiveSource(RepoCase):
    RAW = {"rawManifests": "true", "repo": "''", "chart": "''", "postInstall": "true"}

    def edit(self, before, after):
        self.base = self.commit({ONE: tenant(services=(before, service("b")))})
        return self.check({ONE: tenant(services=(after, service("b")))})

    def assert_no_change(self, before, after):
        code, out = self.edit(before, after)
        self.assertEqual(code, 0, out)

    def raw(self, **changed):
        flags = {k: v for k, v in {**self.RAW, **changed}.items() if v is not None}
        return "  - name: a\n    namespace: ns\n" + "".join(f"    {k}: {v}\n" for k, v in flags.items())

    def test_fields_a_raw_manifests_service_never_reads(self):
        for changed in ({"postInstall": "false"}, {"postInstall": None}, {"repo": None, "chart": None},
                        {"repo": "https://x", "chart": "d", "chartPath": "p"}):
            self.assert_no_change(self.raw(), self.raw(**changed))

    def test_empty_chart_path_is_the_same_as_absent(self):
        self.assert_no_change(flagged("a", chartPath="''"), service("a"))
        self.assert_no_change(service("a"), flagged("a", chartPath="''"))

    def test_chart_is_unused_beside_a_chart_path(self):
        self.assert_no_change(flagged("a", chartPath="p"),
                              flagged("a", chartPath="p").replace("chart: c", "chart: d"))

    def test_default_deployment_revision(self):
        spelled = tenant().replace("  url:", "  revision: main\n  url:")
        for before, after in ((spelled, tenant()), (tenant(), spelled)):
            self.base = self.commit({ONE: before})
            code, out = self.check({ONE: after})
            self.assertEqual(code, 0, out)

    def test_null_deployment_revision_is_not_the_default(self):
        code, out = self.check({ONE: tenant().replace("  url:", "  revision:\n  url:")})
        self.assertEqual(code, 1, out)
        self.assertIn("move deploymentRepo/one: <reason>", out)


class ChartDefaults(RepoCase):
    def test_changed_platform_default(self):
        for changed in (defaults(revision="old"), defaults(url="https://x/fork.git")):
            code, out = self.check({CHART: changed})
            self.assertEqual(code, 1, out)
            self.assertIn("move platformSource/one: <reason>", out)
            self.assertIn("move platformSource/two: <reason>", out)

    def test_changed_deployment_revision_default(self):
        code, out = self.check({CHART: defaults(deployment="old")})
        self.assertEqual(code, 1, out)
        self.assertIn("move deploymentRepo/one: <reason>", out)

    def test_declared_default_change(self):
        code, out = self.check({CHART: defaults(revision="old"), car.DECLARATIONS:
                                "move platformSource/one: x\nmove platformSource/two: x\n"})
        self.assertEqual(code, 0, out)

    def test_overriding_tenant_is_not_affected(self):
        self.base = self.commit({ONE: tenant() + "_platform:\n  revision: pinned\n", TWO: None})
        code, out = self.check({CHART: defaults(revision="old")})
        self.assertEqual(code, 0, out)

    def test_defaults_that_cannot_be_read_fail_closed(self):
        for text in ("a: !!bool maybe\n", "[]\n", None):
            code, out = self.check({CHART: text})
            self.assertEqual(code, 1, out)
            self.assertIn(CHART, out)
            self.base = self.git("rev-parse", "HEAD")
            self.check({CHART: defaults()})
            self.base = self.git("rev-parse", "HEAD")

    def test_broken_defaults_on_the_base_do_not_block(self):
        self.base = self.commit({CHART: "a: [\n"})
        for files in ({"x": "1\n"}, {CHART: defaults()}):
            code, out = self.check(files)
            self.assertEqual(code, 0, out)


class Rollback(RepoCase):
    def test_reverting_a_declared_move_needs_a_second_line(self):
        line = "move service/one/a: x\n"
        moved = tenant(services=(service("a", namespace="other"), service("b")))
        self.base = self.commit({ONE: moved, car.DECLARATIONS: line})
        self.assertEqual(self.check({ONE: tenant()})[0], 1)
        self.assertEqual(self.check({car.DECLARATIONS: line + "move service/one/a: roll back\n"})[0], 0)


class BrokenBase(RepoCase):
    def break_base(self, text="name: [\n"):
        self.base = self.commit({ONE: text})

    def test_untouched_broken_file_warns_and_passes(self):
        self.break_base()
        code, out = self.check({"x": "release\n"})
        self.assertEqual(code, 0, out)
        self.assertIn("::warning::tenants/one/tenant.yaml: not valid YAML", out)

    def test_untouched_broken_file_does_not_hide_other_removals(self):
        self.break_base()
        code, out = self.check({TWO: None})
        self.assertEqual(code, 1, out)
        self.assertIn("tenant/two is removed", out)

    def test_changing_a_broken_file_needs_a_repair_line(self):
        self.break_base()
        code, out = self.check({ONE: tenant()})
        self.assertEqual(code, 1, out)
        self.assertIn("repair tenants/one/tenant.yaml: <reason>", out)

    def test_declared_repair_passes_loudly(self):
        self.break_base()
        code, out = self.check({ONE: tenant(), car.DECLARATIONS: f"repair {ONE}: syntax\n"})
        self.assertEqual(code, 0, out)
        self.assertIn("::warning::", out)

    def test_declared_repair_still_guards_the_last_readable_version(self):
        self.break_base()
        code, out = self.check({ONE: tenant(services=()), car.DECLARATIONS: f"repair {ONE}: syntax\n"})
        self.assertEqual(code, 1, out)
        self.assertIn("service/one/a is removed", out)

    def test_duplicate_on_the_base_does_not_block_other_changes(self):
        self.break_base(tenant(services=BOTH + (service("a"),)))
        code, out = self.check({"x": "release\n"})
        self.assertEqual(code, 0, out)
        self.assertIn("listed twice", out)

    def test_duplicated_entry_is_still_guarded(self):
        self.break_base(tenant(services=BOTH + (service("a"),)))
        code, out = self.check({ONE: tenant(services=(service("b"),))})
        self.assertEqual(code, 1, out)
        self.assertIn("service/one/a is removed", out)


class Declarations(RepoCase):
    def test_reworded_or_respaced_line_is_not_new(self):
        self.base = self.commit({car.DECLARATIONS: "remove service/one/b: earlier\n"})
        for line in ("remove service/one/b: reworded\n", "remove service/one/b:   earlier\n"):
            code, out = self.check({ONE: tenant(services=(service("a"),)), car.DECLARATIONS: line})
            self.assertEqual(code, 1, out)


class Nested(RepoCase):
    NESTED = "tenants/one/services/x/tenant.yaml"

    def test_git_star_crosses_directories(self):
        self.commit({self.NESTED: "name: x\n"})
        self.assertIn(self.NESTED, self.git("ls-files", "--", "tenants/*/tenant.yaml").split())

    def test_nested_tenant_file_fails(self):
        code, out = self.check({self.NESTED: tenant("x")})
        self.assertEqual(code, 1, out)
        self.assertIn(self.NESTED, out)

if __name__ == "__main__":
    unittest.main()
