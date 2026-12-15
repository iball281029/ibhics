# Legacy NFS disk transfers — vstore3.88 (review pending)

The VM action and the Virtual Storage multi-select submit durable background jobs.
Tasks displays VM/disk progress. The manager takes the existing backup/snapshot
VM lock and upgrade guard; the compute additionally rejects snapshots, backing
chains, domain/block jobs, linked clones, saved state and pending disk-source edits.
RF comes from the controller catalog. Capacity checks use rounded virtual sizes,
logical available capacity and distinct provider nodes with sufficient physical
free space. This check is conservative: every RF node must fit the whole VM.

Running disks use a complete libvirt blockCopy (REUSE_EXT + TRANSIENT_JOB,
without SHALLOW), then verified local majority quorum and RF distinct UpToDate
copies before pivot. Stopped disks use qemu-img convert into raw DRBD devices.
The persistent source and live ownership metadata are updated together with the
phase-2 cluster UUID/resource identity. Existing device target, bus, addresses,
serial and tuning survive. HA invalidates its old restart XML durably during a
transfer, keeps failed recovery blocked, and refreshes the resulting identity.

Journals live on the legacy shared mount at
`/mnt/ibhics/virtualstorage/.ibhics-migrations/<vm-uuid>.json`, mode 0600,
with a per-VM flock and fsync/atomic replacement. Resource IDs are saved before
allocation. Retrying an interrupted transfer compensates any pivoted disks back
to NFS, deletes only verified unreferenced owned resources, and starts a fresh
copy. It does not continue a partially copied byte range. Both active and
persistent sources are reconciled; ambiguous abort/pivot/XML failures retain
resources and a recovery journal instead of deleting a potentially active disk.

After all disks commit, original NFS files are renamed `.migrated-<timestamp>`.
Rollback copies current DRBD data back into the original file (live when running),
restores the old metadata, then removes the unused resource. The retained file
is enlarged to the rounded DRBD capacity before reuse. Manual cleanup disables
rollback durably before unlinking; interrupted cleanup is retryable. The existing
manager scheduler queues cleanup after seven days and retries incomplete cleanup.
Cleanup verifies both live and persistent distributed identity and RF/quorum.
The legacy mount must remain attached on all computes until retention completes.

Review boundaries:
- No real compute, LINSTOR, DRBD, NFS or libvirt integration was exercised here.
- Check libvirt blockCopy to raw DRBD, AppArmor device/file access, domain XML
  persistence, replica telemetry and NFS locking/fsync in an isolated lab.
- Recovery may require retry after quorum/abort becomes verifiable; HA stays
  blocked for that VM while the journal is uncertain. If the VM stops during an
  ambiguously acknowledged live pivot, both copies remain for manual inspection;
  recovery does not guess which file contains the latest guest writes.
- A bulk job is sequential; completed VMs remain moved if a later VM fails.
- Seven-day cleanup requires the manager scheduler to run. It blocks if the VM,
  quorum, replication or source identity cannot be verified.
- Direct agent/root operations outside manager locks can still race with transfers;
  planned maintenance must keep independent migration/edit tooling idle.

The manager sends distributed disk configuration through authenticated compute
agent endpoints on status and after storage onboarding. Agents bind the config to
their own node and atomically replace `/etc/ibhics/distributed-disks.json` with mode
0600. Failed deliveries appear in `config_errors` and retry on the next status.
Agent-only computes can also discover controller membership from
`IBHICS_SHARED_STATE/state/cluster.json`, or the default NFS manager state at
`/mnt/ibhics/virtualstorage/.ibhics-manager/state/cluster.json`.

The existing phase-3 commit may be amended locally. No push, deploy or connection
to real machines is authorized by this work.
