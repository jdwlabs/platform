"""Renders made-up alert groups with amtool, using the template in the ConfigMap."""

import datetime
import json
import pathlib
import subprocess
import tempfile

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
CONFIGMAP = (
    ROOT
    / "tenants/platform/services/kube-prometheus-stack/postInstall/alertmanager-templates-configmap.yaml"
)
START = datetime.datetime(2027, 1, 1, 1, 34, tzinfo=datetime.timezone.utc)


def stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def alert(labels, annotations, status="firing", after=0, lasted=660):
    start = START + datetime.timedelta(seconds=after)
    end = start + datetime.timedelta(seconds=lasted) if status == "resolved" else None
    return {
        "status": status,
        "labels": labels,
        "annotations": annotations,
        "startsAt": stamp(start),
        "endsAt": stamp(end) if end else "0001-01-01T00:00:00Z",
        "generatorURL": "http://prometheus.monitoring:9090/graph",
        "fingerprint": "0",
    }


def data(alerts):
    def common(key):
        pairs = set(alerts[0][key].items())
        for item in alerts[1:]:
            pairs &= set(item[key].items())
        return dict(pairs)

    firing = any(a["status"] == "firing" for a in alerts)
    return {
        "receiver": "discord",
        "status": "firing" if firing else "resolved",
        "alerts": alerts,
        "groupLabels": {},
        "commonLabels": common("labels"),
        "commonAnnotations": common("annotations"),
        "externalURL": "http://alertmanager.monitoring:9093",
    }


def render(template_text, alerts, amtool="amtool"):
    """Returns (title, description) as Alertmanager would build them."""
    with tempfile.TemporaryDirectory() as work:
        work = pathlib.Path(work)
        (work / "t.tmpl").write_text(template_text)
        (work / "data.json").write_text(json.dumps(data(alerts)))
        parts = []
        for name in ("discord.title", "discord.message"):
            run = subprocess.run(
                [
                    amtool,
                    "template",
                    "render",
                    f"--template.glob={work / 't.tmpl'}",
                    f"--template.data={work / 'data.json'}",
                    f'--template.text={{{{ template "{name}" . }}}}',
                ],
                capture_output=True,
                text=True,
            )
            if run.returncode:
                raise RuntimeError(run.stderr + run.stdout)
            parts.append(run.stdout.removesuffix("\n"))
        return tuple(parts)


def current_template():
    return yaml.safe_load(CONFIGMAP.read_text())["data"]["discord.tmpl"]
