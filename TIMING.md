# VM creation timing measurements

This file records the elapsed time required to create three VM instances from the snapshot-based custom image.

Run the script in a Google Cloud-enabled environment to populate the actual timings below.

| Instance | Elapsed seconds |
| --- | ---: |
| vm1-clone-1 | pending |
| vm1-clone-2 | pending |
| vm1-clone-3 | pending |

The expected workflow is:

1. Create a snapshot from the boot disk of the original VM.
2. Create a custom image from that snapshot.
3. Launch three new VM instances from the image.
4. Measure `instances.insert()` duration for each one.
