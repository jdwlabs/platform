"""Checks the Discord alert messages Alertmanager would send.

The alerts are made up. Rendering goes through amtool, so it is Alertmanager's
own template code; the limits are Discord's and the notifier's.
"""

import os
import shutil
import subprocess
import sys
import unittest

import yaml

from render import CONFIGMAP, ROOT, START, alert, current_template, render

# The release the cluster runs. The notifier's template functions differ between
# releases, so another amtool proves nothing about the live messages.
VERSION = "0.35.1"
AMTOOL = os.environ.get("AMTOOL", "amtool")
EPOCH = int(START.timestamp())
CONFIG = (
    ROOT
    / "tenants/platform/services/kube-prometheus-stack/postInstall/alertmanager-config-externalsecret.yaml"
)

LABELS = {
    "alertname": "ServerUnreachable",
    "severity": "critical",
    "namespace": "games",
    "pod": "server-0",
}
ANNOTATIONS = {
    "summary": "Players cannot join the game server",
    "description": "Nobody can connect. The process is not answering.",
    "action": "Nothing yet",
    "runbook_url": "https://example.com/runbook#server",
    "dashboard_url": "https://example.com/dashboard",
}


def one(labels=None, annotations=None, **kwargs):
    return alert(
        {**LABELS, **(labels or {})},
        ANNOTATIONS if annotations is None else annotations,
        **kwargs,
    )


class Renderer(unittest.TestCase):
    def message(self, alerts):
        title, description = render(current_template(), alerts, AMTOOL)
        # Discord rejects or cuts anything past these.
        self.assertLessEqual(len(title), 256)
        self.assertLessEqual(len(description), 4096)
        self.assertLessEqual(len(title) + len(description), 6000)
        self.assertNotIn("\n", title)
        self.assertNotIn("<no value>", title + description)
        return title, description

class Messages(Renderer):
    def test_single(self):
        title, description = self.message([one()])
        self.assertEqual(title, "🔴 CRITICAL: Players cannot join the game server")
        self.assertEqual(
            description.splitlines(),
            [
                "**Where:** server-0 (games)",
                "**What to do:** Nothing yet",
                f"**Since:** <t:{EPOCH}:t> (<t:{EPOCH}:R>)",
                "[Runbook](https://example.com/runbook#server) · [Dashboard](https://example.com/dashboard)",
            ],
        )

    def test_group_of_one(self):
        self.assertEqual(self.message([one()]), self.message([one()]))

    def test_groups(self):
        for count, more in ((6, "and 1 more"), (30, "and 25 more")):
            with self.subTest(count=count):
                alerts = [one({"pod": f"server-{i}"}, after=i * 60) for i in range(count)]
                title, description = self.message(alerts)
                self.assertEqual(title, "🔴 CRITICAL: Players cannot join the game server")
                self.assertIn(f"server-4 (games) {more}\n", description)
                self.assertNotIn("server-5 (games)", description)
                self.assertIn(f"**Since:** <t:{EPOCH}:t> (<t:{EPOCH}:R>)", description)

    def test_group_with_different_sentences_counts_the_rest(self):
        alerts = [one({"pod": f"p{i}"}, {"summary": f"Pod p{i} is down"}) for i in range(3)]
        self.assertEqual(self.message(alerts)[0], "🔴 CRITICAL: Pod p0 is down (+2 more)")

    def test_most_severe_alert_speaks(self):
        title, description = self.message(
            [
                one({"pod": "a", "severity": "warning"}, {"summary": "Slow"}),
                one({"pod": "b"}, {"summary": "Down", "action": "Check the pod"}),
            ]
        )
        self.assertTrue(title.startswith("🔴 CRITICAL: Down"))
        self.assertIn("**What to do:** Check the pod", description)

    def test_severity_words(self):
        for severity, word in (("warning", "🟡 WARNING"), ("info", "🔵 INFO"), ("", "⚪ ALERT")):
            with self.subTest(severity=severity):
                self.assertTrue(self.message([one({"severity": severity})])[0].startswith(word + ": "))

    def test_missing_annotations(self):
        title, description = self.message([one(annotations={})])
        self.assertEqual(title, "🔴 CRITICAL: ServerUnreachable")
        self.assertIn("**What to do:** No instructions yet", description)
        self.assertNotIn("Runbook", description)

        title, description = self.message(
            [one(annotations={"description": "Only a description", "runbook_url": "https://example.com/r"})]
        )
        self.assertEqual(title, "🔴 CRITICAL: Only a description")
        self.assertIn("**What to do:** Open the runbook", description)
        self.assertIn("[Runbook](https://example.com/r)", description)

        _, description = self.message([alert({"alertname": "Bare"}, {})])
        self.assertNotIn("Where", description)

    def test_long_texts_keep_every_line(self):
        long = {key: "word_ " * 2000 for key in ("summary", "description", "action")}
        long["runbook_url"] = ANNOTATIONS["runbook_url"]
        alerts = [one({"pod": f"{'x' * 500}{i}"}, long) for i in range(30)]
        title, description = self.message(alerts)
        self.assertIn("…", title)
        self.assertIn("**Since:**", description)
        self.assertTrue(description.endswith(f"[Runbook]({long['runbook_url']})"))
        resolved = self.message([one(annotations=long, status="resolved")])[0]
        self.assertTrue(resolved.endswith("(lasted 11 minutes)"))

    def test_long_group_keeps_count_and_duration(self):
        alerts = [
            one({"pod": f"p{i}"}, {"summary": f"{i} " + "*_" * 500}, status="resolved", lasted=8_640_000)
            for i in range(30)
        ]
        title = self.message(alerts)[0]
        self.assertTrue(title.endswith("(+29 more) (lasted 100 days)"), title)

    def test_resolved_is_one_line(self):
        title, description = self.message([one(status="resolved")])
        self.assertEqual(title, "🟢 Over: Players cannot join the game server (lasted 11 minutes)")
        self.assertEqual(description, "")

        told = {**ANNOTATIONS, "resolved_summary": "Players can join the game server again"}
        title, description = self.message(
            [one({"pod": f"p{i}"}, told, status="resolved", after=i * 60) for i in range(6)]
        )
        self.assertEqual(title, "🟢 Players can join the game server again (lasted 16 minutes)")
        self.assertEqual(description, "")

    def test_duration_in_words(self):
        for seconds, words in (
            (0, "less than a minute"),
            (59, "less than a minute"),
            (60, "1 minute"),
            (663, "11 minutes"),
            (3600, "1 hour"),
            (7500, "2 hours 5 minutes"),
            (86700, "1 day"),
            (273_840, "3 days 4 hours"),
        ):
            with self.subTest(seconds=seconds):
                title = self.message([one(status="resolved", lasted=seconds)])[0]
                self.assertTrue(title.endswith(f"(lasted {words})"), title)

    def test_mixed_firing_and_resolved(self):
        title, description = self.message(
            [one({"pod": "old"}, status="resolved"), one({"pod": "new"}, after=120)]
        )
        self.assertTrue(title.startswith("🔴 CRITICAL: "))
        self.assertIn("**Where:** new (games)\n**Already over:** old (games)\n", description)
        self.assertIn(f"**Since:** <t:{EPOCH + 120}:t>", description)
        self.assertNotIn("\n\n", description)

    def test_markdown_and_mentions_are_inert(self):
        text = "**bold** _x_ ~~y~~ `z` ||s|| [a](https://example.com) <@123> @everyone @here"
        title, description = self.message(
            [one({"pod": "a_b*c"}, {"summary": text, "action": "> # @everyone"})]
        )
        for part in (title, description):
            self.assertNotIn("@everyone", part)
            self.assertNotIn("@here", part)
            self.assertNotIn("<@1", part)
        for raw in ("**bold", " _x_", "~~y", " `z`", "||s", " [a]"):
            self.assertNotIn(raw, title)
        self.assertIn(r"a\_b\*c", description)
        self.assertIn(r"**What to do:** \> \# @", description)

    def test_internal_addresses_and_labels_stay_out(self):
        title, description = self.message(
            [
                alert(
                    {"alertname": "X", "severity": "critical", "instance": "10.0.0.7:9100"},
                    {"summary": "10.0.0.7:9100 cannot reach thing.monitoring.svc.cluster.local:8080"},
                )
            ]
        )
        for part in (title, description):
            for secret in ("10.0.0", "svc.cluster", "generator", "9090", "alertname", "severity="):
                self.assertNotIn(secret, part)

    def test_node_alert_names_the_node_not_the_exporter(self):
        _, description = self.message([one({"node": "worker-1", "pod": "exporter-x", "namespace": "monitoring"})])
        self.assertIn("**Where:** worker-1 (monitoring)", description)
        _, description = self.message(
            [alert({"alertname": "X", "nodename": "worker-2", "instance": "10.0.0.7:9100"}, {})]
        )
        self.assertIn("**Where:** worker-2\n", description)

    def test_node_exporter_alert_names_the_server_not_its_pod(self):
        # The labels node-exporter really sends: nothing in them names the server.
        labels = {
            "alertname": "FilesystemReadOnly",
            "severity": "critical",
            "job": "node-exporter",
            "instance": "10.0.0.7:9100",
            "namespace": "monitoring",
            "pod": "node-exporter-abcde",
            "service": "node-exporter",
            "container": "node-exporter",
            "device": "/dev/sdc",
        }
        told = {"summary": "A data disk on worker-1 became read-only", "object": "worker-1"}
        _, description = self.message([alert(labels, told)])
        self.assertIn("**Where:** worker-1 /dev/sdc\n", description)

        _, description = self.message([alert(labels, {"summary": "A disk is read-only", "object": ""})])
        self.assertNotIn("Where", description)
        self.assertNotIn("node-exporter", description)

        _, description = self.message(
            [
                alert({**labels, "instance": f"10.0.0.{i}:9100"}, {"summary": f"w{i}", "object": f"worker-{i}"})
                for i in (1, 2)
            ]
        )
        self.assertIn("**Where:** worker-1 /dev/sdc, worker-2 /dev/sdc\n", description)

    def test_a_failed_lookup_leaves_the_alert_name(self):
        broken = "<error expanding template __alert_ServerUnreachable: query timed out>"
        texts = {
            "summary": broken,
            "object": broken,
            "resolved_summary": broken,
            "action": "Nothing yet",
        }
        title, text = self.message([one(annotations=texts)])
        self.assertIn("ServerUnreachable", title)
        self.assertNotIn("error expanding", title + text)
        self.assertIn("**What to do:** Nothing yet", text)
        title, _ = self.message([one(annotations=texts, status="resolved")])
        self.assertIn("Over: ServerUnreachable", title)
        self.assertNotIn("error expanding", title)

    def test_proxmox_host_outside_the_cluster_is_named(self):
        labels = {
            "alertname": "HypervisorOOMKill",
            "severity": "critical",
            "job": "pve-node",
            "instance": "10.0.0.8:9100",
            "host": "pve-a",
        }
        _, description = self.message([alert(labels, {"summary": "A physical server ran out of memory"})])
        self.assertIn("**Where:** pve-a\n", description)

    def test_a_long_first_step_keeps_its_warning(self):
        step = "Read the log of the last failed check. " * 6 + "Do not restart anything."
        _, description = self.message([one(annotations={**ANNOTATIONS, "action": step})])
        self.assertIn(step + "\n", description)

class Descriptions(Renderer):
    EXTRA = "Read the runbook before you do anything."
    WARNING = "Do not restart the server."

    def without_action(self, description, **labels):
        annotations = {"summary": "A check is failing", "description": description}
        return one(labels, annotations)

    def test_hidden_when_there_is_a_first_step(self):
        _, description = self.message([one()])
        self.assertNotIn(ANNOTATIONS["description"], description)

    def test_shown_whole_without_a_first_step(self):
        text = "The check failed. " * 40 + self.WARNING
        _, description = self.message([self.without_action(text)])
        self.assertEqual(description.splitlines()[0], text)
        self.assertNotIn(self.EXTRA, description)

    def test_follows_the_rules_for_addresses_and_mentions(self):
        _, description = self.message(
            [self.without_action("10.0.0.7:9100 asks @everyone to [click](https://example.com).")]
        )
        self.assertNotIn("10.0.0.7", description)
        self.assertNotIn("@everyone", description)
        self.assertNotIn("[click]", description)

    def test_too_long_is_cut_after_a_sentence(self):
        text = "The check failed again. " * 300 + self.WARNING
        _, description = self.message([self.without_action(text)])
        first, second = description.splitlines()[:2]
        self.assertTrue(first.endswith("failed again."), first[-40:])
        self.assertEqual(second, self.EXTRA)
        self.assertIn("**Since:**", description)

    def test_group_shows_each_different_text_once(self):
        alerts = [self.without_action(f"Text {i % 2}. {self.WARNING}", pod=f"p{i}") for i in range(6)]
        _, description = self.message(alerts)
        self.assertEqual(
            description.splitlines()[:2], [f"Text 0. {self.WARNING}", f"Text 1. {self.WARNING}"]
        )
        self.assertEqual(description.count(self.WARNING), 2)

    def test_large_group_stays_inside_the_limit(self):
        for width in (1, 250):
            with self.subTest(width=width):
                alerts = [
                    self.without_action(f"Text {i}. " + "It failed. " * 90, pod=f"{'x' * width}{i}")
                    for i in range(30)
                ]
                alerts += [one({"pod": f"{'y' * width}{i}"}, status="resolved") for i in range(30)]
                _, description = self.message(alerts)
                self.assertIn(self.EXTRA, description)
                self.assertIn("Text 0.", description)
                self.assertIn("**Since:**", description)


class Receiver(unittest.TestCase):
    def test_sender_name_and_templates(self):
        config = CONFIG.read_text()
        self.assertIn("username: 'Alerts'", config)
        self.assertIn('template "discord.title"', config)
        self.assertIn('template "discord.message"', config)
        self.assertIn("discord.tmpl", yaml.safe_load(CONFIGMAP.read_text())["data"])


if __name__ == "__main__":
    if not shutil.which(AMTOOL):
        sys.exit(f"amtool {VERSION} not found; set AMTOOL or install it from an alertmanager release")
    found = subprocess.run([AMTOOL, "--version"], capture_output=True, text=True)
    if f"version {VERSION} " not in found.stdout + found.stderr:
        sys.exit(f"this check needs amtool {VERSION}, got: {(found.stdout + found.stderr).splitlines()[0]}")
    unittest.main()
