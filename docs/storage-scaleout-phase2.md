# Distributed VM disks (vstore3.85, review pending)

This branch presents one Virtual Storage pool across storage nodes. It does not
migrate existing VMs, change the gateway resource, change physical disk onboarding
or alter NFS exports. Completion of local tests is not deployment approval.

## Automatic discovery and authenticated commands

An operator-created distributed-disks.json is no longer required. On the controller,
the provider reads virtual-storage-runtime/created.json and scaleout.json. On other
computes it reads the existing cluster.json membership and obtains the controller's
created/scaleout view through authenticated GET /virtual-storage/manager-status.
The node must belong to the original data nodes or the satellite catalog. Command
line node names and the manager state-file option are honored. This relies on the
existing membership replication; stale or unavailable membership fails closed.

Cluster ownership uses spec.cluster_id when present, otherwise a deterministic
UUIDv5 of the immutable creation specification. All nodes therefore derive the
same identity without choosing an operator UUID. Do not edit the creation spec
or change this derivation after allocating disks. A pre-existing optional
/etc/ibhics/distributed-disks.json is still read first; arbitrary old ownership
UUIDs are not automatically adopted by the controller proxy. Review such files
and existing resource ownership before upgrading a phase-2 test installation.
Only loopback LINSTOR controller URLs are accepted.

Only the controller executes LINSTOR CLI commands, against 127.0.0.1:3370.
Other nodes send structured args and a machine-readable flag through the existing
X-Ibhics-Token authenticated agent API, POST /virtual-storage/linstor. No shell is
used. The endpoint requires local creation state, checks exact command shapes,
ibvm-<32 lowercase hex> IDs, fixed RF2/RF3 groups and storage pool, known storage
nodes, owner UUID and allowed policy values. It rejects gateway resource names,
node/storage-pool mutations, arbitrary properties, arbitrary options, and extra
arguments. Existing disk mutations also verify ownership. It does not expose
LINSTOR REST on the LAN or install the LINSTOR CLI on satellites.

Diskless attachment is requested through the controller too; udevadm settle and
drbdsetup status run locally on the compute hosting the VM. CLI completion does
not replace device readiness or quorum checks. The controller and each compute
must already have the existing LINSTOR/DRBD software appropriate to their roles.

## Selection and lifecycle

When the catalog has a satellite, omitted distributed_disks defaults to true for
new VMs. The wizard checks Use shared pool automatically. Explicit false retains
file disks. Only disks selecting virtualstorage use the distributed provider;
other pools retain their existing behavior. The manager uses the controller's
catalog RF (default RF2), including when the manager runs on another node.

New disks added to an existing VM follow the same rule. Disk edit requests can
use distributed: false to keep a file disk. The choice and catalog RF survive
agent transport. Existing disks keep their identities and sources. Uncertain VM
edits retain newly allocated distributed resources and report their IDs for
inspection rather than deleting potentially referenced storage.

Each disk uses an ibvm-<uuid> resource in an immutable ibhics-vmdisks-rf2 or rf3
group, with block source /dev/drbd/by-res/<id>/0 and ownership metadata. Resource
policy remains protocol C, majority quorum, io-error on lost quorum/data access,
auto-promote, an automatic diskless tiebreaker, and single-primary by default.
HA destination preparation and migration use the same provider on any data node.
A restart requires local quorum, accessible UpToDate data and no visible peer
Primary. Migration temporarily permits dual-primary and restores single-primary
on success or failure. An abrupt crash during this window still needs operator
reconciliation; this branch does not provide a durable migration journal.

Import/P2V/V2V remain on their existing file paths. Conversion, sparse output,
cleanup and cancellation have not been validated for raw DRBD targets. Backups,
snapshots, cloning, moves and restore into distributed disks remain unsupported.
These limitations must be reviewed before making the new default a release.

## One capacity figure

Logical total is storage_scaleout.capacity(provider thin totals after each
provider's replication reserve, selected RF). Each node is counted once; the
provider list must match the data-node catalog. NFS filesystem size and allocated
VM disk sizes are never added to this total. For three equal ~6.55 TiB thin pools
at RF2, the displayed total is approximately 9.8 TiB after reserves.

Used is one active NFS mount's measured allocation plus the logical allocated
sizes of owned distributed volumes. It is allocation accounting, not guest-used
filesystem telemetry. Available is max(0, total - used). Shared mount rows are
grouped once. Missing controller/provider/usage telemetry produces null / Unknown,
not an assumed zero or the old gateway capacity. Without scale-out or an explicit
distributed configuration the original pool path and filesystem figures remain.
RF changes govern new disks; existing resources are not re-replicated. Mixed RF,
fragmentation and thin metadata utilization still need real-node validation;
reported logical free space is not a guarantee that every individual placement
will fit. Controller command failures continue to block allocations safely.

## Laboratory smoke test for the reviewer (not executed by this worker)

1. Record the eight existing VMs, their disk sources, running states, NFS exports,
   gateway resource and current thin telemetry. Verify the controller REST listener
   remains on loopback and every compute has current cluster membership.
2. Open Virtual Storage on the active manager (.103). Check one total near 9.8 TiB,
   used = measured NFS usage + allocated ibvm volumes, and identical figures in
   Storage and the VM pool chooser. Check node3 has a virtualstorage pool choice
   through the existing storage-client attachment path.
3. Create a small disposable test VM selecting virtualstorage and leaving the
   shared-pool checkbox selected, on each of Node1, Node2 and Node3. Inspect XML
   block source/ownership, RF2 replicas, device readiness and guest write/read.
   Confirm satellites do not execute linstor and requests use controller agent auth.
4. Add a small disk to the disposable VM, confirm RF and ownership, restart it,
   then migrate it across all three computes while checking guest writes and
   restoration of single-primary policy. Exercise HA only in an isolated test
   after reviewing quorum/fencing, never by disrupting the eight running VMs.
5. Create a separate disposable VM with the checkbox cleared and confirm its disk
   stays in the existing NFS filesystem. Confirm existing VM XML is unchanged.
6. Test unauthorized/unsupported proxy calls are rejected; simulate controller
   unavailability in isolation and confirm unknown capacity and blocked allocation.
   Verify membership refresh after scale-out increases total without double counts.
7. Review controller failure/recovery, RF3, mixed RF, partition/stale replica,
   cleanup after timeout and interrupted dual-primary separately before release.

No lab commands, deploy, commit, push or data deletion were performed for this work.
