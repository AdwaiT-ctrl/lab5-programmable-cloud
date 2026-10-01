#!/usr/bin/env python3

import os
import subprocess
import time

import google.auth
from googleapiclient import discovery


# The assignment's requested zone is tried first.  Compute capacity can be
# temporarily exhausted in a zone, so the program can fall back to another
# zone in the same region when GCP reports RESOURCE_POOL_EXHAUSTED.
ZONE = os.environ.get("GCP_ZONE", "us-west1-b")
FALLBACK_ZONES = ["us-west1-a", "us-west1-c"]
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
    import time
    max_retries = 60
    for attempt in range(max_retries):
        try:
            if zone:
                result = compute.zoneOperations().get(
                    project=project, zone=zone, operation=operation["name"]
                ).execute()
            else:
                result = compute.globalOperations().get(
                    project=project, operation=operation["name"]
                ).execute()
           
            if result.get("status") == "DONE":
                if "error" in result:
                    raise RuntimeError(f"Operation failed: {result['error']}")
                return result
           
            time.sleep(2)
        except Exception as e:
            if attempt < max_retries - 1 and "404" not in str(e):
                continue
            raise
   
    raise RuntimeError(f"Timeout waiting for operation {operation['name']}")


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

    # Apply the tag required by the allow-5000 firewall rule.
    instance = compute.instances().get(
        project=project, zone=zone, instance=instance_name
    ).execute()
    fingerprint = instance.get("tags", {}).get("fingerprint")
    tag_operation = compute.instances().setTags(
        project=project,
        zone=zone,
        instance=instance_name,
        body={"items": [TAG], "fingerprint": fingerprint},
    ).execute()
    wait_for_operation(compute, project, tag_operation, zone=zone)
    return instance_name


def create_instance_with_fallback(compute, project, instance_name, machine_type):
    """Create the VM, retrying another same-region zone on capacity errors."""
    zones = [ZONE] + [candidate for candidate in FALLBACK_ZONES if candidate != ZONE]
    last_error = None

    for zone in zones:
        try:
            print(f"Creating {instance_name} in {zone} ({machine_type})...")
            create_instance(compute, project, zone, instance_name, machine_type)
            return zone
        except RuntimeError as error:
            last_error = error
            message = str(error)
            capacity_error = (
                "ZONE_RESOURCE_POOL_EXHAUSTED" in message
                or "resource availability" in message.lower()
            )
            if not capacity_error:
                raise
            print(f"{zone} has no available capacity; trying another zone.")

    raise RuntimeError(
        f"Could not create {instance_name}: no capacity in attempted zones "
        f"{', '.join(zones)}. Last error: {last_error}"
    )


def get_external_ip(compute, project, zone, instance_name):
    max_retries = 20
    for attempt in range(max_retries):
        try:
            instance = compute.instances().get(project=project, zone=zone, instance=instance_name).execute()
            network_interfaces = instance.get("networkInterfaces", [])
            for interface in network_interfaces:
                for access_config in interface.get("accessConfigs", []):
                    if access_config.get("natIP"):
                        return access_config["natIP"]
            print(f"Waiting for external IP... (attempt {attempt + 1}/{max_retries})")
        except Exception as e:
            if attempt < max_retries - 1:
                print(f"Waiting for VM to be queryable... (attempt {attempt + 1}/{max_retries})")
                time.sleep(3)
                continue
            raise
    raise RuntimeError(f"No external IP found for instance {instance_name}")


def main():
    project = get_project_id()
    compute = discovery.build("compute", "v1", credentials=google.auth.default()[0])
    ensure_firewall_rule(compute, project)
    created_zone = create_instance_with_fallback(
        compute, project, INSTANCE_NAME, MACHINE_TYPE
    )
    ip_address = get_external_ip(compute, project, created_zone, INSTANCE_NAME)
    print(f"VM created successfully.")
    print(f"Visit: http://{ip_address}:5000")


if __name__ == "__main__":
    main()