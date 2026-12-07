# Distributed VM disks (vstore3.81, experimental)

This change is for review and isolated laboratory testing. It does not migrate
existing NFS VMs. The new-VM checkbox is off by default. No deployment, real-node
validation or production approval is implied by the mocked tests.

## Configuration and selection

Each participating compute (including the manager) needs an operator-provisioned
`/etc/ibhics/distributed-disks.json`, for example:

```json
{
  "controller": "http://linstor-controller:3370",
  "cluster_id": "1b3a67a4-6670-43ea-9292-e88f2f8cffdd",
  "node": "registered-satellite-name"
}
```

Use one unique UUID per LINSTOR controller cluster, identically configured on all
its computes. This identity is stored in resource ownership properties and domain
metadata; it is not automatically discovered from the controller DB. Changing the
UUID makes existing disks inaccessible through this provider. Controller
connectivity/authentication and satellite registration must already be configured.
The provider requires local `linstor`, `drbdsetup` and `udevadm` tools. This change
does not install or configure those prerequisites on running nodes.

Create a VM with `distributed_disks: true` or select **Distributed disks for new
VMs** in the wizard. Only its `virtualstorage` disks select LINSTOR. Other pools
keep their existing provider. The manager overrides the request RF with
`virtual-storage-runtime/scaleout.json`'s `replicas` (default 2). Calling an agent
directly is a trusted internal operation and must supply that RF explicitly.

The provider creates `ibhics-vmdisks-rf2` / `ibhics-vmdisks-rf3` placement groups
with pool `ibhv-virtualstorage`, avoiding races between different default RFs.
Existing groups must have matching ownership, storage pool and place count.
Each disk gets an immutable `ibvm-<uuid>` resource ID, raw block XML source
`/dev/drbd/by-res/<id>/0`, serial, and cluster/resource metadata. A compute with no
replica gets a diskless resource. A libvirt storage volume is never created for
these disks. Renaming a VM preserves its disk ID.

## Safety and lifecycle

Resource policy is explicit: protocol C, auto-promote yes, majority quorum,
on-no-quorum and on-no-data-accessible io-error, auto quorum io-error with an
automatic diskless tiebreaker, and single-primary by default. QEMU's existing
stop-on-disk-error policy remains in effect. Start/resume requires verified local
quorum, accessible UpToDate data, matching cluster ownership and no visible peer
primary. HA uses the same start guard after preparing the destination's device.
Unknown or unsafe status blocks restart rather than forcing promotion. RF2 needs
an eligible, reachable tiebreaker to remain available after one replica fails.

Migration prepares destination devices before invoking libvirt and treats the
cluster/resource disk identity as shared. The source temporarily enables
allow-two-primaries in a context manager and restores `no` on success, failure or
cancellation. Cleanup failure is surfaced explicitly and subsequent guarded starts
are blocked. After an ambiguous migration failure, inspect both domains and DRBD
roles before retrying. An abrupt manager/agent crash during the dual-primary
window still requires operator reconciliation; there is no durable migration
journal or controller HA in this phase. Do not enable this feature for production
until that failure mode and the laboratory cases below have been reviewed.

Resize grows the LINSTOR volume definition before notifying a running QEMU.
Shrink is rejected. Delete requires verified unused state on every resource
attachment; unknown/disconnected state fails closed. Detach removes only an unused
local diskless attachment, never a diskful replica. Successful migration retains
the source's unused diskless attachment; cleanup is conservative and explicit.
A failed or timed-out create reports its resource ID and retains uncertain
controller state for inspection. Inventory owned `ibvm-*` definitions before
retrying; this phase does not automatically reconcile orphan resources.

Snapshots, backups, cloning, disk moves and restoring into distributed disks are
blocked with **not supported yet**. Adding disks to an existing distributed VM is
also deferred. Existing legacy snapshots/backups and NFS disk creation retain
their original paths.

## Capacity

`virtualstorage` remains one datastore. The manager adds distributed logical
allocated size plus placement-bounded free capacity to the measured legacy pool.
LINSTOR free provider capacity already excludes legacy allocated extents, so the
legacy gateway is not counted twice. Replicated mount capacities are grouped once.
The selected RF comes from the catalog; changing RF affects new allocations and
the free-capacity estimate, not existing replica counts. Raw/theoretical phase-1
bounds remain separate from actual distributed allocatable space. If controller
telemetry/configuration is unavailable, no additional free capacity is advertised.
Thin-pool metadata exhaustion, backend overcommit and placement fragmentation
still require laboratory validation and monitoring.

## Required laboratory review before enabling beyond test VMs

- Verify installed LINSTOR CLI JSON keys, command syntax, ownership properties and
  generated DRBD configuration; mocked subprocess tests do not validate binaries.
- RF2/RF3 placement, compute-only diskless attach, resize and safe deletion.
- Running/stopped migration, cancellation, destination refusal, timeout and crash
  during dual-primary; inspect both roles and actual guest writes afterward.
- Loss of each replica, witness and controller; network partition, suspended/paused
  I/O, stale replicas and recovery. Confirm no simultaneous writable primaries.
- Compare NFS + distributed accounting against real thin-pool free extents for
  mixed RF2/RF3 allocations. Confirm legacy VM create/backup/migration unchanged.

The test command log and results for this worktree are recorded in
`storage-scaleout-phase2-report.md` after validation finishes.
