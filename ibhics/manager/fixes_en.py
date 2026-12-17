# ruff: noqa: E501
"""English text for the error help catalog: the Web UI is English, so the card is too.

Thai stays in fixes.py and travels as help["th"] for น้อง ib. Keys are Rule codes and
the http_<status>/unknown fallbacks; a test keeps both catalogs in step."""

EN = {
    "migration_certificate_missing": (
        "Live migration certificates are not ready",
        "A node lacks certificates or the original CA node is unreachable",
        (
            "Start the original CA node and check agent connectivity",
            "Press Fix it to issue certificates for the named node, then wait for management services to return",
            "If different CAs are found, ask an administrator to restore the original CA; do not create a replacement",
        ),
    ),
    "ai_unavailable": (
        "Nong ib cannot answer yet",
        "The AI service failed; check the latest cause in assistant status or Alerts",
        (
            "For timeouts or connection failures, check DNS, network and TLS, then retry",
            "For expired authentication, contact your vendor to renew access",
            "For a missing executable or persistent empty answers, contact Support with the time and log reason",
        ),
    ),
    "ai_quota": (
        "Nong ib's GPT account allowance has run out",
        "The GPT account linked to the assistant license has exhausted its plan allowance",
        (
            "Wait for the GPT account allowance to reset according to its plan, then try again",
            "If it persists, contact your vendor for a license using another account",
        ),
    ),
    "ldap_connection": (
        "Can't reach the directory",
        "The LDAP server may be down or TLS failed",
        (
            "Check DNS, URL, port and firewall",
            "Check the CA and the certificate name; sign in with the local admin to open Settings > Sign-in",
        ),
    ),
    "ldap_certificate": (
        "LDAP certificate check failed",
        "The CA or server name does not match the certificate",
        ("Upload a trusted CA PEM", "Check the node clock and the certificate's validity"),
    ),
    "ldap_service_bind": (
        "Directory service account can't bind",
        "The bind DN or service password is wrong",
        (
            "Check the bind DN and update the password in Settings > Sign-in",
            "Check the service account in the directory",
        ),
    ),
    "identity_group": (
        "This account has no allowed role",
        "No group or claim is mapped to a role",
        (
            "Ask an admin to check group → role in Settings > Sign-in",
            "Check nested groups or the role claim, then sign in again",
        ),
    ),
    "sso_state": (
        "SSO request mismatched or expired",
        "State or nonce doesn't match the browser that started sign-in",
        (
            "Start sign-in again from the same browser",
            "Check HTTPS and the redirect URI at the identity provider",
        ),
    ),
    "sso_clock": (
        "Check the node clock for SSO",
        "The token time is outside the accepted window",
        (
            "Check NTP and UTC time on the node and the identity provider",
            "Fix the time, then sign in again",
        ),
    ),
    "samba_missing": (
        "This node has no Samba for File shares",
        "Every node that may hold Virtual Storage needs Samba",
        ("On that node run: apt install samba", "Return to Storage > File shares and try again"),
    ),
    "share_cluster_local": (
        "In a cluster, file shares live on Virtual Storage",
        "A pool on one node would disappear with that node, so it is for single-node systems only",
        (
            "Choose Storage: Virtual Storage · cluster",
            "If it doesn't exist yet, create it in Storage > Virtual Storage first",
        ),
    ),
    "pci_passthrough": (
        "GPU / PCI device not available",
        "The device belongs to the host, is in use, or IOMMU isn't ready",
        (
            "Check GPU & PCI on the Node page and VM Hardware; never pass the console display or host devices to a VM",
            "To enable IOMMU: turn on VT-d/AMD-Vi in BIOS, add intel_iommu=on iommu=pt (AMD: amd_iommu=on) to /etc/default/grub, run update-grub and reboot in a maintenance window",
            "Live migration and Auto balance need the device removed first; HA needs a matching ready device and vGPU profile on another node",
        ),
    ),
    "maintenance": (
        "Node is in maintenance mode",
        "The node accepts no new work",
        ("Check that maintenance is finished", "Exit maintenance, then try again"),
    ),
    "memory": (
        "Not enough memory on the target",
        "Free RAM is less than the VM needs",
        (
            "Choose a node with more free RAM",
            "Consider less RAM for the VM, or turn on Auto balance in Suggest mode",
        ),
    ),
    "local_disk": (
        "Disk isn't on shared storage",
        "The target can't reach the same disk",
        (
            "Open the VM and use Migrate storage to Virtual Storage, which both nodes reach",
            "Check the target storage before migrating again",
        ),
    ),
    "backup_running": (
        "A backup is running",
        "This task uses the same disk as the backup",
        ("Open Tasks and wait for the backup to finish", "Try again after the backup succeeds"),
    ),
    "migration_running": (
        "A workload is being moved",
        "Tasks can't overlap during a move",
        (
            "Watch progress in Tasks",
            "Wait for it to finish; if it is stuck, read the log before Recover migration",
        ),
    ),
    "quorum": (
        "The cluster lacks quorum",
        "Changes are paused to prevent conflicting data",
        (
            "Open Cluster and check disconnected nodes and the witness",
            "Restore connections until a majority is back; never force quorum to skip the problem",
        ),
    ),
    "node_unavailable": (
        "No node is ready for this task",
        "Nodes may be disconnected or in maintenance",
        (
            "Check node status and network in Cluster",
            "Choose a healthy compute node that isn't in maintenance",
        ),
    ),
    "storage_full": (
        "Not enough storage space",
        "The target pool doesn't have enough free space",
        ("Check free space in Storage", "Choose a pool with enough space, or expand as planned"),
    ),
    "io_paused": (
        "VM paused: disk I/O failed",
        "Storage may be full or disconnected",
        (
            "Fix free space and the storage connection",
            "When storage is healthy, open the VM and use the Resume command offered",
        ),
    ),
    "snapshot_move": (
        "A snapshot blocks moving the disk",
        "A snapshot still references the original disk file",
        (
            "Open Data protection > Snapshots and review them",
            "Keep the restore points you need, handle the snapshots, then move again",
        ),
    ),
    "disk_lock": (
        "Disk is in use or locked",
        "Another process or task holds the lock",
        (
            "Check Tasks and the workload owner",
            "Wait for that task; never delete the lock or open the disk from two nodes",
        ),
    ),
    "source_auth": (
        "Source sign-in failed",
        "Source credentials are incomplete or not allowed",
        (
            "Check the account and permissions in Migrate > Sources",
            "Use Test connection before trying again",
        ),
    ),
    "source_unreachable": (
        "Can't reach the source",
        "The source service or network isn't ready",
        ("Check host, DNS, port and routing", "Open Migrate > Sources and use Test connection"),
    ),
    "backup_target": (
        "Backup repository unreachable",
        "The repository or mount isn't ready on the working node",
        (
            "Check the repository mount and network",
            "Open Data protection > Repositories and test the target",
        ),
    ),
    "conversion": (
        "Disk conversion failed",
        "The disk format or converter doesn't support the source data",
        (
            "Read the Import log to find the failing disk",
            "Try Compatible mode in Migrate and check free space before restarting",
        ),
    ),
    "twofa": (
        "Check two-factor authentication",
        "The code may have expired or 2FA isn't enrolled",
        (
            "Open Settings > My account and check 2FA",
            "Use the current code or an unused recovery code",
        ),
    ),
    "initial_password": (
        "Change the initial password",
        "The account hasn't finished security setup",
        ("Open Settings > My account", "Change the password and sign in again"),
    ),
    "permission": (
        "This account can't do that",
        "The action needs more permissions",
        (
            "Check which account you are using",
            "Ask an admin to grant the permission, or to do it for you",
        ),
    ),
    "license": (
        "License or subscription not ready",
        "The license may be expired, for another cluster, or not activated",
        (
            "Check the license and expiry in Settings",
            "Have an admin install a signed license for this cluster, or contact Support",
        ),
    ),
    "replication_busy": (
        "Another task holds the lock",
        "Replication or the repository is still working",
        (
            "Check Tasks and the running task's log",
            "Wait and retry; if a lock is stuck, an admin should check its owner",
        ),
    ),
    "upgrade_running": (
        "Wait for the upgrade to finish",
        "Replication is held off during an upgrade",
        (
            "Check the Application upgrade task",
            "Retry when it is done; don't stop or cancel the upgrade",
        ),
    ),
    "name_exists": (
        "That name is taken",
        "A resource with the same name exists",
        ("Check the existing item before creating another", "Choose a unique name and try again"),
    ),
    "network_used": (
        "Network still in use",
        "Resources still reference the VLAN or network",
        (
            "Check VMs and containers on this network",
            "Use an unused VLAN, or move its users before changing it",
        ),
    ),
    "container_missing": (
        "Container not found",
        "The list may be stale or the container moved",
        ("Refresh Containers", "Check the node and container name, then retry"),
    ),
    "pool_missing": (
        "No ready pool found",
        "The target node lacks the pool this task needs",
        (
            "Open Storage and check the pool name and status on the target",
            "Choose a pool that exists and that node can reach",
        ),
    ),
    "shared_home": (
        "Container shared storage not ready",
        "The node can't see the shared file system",
        (
            "Check the mount and NFSv4 in Storage",
            "Make every node see the same storage, then retry",
        ),
    ),
    "container_fenced": (
        "Container fenced during handover",
        "It isn't yet certain which node safely owns it",
        (
            "Check Tasks and both source and target",
            "An admin should use Recover migration; never start it on both sides",
        ),
    ),
    "temporary_stop": (
        "This task needs a temporary stop",
        "A running container must pause during this task",
        (
            "Pick a time when the service can stop",
            "Read the impact, then choose Allow a temporary stop",
        ),
    ),
    "replication_baseline": (
        "Replication needs a new baseline",
        "Disk data or layout changed from the baseline",
        (
            "Check the replication log and disk set",
            "An admin should review creating a new baseline first",
        ),
    ),
    "source_snapshot": (
        "Handle the source snapshot first",
        "Replication can't use the current snapshot set",
        (
            "Check ESXi snapshots and datastore space",
            "The source admin should plan a consolidate, then test again",
        ),
    ),
    "checksum": (
        "Transferred data failed the checksum",
        "Source data may have changed while being read",
        ("Check the log and the source's stability", "Start a new transfer from a stable source"),
    ),
    "secure_boot": (
        "Secure Boot settings don't fit",
        "Secure Boot needs supported firmware and chipset",
        (
            "Choose UEFI and Q35 in the VM settings",
            "Check that the guest OS supports it before saving",
        ),
    ),
    "cpu_topology": (
        "CPU count doesn't match the topology",
        "vCPUs must equal sockets × cores",
        ("Check sockets and cores", "Make the product equal the vCPUs, then save"),
    ),
    "disk_shrink": (
        "Disks can't shrink here",
        "Shrinking could lose data",
        (
            "Check the current disk size",
            "Choose the same or a larger size; to shrink, plan a data move first",
        ),
    ),
    "invalid_vlan": (
        "VLAN number out of range",
        "VLANs 1–4094 are supported",
        ("Check the VLAN with the network admin", "Enter an unused number from 1 to 4094"),
    ),
    "http_401": (
        "Sign in again",
        "The session expired or the credentials are wrong",
        ("Check the account and password", "Sign in again"),
    ),
    "http_403": (
        "Not enough permission",
        "This account isn't allowed",
        ("Check which account you use", "Ask an admin for the permission"),
    ),
    "http_404": (
        "Item not found",
        "It may have moved or no longer exists",
        ("Refresh the list", "Check the name and node, then retry"),
    ),
    "http_422": (
        "Some values are invalid",
        "A value doesn't meet the field's rules",
        ("Read the error details and the named field", "Fix the value and send again"),
    ),
    "http_502": (
        "Couldn't reach the target",
        "The target service or network has a problem",
        ("Check the target and the network", "Read the task log before retrying"),
    ),
    "http_503": (
        "The system isn't ready",
        "A node or quorum may not be ready",
        ("Open Cluster and check nodes and quorum", "Restore connections before retrying"),
    ),
    "unknown": (
        "The action failed",
        "More detail is needed to find the cause",
        (
            "Read the error details and the log in Tasks",
            "Check node status and Storage space",
            "If it persists, Copy details to an admin or ask น้อง ib",
        ),
    ),
}

FIX_LABELS = {
    "Fix it · ออกใบรับรอง": "Fix it · Issue certificates",
    "Fix it · เปิดหน้าที่เกี่ยวข้อง": "Fix it · Open the related page",
    "Fix it · ออกจาก Maintenance": "Fix it · Exit maintenance",
    "Fix it · เปิด Cluster": "Fix it · Open Cluster",
}


def localize(help: dict) -> dict:
    """English card text; the Thai original goes along as help['th']."""
    title, cause, steps = EN.get(help["code"], (help["title"], help["cause"], help["steps"]))
    fix = help.get("fix")
    if fix:
        fix = {**fix, "label": FIX_LABELS.get(fix["label"], fix["label"])}
    return {
        **help,
        "title": title,
        "cause": cause,
        "steps": list(steps),
        "fix": fix,
        "th": {"title": help["title"], "cause": help["cause"], "steps": list(help["steps"])},
    }
