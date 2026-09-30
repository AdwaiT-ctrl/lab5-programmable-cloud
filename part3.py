#!/usr/bin/env python3

import os
import subprocess

import google.auth
from googleapiclient import discovery


ZONE = "us-west1-b"
VM1_NAME = os.environ.get("GCP_VM1_NAME", "vm1-launcher")
VM2_NAME = os.environ.get("GCP_VM2_NAME", "vm2-flask")


def get_project_id():
    project = os.environ.get("GOOGLE_CLOUD_PROJECT")
    if project:
        return project
    try:
        project = subprocess.check_output(
            ["gcloud", "config", "list", "--format=value(core.project)"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        if project:
            return project
    except Exception:
        pass
    raise RuntimeError(
        "GOOGLE_CLOUD_PROJECT is not set and gcloud has no active project. "
        "Configure one with 'gcloud config set project <project-id>' or set the environment variable."
    )


def wait_for_operation(compute, project, operation, zone=None):
    if zone:
        compute.zoneOperations().wait(
            project=project, zone=zone, operation=operation["name"]
        ).execute()
        return
    compute.globalOperations().wait(
        project=project, operation=operation["name"]
    ).execute()


def ensure_firewall_rule(compute, project):
    firewall_name = "allow-5000"
    result = compute.firewalls().list(project=project).execute()
    for item in result.get("items", []):
        if item.get("name") == firewall_name:
            return

    firewall_body = {
        "name": firewall_name,
        "network": f"projects/{project}/global/networks/default",
        "targetTags": ["allow-5000"],
        "sourceRanges": ["0.0.0.0/0"],
        "allowed": [{"IPProtocol": "tcp", "ports": ["5000"]}],
    }
    operation = compute.firewalls().insert(project=project, body=firewall_body).execute()
    wait_for_operation(compute, project, operation)


def vm2_startup_script():
    return """#!/bin/bash
set -eux
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y python3 python3-pip git
if [ ! -d /tmp/flask-tutorial ]; then
  git clone https://github.com/cu-csci-4253-datacenter/flask-tutorial /tmp/flask-tutorial
fi
cd /tmp/flask-tutorial
python3 setup.py install
pip3 install -e .
export FLASK_APP=flaskr
flask init-db || true
nohup flask run -h 0.0.0.0 >/tmp/flask.log 2>&1 &
"""


def vm1_startup_script():
    return """#!/bin/bash
set -eux
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y python3 python3-pip git curl
mkdir -p /srv
cd /srv
curl -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/attributes/project -o project.txt
curl -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/attributes/vm2-startup-script -o vm2-startup-script.sh
curl -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/attributes/service-credentials -o service-credentials.json
pip3 install --upgrade google-api-python-client google-auth-httplib2 google-auth-oauthlib
cat > launch_vm2.py <<'PY'
import os
import time
from pathlib import Path

from google.oauth2 import service_account
from googleapiclient import discovery

project = Path('/srv/project.txt').read_text().strip()
with open('/srv/vm2-startup-script.sh', 'r', encoding='utf-8') as fh:
    vm2_script = fh.read()

credentials = service_account.Credentials.from_service_account_file('/srv/service-credentials.json')
compute = discovery.build('compute', 'v1', credentials=credentials)

body = {
    'name': 'vm2-flask',
    'machineType': 'zones/us-west1-b/machineTypes/e2-medium',
    'disks': [{
        'boot': True,
        'autoDelete': True,
        'initializeParams': {'sourceImage': 'projects/ubuntu-os-cloud/global/images/family/ubuntu-2204-lts'}
    }],
    'networkInterfaces': [{
        'network': f'projects/{project}/global/networks/default',
        'accessConfigs': [{'name': 'External NAT', 'type': 'ONE_TO_ONE_NAT'}]
    }],
    'metadata': {'items': [{'key': 'startup-script', 'value': vm2_script}]},
    'tags': {'items': ['allow-5000']},
}

op = compute.instances().insert(project=project, zone='us-west1-b', body=body).execute()
while True:
    state = compute.zoneOperations().get(project=project, zone='us-west1-b', operation=op['name']).execute()
    if state['status'] in ('DONE', 'ERROR'):
        break
    time.sleep(5)

if state['status'] == 'ERROR':
    raise RuntimeError(state)

print('VM2 launched successfully')
PY
python3 /srv/launch_vm2.py
"""


def create_vm1(project, credentials):
    compute = discovery.build("compute", "v1", credentials=credentials)
    ensure_firewall_rule(compute, project)

    service_credentials_path = os.path.join(os.getcwd(), "service-credentials.json")
    if not os.path.exists(service_credentials_path):
        raise FileNotFoundError(
            "service-credentials.json is missing. Create it from the Google Cloud Console service account JSON key "
            "and keep it in the same directory as this script."
        )

    metadata_items = [
        {"key": "startup-script", "value": vm1_startup_script()},
        {"key": "project", "value": project},
        {"key": "vm2-startup-script", "value": vm2_startup_script()},
        {"key": "service-credentials", "value": open(service_credentials_path, "r", encoding="utf-8").read()},
    ]

    body = {
        "name": VM1_NAME,
        "machineType": f"zones/{ZONE}/machineTypes/e2-medium",
        "disks": [{
            "boot": True,
            "autoDelete": True,
            "initializeParams": {"sourceImage": "projects/ubuntu-os-cloud/global/images/family/ubuntu-2204-lts"},
        }],
        "networkInterfaces": [{
            "network": f"projects/{project}/global/networks/default",
            "accessConfigs": [{"name": "External NAT", "type": "ONE_TO_ONE_NAT"}],
        }],
        "tags": {"items": ["allow-5000"]},
        "metadata": {"items": metadata_items},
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