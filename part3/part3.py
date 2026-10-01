#!/usr/bin/env python3

import os
import subprocess
import time
from pathlib import Path

import google.auth
from googleapiclient import discovery


ZONE = os.environ.get("GCP_ZONE", "us-west1-c")
VM1_NAME = os.environ.get("GCP_VM1_NAME", "vm1-launcher")
VM2_NAME = os.environ.get("GCP_VM2_NAME", "vm2-flask")
MACHINE_TYPE = os.environ.get("GCP_MACHINE_TYPE", "e2-micro")
FIREWALL_NAME = "allow-5000"
TAG = "allow-5000"


def get_project_id():
    project = os.environ.get("GOOGLE_CLOUD_PROJECT")
    if project:
        return project
    project = subprocess.check_output(
        ["gcloud", "config", "get-value", "project"],
        text=True,
        stderr=subprocess.DEVNULL,
    ).strip()
    if project and project != "(unset)":
        return project
    raise RuntimeError("Set GOOGLE_CLOUD_PROJECT or configure a gcloud project.")


def wait_for_operation(compute, project, operation, zone=None):
    for attempt in range(120):
        if zone:
            result = compute.zoneOperations().get(
                project=project, zone=zone, operation=operation["name"]
            ).execute()
        else:
            result = compute.globalOperations().get(
                project=project, operation=operation["name"]
            ).execute()

        if result.get("status") == "DONE":
            if result.get("error"):
                raise RuntimeError(f"Operation failed: {result['error']}")
            return result
        time.sleep(5)
    raise TimeoutError(f"Timed out waiting for operation {operation['name']}")


def ensure_firewall_rule(compute, project):
    rules = compute.firewalls().list(project=project).execute().get("items", [])
    if any(rule.get("name") == FIREWALL_NAME for rule in rules):
        return
    body = {
        "name": FIREWALL_NAME,
        "network": f"projects/{project}/global/networks/default",
        "targetTags": [TAG],
        "sourceRanges": ["0.0.0.0/0"],
        "allowed": [{"IPProtocol": "tcp", "ports": ["5000"]}],
    }
    operation = compute.firewalls().insert(project=project, body=body).execute()
    wait_for_operation(compute, project, operation)


def vm2_startup_script():
    return """#!/bin/bash
set -eux
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y python3 python3-pip git
git clone https://github.com/cu-csci-4253-datacenter/flask-tutorial /tmp/flask-tutorial || true
cd /tmp/flask-tutorial
python3 setup.py install
pip3 install -e .
export FLASK_APP=flaskr
flask init-db || true
nohup flask run -h 0.0.0.0 >/tmp/flask.log 2>&1 &
"""


def vm1_startup_script():
    # VM1 receives the VM2 program and credentials through instance metadata.
    return f"""#!/bin/bash
set -eux
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y python3 python3-pip git curl
mkdir -p /srv
curl -fsS -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/attributes/project -o /srv/project.txt
curl -fsS -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/attributes/vm2-startup-script -o /srv/vm2-startup-script.sh
curl -fsS -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/attributes/service-credentials -o /srv/service-credentials.json
pip3 install --upgrade google-api-python-client google-auth-httplib2 google-auth-oauthlib
cat > /srv/launch_vm2.py <<'PY'
import time
from pathlib import Path
from google.oauth2 import service_account
from googleapiclient import discovery

project = Path('/srv/project.txt').read_text().strip()
vm2_script = Path('/srv/vm2-startup-script.sh').read_text()
credentials = service_account.Credentials.from_service_account_file('/srv/service-credentials.json')
compute = discovery.build('compute', 'v1', credentials=credentials)
zone = {ZONE!r}
body = {{
    'name': {VM2_NAME!r},
    'machineType': f'zones/{{zone}}/machineTypes/{MACHINE_TYPE}',
    'disks': [{{'boot': True, 'autoDelete': True, 'initializeParams': {{
        'sourceImage': 'projects/ubuntu-os-cloud/global/images/family/ubuntu-2204-lts'}}}}],
    'networkInterfaces': [{{'network': f'projects/{{project}}/global/networks/default',
        'accessConfigs': [{{'name': 'External NAT', 'type': 'ONE_TO_ONE_NAT'}}]}}],
    'metadata': {{'items': [{{'key': 'startup-script', 'value': vm2_script}}]}},
    'tags': {{'items': [{TAG!r}]}},
}}
op = compute.instances().insert(project=project, zone=zone, body=body).execute()
while True:
    state = compute.zoneOperations().get(project=project, zone=zone, operation=op['name']).execute()
    if state.get('status') == 'DONE':
        if state.get('error'):
            raise RuntimeError(state['error'])
        break
    time.sleep(5)
print('VM2 launched successfully')
PY
python3 /srv/launch_vm2.py
"""


def create_vm1(project, credentials):
    compute = discovery.build("compute", "v1", credentials=credentials)
    ensure_firewall_rule(compute, project)

    key_path = Path(__file__).with_name("service-credentials.json")
    if not key_path.is_file():
        raise FileNotFoundError(f"Missing credentials file: {key_path}")

    metadata = [
        {"key": "startup-script", "value": vm1_startup_script()},
        {"key": "project", "value": project},
        {"key": "vm2-startup-script", "value": vm2_startup_script()},
        {"key": "service-credentials", "value": key_path.read_text()},
    ]
    body = {
        "name": VM1_NAME,
        "machineType": f"zones/{ZONE}/machineTypes/{MACHINE_TYPE}",
        "disks": [{
            "boot": True,
            "autoDelete": True,
            "initializeParams": {
                "sourceImage": "projects/ubuntu-os-cloud/global/images/family/ubuntu-2204-lts"
            },
        }],
        "networkInterfaces": [{
            "network": f"projects/{project}/global/networks/default",
            "accessConfigs": [{"name": "External NAT", "type": "ONE_TO_ONE_NAT"}],
        }],
        "tags": {"items": [TAG]},
        "metadata": {"items": metadata},
    }
    operation = compute.instances().insert(project=project, zone=ZONE, body=body).execute()
    wait_for_operation(compute, project, operation, zone=ZONE)
    print(f"Created launcher VM: {VM1_NAME}")


def main():
    project = get_project_id()
    credentials, _ = google.auth.default()
    create_vm1(project, credentials)


if __name__ == "__main__":
    main()