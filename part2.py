#!/usr/bin/env python3

import argparse
import os
import subprocess
import time
from pathlib import Path
from pprint import pprint

import google.auth
from googleapiclient import discovery


ZONE = "us-west1-b"
INSTANCE_NAME = os.environ.get("GCP_VM_NAME", "flask-app-vm")
IMAGE_NAME = f"base-image-{INSTANCE_NAME}"
SNAPSHOT_NAME = f"base-snapshot-{INSTANCE_NAME}"
TAG = "allow-5000"
TIMING_PATH = Path(__file__).with_name("TIMING.md")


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
    """Poll an operation until it finishes, avoiding one long HTTP wait."""
    max_attempts = 120
    for attempt in range(max_attempts):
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
                if result.get("error"):
                    raise RuntimeError(f"Operation failed: {result['error']}")
                return result

            print(f"Waiting for operation... ({attempt + 1}/{max_attempts})")
            time.sleep(5)
        except TimeoutError:
            print("Operation status request timed out; retrying...")
            time.sleep(2)

    raise TimeoutError(f"Timed out waiting for operation {operation['name']}")


def ensure_instance_exists(compute, project, zone, instance_name):
    try:
        compute.instances().get(project=project, zone=zone, instance=instance_name).execute()
        return True
    except Exception:
        return False


def list_instances(compute, project, zone):
    result = compute.instances().list(project=project, zone=zone).execute()
    return result['items'] if 'items' in result else None


def get_instance_disk(compute, project, zone, instance_name):
    instance = compute.instances().get(project=project, zone=zone, instance=instance_name).execute()
    for disk in instance.get("disks", []):
        if disk.get("boot"):
            return disk
    raise RuntimeError(f"No boot disk found for instance {instance_name}")


def create_snapshot_for_instance(compute, project, zone, instance_name):
    snapshot_name = SNAPSHOT_NAME
    result = compute.snapshots().list(project=project).execute()
    for item in result.get("items", []):
        if item.get("name") == snapshot_name:
            print(f"Snapshot {snapshot_name} already exists.")
            return item

    boot_disk = get_instance_disk(compute, project, zone, instance_name)
    operation = compute.disks().createSnapshot(
        project=project,
        zone=zone,
        disk=boot_disk["source"].split("/")[-1],
        body={"name": snapshot_name},
    ).execute()
    wait_for_operation(compute, project, operation, zone=zone)
    print(f"Created snapshot {snapshot_name}")
    return compute.snapshots().get(project=project, snapshot=snapshot_name).execute()


def create_image_from_snapshot(compute, project, snapshot):
    source_snapshot = snapshot["selfLink"]
    result = compute.images().list(project=project).execute()
    for item in result.get("items", []):
        if item.get("name") == IMAGE_NAME:
            print(f"Image {IMAGE_NAME} already exists; waiting until it is READY.")
            for attempt in range(120):
                image = compute.images().get(
                    project=project, image=IMAGE_NAME
                ).execute()
                status = image.get("status")
                if status == "READY":
                    return image
                if status == "FAILED":
                    raise RuntimeError(f"Image {IMAGE_NAME} failed to build: {image}")
                print(f"Image status: {status}; waiting... ({attempt + 1}/120)")
                time.sleep(5)
            raise TimeoutError(f"Timed out waiting for image {IMAGE_NAME} to become READY")

    body = {
        "name": IMAGE_NAME,
        "sourceSnapshot": source_snapshot,
        "description": f"Custom image created from {SNAPSHOT_NAME}",
    }
    operation = compute.images().insert(project=project, body=body).execute()
    wait_for_operation(compute, project, operation)
    return compute.images().get(project=project, image=IMAGE_NAME).execute()


def create_instance_from_image(compute, project, zone, instance_name, image_link):
    body = {
        "name": instance_name,
        "machineType": f"zones/{zone}/machineTypes/e2-micro",
        "disks": [
            {
                "boot": True,
                "autoDelete": True,
                "initializeParams": {"sourceImage": image_link},
            }
        ],
        "networkInterfaces": [
            {
                "network": f"projects/{project}/global/networks/default",
                "accessConfigs": [{"name": "External NAT", "type": "ONE_TO_ONE_NAT"}],
            }
        ],
        "tags": {"items": [TAG]},
    }
    operation = compute.instances().insert(project=project, zone=zone, body=body).execute()
    wait_for_operation(compute, project, operation, zone=zone)
    return instance_name


def write_timing_file(entries):
    lines = [
        "# VM creation timing measurements",
        "",
        "These timings were captured by measuring the elapsed time of each `instances.insert()` call.",
        "",
        "| Instance | Elapsed seconds |",
        "| --- | ---: |",
    ]
    for name, elapsed in entries:
        lines.append(f"| {name} | {elapsed:.2f} |")
    TIMING_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Timing results written to {TIMING_PATH}")


def main():
    project = get_project_id()
    credentials, _ = google.auth.default()
    compute = discovery.build("compute", "v1", credentials=credentials)

    if not ensure_instance_exists(compute, project, ZONE, INSTANCE_NAME):
        raise RuntimeError(f"Instance {INSTANCE_NAME} does not exist. Create it with part1.py first.")

    snapshot = create_snapshot_for_instance(compute, project, ZONE, INSTANCE_NAME)
    image = create_image_from_snapshot(compute, project, snapshot)

    timing_entries = []
    for index in range(1, 4):
        name = f"{INSTANCE_NAME}-clone-{index}"
        start = time.perf_counter()
        create_instance_from_image(compute, project, ZONE, name, image["selfLink"])
        elapsed = time.perf_counter() - start
        timing_entries.append((name, elapsed))
        print(f"Created {name} in {elapsed:.2f} seconds.")

    write_timing_file(timing_entries)


if __name__ == "__main__":
    main()