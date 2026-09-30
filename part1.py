#!/usr/bin/env python3

import os
import subprocess
import time

import google.auth
from googleapiclient import discovery


ZONE = "us-west1-b"
INSTANCE_NAME = os.environ.get("GCP_VM_NAME", "flask-app-vm")
MACHINE_TYPE = os.environ.get("GCP_MACHINE_TYPE", "e2-medium")
FIREWALL_NAME = "allow-5000"
TAG = "allow-5000"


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
        return compute.zoneOperations().wait(
            project=project, zone=zone, operation=operation["name"]
        ).execute()
    return compute.globalOperations().wait(
        project=project, operation=operation["name"]
    ).execute()


def ensure_firewall_rule(compute, project):
    result = compute.firewalls().list(project=project).execute()
    items = result.get("items", [])
    for item in items:
        if item.get("name") == FIREWALL_NAME:
            return item

    firewall_body = {
        "name": FIREWALL_NAME,
        "network": f"projects/{project}/global/networks/default",
        "targetTags": [TAG],
        "sourceRanges": ["0.0.0.0/0"],
        "allowed": [{"IPProtocol": "tcp", "ports": ["5000"]}],
    }
    operation = compute.firewalls().insert(project=project, body=firewall_body).execute()
    wait_for_operation(compute, project, operation)
    return firewall_body


def startup_script():
    return """#!/bin/bash
set -eux
export DEBIAN_FRONTEND=noninteractive

if ! command -v git >/dev/null 2>&1; then
  apt-get update
  apt-get install -y python3 python3-pip git
fi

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


def create_instance(compute, project, zone, instance_name, machine_type):
    image_family = "projects/ubuntu-os-cloud/global/images/family/ubuntu-2204-lts"
    body = {
        "name": instance_name,
        "machineType": f"zones/{zone}/machineTypes/{machine_type}",
        "disks": [
            {
                "boot": True,
                "autoDelete": True,
                "initializeParams": {"sourceImage": image_family},
            }
        ],
        "networkInterfaces": [
            {
                "network": f"projects/{project}/global/networks/default",
                "accessConfigs": [{"name": "External NAT", "type": "ONE_TO_ONE_NAT"}],
            }
        ],
        "metadata": {
            "items": [{"key": "startup-script", "value": startup_script()}]
        },
        "tags": {"items": [TAG]},
        "serviceAccounts": [
            {
                "email": "default",
                "scopes": ["https://www.googleapis.com/auth/devstorage.read_only",
                           "https://www.googleapis.com/auth/logging.write",
                           "https://www.googleapis.com/auth/monitoring.write",
                           "https://www.googleapis.com/auth/cloud-platform"],
            }
        ],
    }

    operation = compute.instances().insert(project=project, zone=zone, body=body).execute()
    wait_for_operation(compute, project, operation, zone=zone)
    compute.instances().setTags(
        project=project,
        zone=zone,
        instance=instance_name,
        body={"items": [TAG]},
    ).execute()
    return instance_name


def get_external_ip(compute, project, zone, instance_name):
    instance = compute.instances().get(project=project, zone=zone, instance=instance_name).execute()
    network_interfaces = instance.get("networkInterfaces", [])
    for interface in network_interfaces:
        for access_config in interface.get("accessConfigs", []):
            if access_config.get("natIP"):
                return access_config["natIP"]
    raise RuntimeError(f"No external IP found for instance {instance_name}")


def main():
    project = get_project_id()
    compute = discovery.build("compute", "v1", credentials=google.auth.default()[0])
    ensure_firewall_rule(compute, project)
    create_instance(compute, project, ZONE, INSTANCE_NAME, MACHINE_TYPE)
    ip_address = get_external_ip(compute, project, ZONE, INSTANCE_NAME)
    print(f"VM created successfully.")
    print(f"Visit: http://{ip_address}:5000")


if __name__ == "__main__":
    main()