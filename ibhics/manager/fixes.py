"""Local, deterministic error guidance. Never executes a suggested action."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import quote


@dataclass(frozen=True)
class Rule:
    code: str
    pattern: str
    title: str
    cause: str
    steps: tuple[str, ...]
    destination: str | None
    example: str


RULES = (
    Rule(
        "migration_certificate_missing",
        r"node\.migration_cert_missing|[Mm]igration certificate missing|"
        r"no migration CA signer reachable|different migration CAs found",
        "ใบรับรอง Live migration ยังไม่พร้อม",
        "โหนดยังไม่มีใบรับรอง หรือเข้าถึงโหนดที่เก็บ CA เดิมไม่ได้",
        (
            "เปิดโหนดที่เก็บ CA เดิมและตรวจการเชื่อมต่อ agent",
            "กด Fix it เพื่อออกใบรับรองให้โหนดที่ระบุ แล้วรอให้บริการจัดการกลับมาพร้อมใช้งาน",
            "หากพบ CA ต่างกัน ให้ผู้ดูแลกู้คืน CA เดิม ห้ามสร้าง CA ใหม่ทับ",
        ),
        "#cluster",
        "Migration certificate missing on node node2",
    ),
    Rule(
        "ai_unavailable",
        r"ai\.unavailable|AI assistant (?:timed out|authentication expired|connection failed|"
        r"executable is unavailable|returned no answer|could not complete)|"
        r"AI service is unavailable|The AI pass in this license has expired",
        "น้อง ib ยังตอบไม่ได้",
        "บริการ AI ขัดข้อง ให้ดูสาเหตุล่าสุดในสถานะผู้ช่วยหรือ Alerts",
        (
            "หากหมดเวลาหรือเชื่อมต่อไม่ได้ ให้ตรวจ DNS เครือข่าย TLS แล้วลองใหม่",
            "หากสิทธิ์หมดอายุ ให้ติดต่อผู้ขายเพื่อต่ออายุการเข้าถึง",
            "หากโปรแกรมหายหรือยังไม่มีคำตอบ ให้ติดต่อ Support พร้อมเวลาและ reason จาก log",
        ),
        "#system",
        "AI assistant connection failed. Check DNS, network and TLS, then retry.",
    ),
    Rule(
        "ai_quota",
        "AI_QUOTA_EXHAUSTED|The GPT account for the AI assistant has run out of credits",
        "บัญชี GPT ของน้อง ib ใช้โควตาหมดแล้ว",
        "บัญชี GPT ที่ผูกกับ License ของผู้ช่วยใช้โควตาตามแพ็กเกจหมดแล้ว",
        (
            "รอให้โควตาบัญชี GPT รีเซ็ตตามแพ็กเกจ แล้วลองถามใหม่",
            "หากยังใช้งานไม่ได้ ติดต่อผู้ขายเพื่อออก License ด้วยบัญชีอื่น",
        ),
        "#system",
        "The GPT account for the AI assistant has run out of credits.",
    ),
    Rule(
        "ldap_connection",
        "LDAP.*(?:connection|timeout|unavailable)",
        "เชื่อมต่อ Directory ไม่สำเร็จ",
        "LDAP server อาจไม่พร้อมหรือ TLS ไม่ผ่าน",
        (
            "ตรวจ DNS, URL, port และ firewall",
            "ตรวจ CA และชื่อใน certificate; ใช้ local admin เข้า Settings > Sign-in",
        ),
        "#system",
        "LDAP connection unavailable",
    ),
    Rule(
        "ldap_certificate",
        "LDAP.*certificate",
        "ตรวจ certificate ของ LDAP ไม่ผ่าน",
        "CA หรือชื่อ server ไม่ตรงกับ certificate",
        ("อัปโหลด CA PEM ที่เชื่อถือได้", "ตรวจวันเวลา node และอายุ certificate"),
        "#system",
        "LDAP certificate verification failed",
    ),
    Rule(
        "ldap_service_bind",
        "LDAP service bind",
        "บัญชีบริการ Directory bind ไม่ผ่าน",
        "Bind DN หรือรหัสผ่านบริการไม่ถูกต้อง",
        ("ตรวจ Bind DN และอัปเดตรหัสผ่านใน Settings > Sign-in", "ตรวจสถานะบัญชีบริการที่ Directory"),
        "#system",
        "LDAP service bind rejected",
    ),
    Rule(
        "identity_group",
        "not in a mapped sign-in group",
        "บัญชีไม่มี role ที่อนุญาต",
        "ไม่พบกลุ่มหรือ claim ที่ map ไปยัง role",
        (
            "ให้ admin ตรวจ group → role ใน Settings > Sign-in",
            "ตรวจ nested groups หรือ role claim แล้ว sign in ใหม่",
        ),
        "#system",
        "Account is not in a mapped sign-in group",
    ),
    Rule(
        "sso_state",
        "SSO.*(?:state|nonce)",
        "คำขอ SSO ไม่ตรงหรือหมดอายุ",
        "State หรือ nonce ไม่ตรงกับ browser ที่เริ่ม sign-in",
        ("เริ่ม sign-in ใหม่จาก browser เดิม", "ตรวจ HTTPS และ redirect URI ที่ IdP"),
        "#system",
        "SSO nonce mismatch",
    ),
    Rule(
        "sso_clock",
        "SSO.*(?:clock|expired|timestamps)",
        "ตรวจเวลา node สำหรับ SSO",
        "เวลา token ไม่อยู่ในช่วงที่ยอมรับ",
        ("ตรวจ NTP และเวลา UTC ของ node กับ IdP", "ตั้งเวลาให้ตรงแล้วเริ่ม sign-in ใหม่"),
        "#system",
        "SSO token expired or node clock incorrect",
    ),
    Rule(
        "samba_missing",
        "Samba (?:is )?unavailable|apt install samba",
        "Node ยังไม่มี Samba สำหรับ File shares",
        "ทุก node ที่อาจถือ Virtual Storage ต้องติดตั้ง Samba",
        (
            "บน node ที่ระบุ รัน: apt install samba",
            "กลับมาที่ Storage > File shares แล้วลองใหม่",
        ),
        "#storage",
        "Samba unavailable on n2; run: apt install samba",
    ),
    Rule(
        "share_cluster_local",
        "file shares live on Virtual Storage",
        "ในคลัสเตอร์ File share ต้องอยู่บน Virtual Storage",
        "pool ของ node เดียวจะหายไปพร้อม node นั้น จึงใช้ได้เฉพาะระบบ node เดียว",
        (
            "เลือก Storage เป็น Virtual Storage · cluster",
            "ถ้ายังไม่มี ให้สร้างที่ Storage > Virtual Storage ก่อน",
        ),
        "#storage",
        "in a cluster, file shares live on Virtual Storage; choose virtualstorage",
    ),
    Rule(
        "pci_passthrough",
        "PCI passthrough|VM uses a passthrough device|no matching ready passthrough",
        "อุปกรณ์ GPU / PCI ยังใช้งานไม่ได้",
        "อุปกรณ์ผูกกับ host, ถูกใช้งาน หรือ IOMMU ยังไม่พร้อม",
        (
            "ตรวจ GPU & PCI ในหน้า Node และ VM Hardware ห้ามส่งจอ console หรืออุปกรณ์ host ให้ VM",
            "หากต้องเปิด IOMMU: เปิด VT-d/AMD-Vi ใน BIOS เพิ่ม intel_iommu=on iommu=pt "
            "(AMD ใช้ amd_iommu=on) ใน /etc/default/grub แล้ว update-grub และ reboot ช่วงบำรุงรักษา",
            "Live migration และ Auto balance ต้องถอดอุปกรณ์ก่อน; "
            "HA ต้องมีอุปกรณ์และ vGPU profile ที่ตรงกันและพร้อมบน node อื่น",
        ),
        "#cluster",
        "PCI passthrough 0000:01:00.0: needs_iommu",
    ),
    Rule(
        "maintenance",
        "node (?P<node>[\\w.-]+) is in maintenance mode",
        "Node อยู่ในโหมดบำรุงรักษา",
        "ระบบไม่รับงานใหม่บน node นี้",
        ("ตรวจว่าการบำรุงรักษาเสร็จแล้ว", "ออกจาก Maintenance แล้วลองใหม่"),
        "#cluster",
        "node n1 is in maintenance mode: exit maintenance first",
    ),
    Rule(
        "memory",
        "not enough free memory",
        "หน่วยความจำปลายทางไม่พอ",
        "RAM ที่เหลือไม่พอสำหรับ VM",
        (
            "เลือก node ที่มี RAM ว่างมากกว่า",
            "พิจารณาลด RAM ตามความต้องการของ VM หรือเปิด Auto balance แบบ Suggest",
        ),
        "#cluster",
        "n1 has not enough free memory for 4096 MB",
    ),
    Rule(
        "local_disk",
        "local to|not on shared storage|same shared container storage",
        "ดิสก์ยังไม่อยู่บน shared storage ที่ใช้ร่วมกัน",
        "ปลายทางเข้าถึงดิสก์ชุดเดียวกันไม่ได้",
        (
            "เปิด VM แล้วใช้ Migrate storage ไป Virtual Storage ที่ทั้งสอง node เข้าถึงได้",
            "ตรวจ storage ปลายทางก่อนลอง migrate อีกครั้ง",
        ),
        "#storage",
        "disks in local are local to n1; allow copying",
    ),
    Rule(
        "backup_running",
        "a backup of .* is running|existing libvirt backup job must finish",
        "มีงานสำรองข้อมูลกำลังทำอยู่",
        "งานนี้ใช้ดิสก์เดียวกับ backup",
        ("เปิด Tasks และรอ backup จบ", "ลองงานเดิมอีกครั้งหลัง backup สำเร็จ"),
        "#tasks",
        "a backup of 'web' is running; try again after it",
    ),
    Rule(
        "migration_running",
        "already being migrated|[Cc]ontainer migration (?:already in progress|in progress)"
        "|migration marker pending",
        "กำลังย้าย workload อยู่",
        "ระบบป้องกันงานซ้อนระหว่างการย้าย",
        ("ตรวจความคืบหน้าใน Tasks", "รอจบงาน หากค้างให้ตรวจ log ก่อนใช้ Recover migration"),
        "#tasks",
        "VM 'web' is already being migrated",
    ),
    Rule(
        "quorum",
        "lost quorum|no quorum",
        "Cluster มีเสียงตอบรับไม่ครบ",
        "ระบบหยุดการเปลี่ยนแปลงเพื่อป้องกันข้อมูลขัดแย้ง",
        (
            "เปิด Cluster ตรวจ node และ witness ที่ขาดการเชื่อมต่อ",
            "กู้การเชื่อมต่อจนได้เสียงส่วนใหญ่ก่อนลองใหม่ ห้าม force quorum เพื่อข้ามปัญหา",
        ),
        "#cluster",
        "cluster has lost quorum; changes are blocked until a majority of nodes is back",
    ),
    Rule(
        "node_unavailable",
        "no compute node is available|node unavailable|no other healthy compute node",
        "ไม่มี node พร้อมรับงาน",
        "Node อาจขาดการเชื่อมต่อหรืออยู่ใน maintenance",
        (
            "ตรวจสถานะและเครือข่ายของ node ใน Cluster",
            "เลือก compute node ที่ healthy และไม่ได้อยู่ใน maintenance",
        ),
        "#cluster",
        "no compute node is available (all are down or in maintenance)",
    ),
    Rule(
        "storage_full",
        "has no room|no space left|storage full",
        "พื้นที่จัดเก็บไม่พอ",
        "Pool ปลายทางมีพื้นที่ว่างไม่พอ",
        ("ตรวจพื้นที่ว่างใน Storage", "เลือก pool ที่มีพื้นที่พอ หรือขยายพื้นที่ตามแผนของผู้ดูแล"),
        "#storage",
        "pool 'data' on n1 has no room for 80 GB",
    ),
    Rule(
        "io_paused",
        "paused.*I/O|I/O.*paused",
        "VM หยุดพักเพราะอ่านเขียนดิสก์ไม่ได้",
        "Storage อาจเต็มหรือขาดการเชื่อมต่อ",
        ("ตรวจและแก้พื้นที่ว่างกับการเชื่อมต่อ Storage", "เมื่อ storage ปกติแล้ว เปิด VM และตรวจคำสั่ง Resume ที่มีให้"),
        "#storage",
        "VM paused on I/O error",
    ),
    Rule(
        "snapshot_move",
        "this VM has snapshots, which stay",
        "Snapshot ขวางการย้ายดิสก์",
        "Snapshot ยังอ้างอิงไฟล์ดิสก์เดิม",
        (
            "เปิด Data protection > Snapshots เพื่อตรวจรายการ",
            "วางแผนเก็บ restore point ที่ต้องใช้ก่อนจัดการ snapshot แล้วลองย้ายอีกครั้ง",
        ),
        "#backup",
        "this VM has snapshots, which stay inside its disk files: delete them",
    ),
    Rule(
        "disk_lock",
        "failed to get.*lock|image.*locked|disk.*in use|still locked by",
        "ดิสก์ถูกใช้งานหรือล็อกอยู่",
        "มี process หรืองานอื่นถือ lock อยู่",
        ("ตรวจ Tasks และเจ้าของ workload", "รอเจ้าของงานจบ อย่าลบ lock หรือเปิดดิสก์จากสอง node พร้อมกัน"),
        "#tasks",
        'Failed to get "write" lock',
    ),
    Rule(
        "source_auth",
        "authentication failed|auth failed|needs a (?:Prism )?username and password",
        "ยืนยันตัวตนกับต้นทางไม่สำเร็จ",
        "ข้อมูลรับรองต้นทางไม่ครบหรือไม่ได้รับอนุญาต",
        ("ตรวจบัญชีและสิทธิ์ต้นทางใน Migrate > Sources", "ใช้ Test connection ก่อนลองงานใหม่"),
        "#migrate",
        "a VMware source needs a username and password",
    ),
    Rule(
        "source_unreachable",
        "source unavailable|cannot connect to|ESXi.*unreachable",
        "เชื่อมต่อต้นทางไม่ได้",
        "บริการหรือเครือข่ายต้นทางไม่พร้อม",
        ("ตรวจ host, DNS, port และเส้นทางเครือข่าย", "เปิด Migrate > Sources แล้วใช้ Test connection"),
        "#migrate",
        "cannot connect to esxi: connection refused",
    ),
    Rule(
        "backup_target",
        "backup target unavailable|cannot access this shared repository",
        "เข้าถึงที่เก็บ backup ไม่ได้",
        "Repository หรือ mount ไม่พร้อมบน node ที่ทำงาน",
        ("ตรวจ mount และเครือข่าย repository", "เปิด Data protection > Repositories แล้วทดสอบ target"),
        "#backup",
        "backup target unavailable: offline",
    ),
    Rule(
        "conversion",
        "conversion failed",
        "แปลงดิสก์ไม่สำเร็จ",
        "รูปแบบดิสก์หรือเครื่องมือแปลงไม่รองรับข้อมูลต้นทาง",
        (
            "ดู log ของ Import เพื่อระบุดิสก์ที่มีปัญหา",
            "ลอง Compatible mode ใน Migrate และตรวจพื้นที่ว่างก่อนเริ่มใหม่",
        ),
        "#migrate",
        "conversion failed: qemu-img failed",
    ),
    Rule(
        "twofa",
        "authentication code|2FA enrollment required",
        "ต้องตรวจการยืนยันตัวตนสองขั้นตอน",
        "รหัสอาจหมดอายุหรือยังไม่ได้ลงทะเบียน",
        ("เปิด Settings > My account และตรวจการตั้งค่า 2FA", "ใช้รหัสปัจจุบันหรือ recovery code ที่ยังไม่เคยใช้"),
        "#system",
        "Enter a valid 6-digit authentication code or unused recovery code",
    ),
    Rule(
        "initial_password",
        "initial password",
        "ต้องเปลี่ยนรหัสผ่านเริ่มต้น",
        "บัญชียังไม่ผ่านขั้นตอนตั้งค่าความปลอดภัย",
        ("เปิด Settings > My account", "เปลี่ยนรหัสผ่านแล้วลงชื่อเข้าใช้อีกครั้ง"),
        "#system",
        "change your initial password first",
    ),
    Rule(
        "permission",
        "permission denied|needs .*permission|needs the admin role|administrator can",
        "บัญชีไม่มีสิทธิ์ทำรายการนี้",
        "การทำงานต้องใช้สิทธิ์เพิ่มเติม",
        ("ตรวจบัญชีที่ใช้อยู่", "ขอผู้ดูแลมอบสิทธิ์ที่จำเป็น หรือให้ผู้ดูแลทำรายการนี้"),
        "#system",
        "this needs operator/admin permission for storage; you are viewer",
    ),
    Rule(
        "license",
        "license|subscription|AI access was declined",
        "สิทธิ์ใช้งานหรือ subscription ไม่พร้อม",
        "License อาจหมดอายุ ไม่ตรง cluster หรือยังไม่เปิดบริการ",
        (
            "ตรวจ License และวันหมดอายุใน Settings",
            "ให้ผู้ดูแลติดตั้ง signed license ที่ตรงกับ cluster หรือติดต่อ Support",
        ),
        "#system",
        "license does not cover this cluster's nodes",
    ),
    Rule(
        "replication_busy",
        "Replication is busy|repository operation or uncleared lock",
        "มีงานถือสิทธิ์ใช้งานอยู่",
        "Replication หรือ repository ยังทำงานไม่เสร็จ",
        ("ตรวจ Tasks และ log ของงานที่ยังทำอยู่", "รอจบก่อนลองใหม่ หาก lock ค้างให้ผู้ดูแลตรวจเจ้าของ lock"),
        "#tasks",
        "Replication is busy or this action is unavailable in its state",
    ),
    Rule(
        "upgrade_running",
        "Application upgrade is running",
        "ต้องรอการอัปเกรดให้เสร็จ",
        "ระบบกัน replication ออกจากการอัปเกรด",
        ("ตรวจ Tasks ของ Application upgrade", "รอให้จบแล้วลองใหม่ ไม่ต้องหยุดหรือยกเลิก upgrade"),
        "#tasks",
        "Application upgrade is running; retry after it completes",
    ),
    Rule(
        "name_exists",
        "already exists|already has a snapshot named",
        "ชื่อนี้ถูกใช้แล้ว",
        "มี resource ชื่อเดียวกันอยู่ในระบบ",
        ("ตรวจรายการเดิมก่อนสร้างซ้ำ", "เลือกชื่อใหม่ที่ไม่ซ้ำแล้วลองอีกครั้ง"),
        None,
        "VM named 'web' already exists",
    ),
    Rule(
        "network_used",
        "VLAN .*already in use|network .*is in use",
        "เครือข่ายยังถูกใช้งาน",
        "VLAN หรือ network มี resource อ้างอิงอยู่",
        ("ตรวจ VM และ container ที่ใช้เครือข่ายนี้", "เลือก VLAN ที่ไม่ซ้ำ หรือวางแผนย้ายผู้ใช้งานก่อนเปลี่ยนเครือข่าย"),
        "#network",
        "VLAN 100 is already in use",
    ),
    Rule(
        "container_missing",
        "container not found",
        "ไม่พบ container",
        "รายการอาจเก่าหรือ container ถูกย้ายไปแล้ว",
        ("รีเฟรชหน้า Containers", "ตรวจ node และชื่อ container ก่อนลองใหม่"),
        "#containers",
        "container not found: web",
    ),
    Rule(
        "pool_missing",
        "has no (?:active )?storage pool|storage pool not found",
        "ไม่พบ pool ที่พร้อมใช้งาน",
        "Node ปลายทางไม่มี pool ตามที่งานต้องใช้",
        ("เปิด Storage ตรวจชื่อและสถานะ pool บนปลายทาง", "เลือก pool ที่มีอยู่และเข้าถึงได้จาก node นั้น"),
        "#storage",
        "n1 has no storage pool 'data'; add it there under the same name",
    ),
    Rule(
        "shared_home",
        "Shared (?:root filesystem|container home) is unavailable|HA requires visible shared",
        "Shared storage ของ container ไม่พร้อม",
        "Node มองไม่เห็น shared filesystem ที่ต้องใช้",
        ("ตรวจ mount และ NFSv4 ใน Storage", "ให้ทุก node เห็น storage เดียวกันก่อนลองใหม่"),
        "#storage",
        "Shared root filesystem is unavailable",
    ),
    Rule(
        "container_fenced",
        "migration remains fenced|ownership.*changed|Ownership changed",
        "ระบบกั้น container ระหว่างส่งมอบเจ้าของ",
        "ยังยืนยันไม่ได้ว่า node ใดเป็นเจ้าของที่ปลอดภัย",
        ("ตรวจ Tasks และสถานะทั้งต้นทางกับปลายทาง", "ให้ผู้ดูแลตรวจ Recover migration ห้ามสั่งเริ่มจากทั้งสองฝั่ง"),
        "#tasks",
        "Container did not start; migration remains fenced",
    ),
    Rule(
        "temporary_stop",
        "Allow a temporary stop",
        "งานต้องได้รับอนุญาตให้หยุดชั่วคราว",
        "Container ที่กำลังรันต้องมีช่วงหยุดระหว่างงานนี้",
        ("เลือกช่วงเวลาที่หยุดบริการได้", "อ่านผลกระทบแล้วเลือก Allow a temporary stop ในหน้าต่างงาน"),
        "#containers",
        "Allow a temporary stop before migrating a running container",
    ),
    Rule(
        "replication_baseline",
        "new baseline|required.*baseline|different baseline",
        "Replication ต้องตรวจ baseline ใหม่",
        "ข้อมูลดิสก์หรือ layout เปลี่ยนจากฐานเดิม",
        ("ตรวจ log และชุดดิสก์ของ replication", "ให้ผู้ดูแลทบทวนการสร้าง baseline ใหม่ก่อนดำเนินการ"),
        "#migrate",
        "Replica disk identity changed; new baseline required",
    ),
    Rule(
        "source_snapshot",
        "Consolidate existing ESXi snapshots",
        "ต้นทางมี snapshot ที่ต้องจัดการก่อน",
        "Replication ใช้ snapshot ชุดปัจจุบันไม่ได้",
        ("ตรวจ snapshot บน ESXi และพื้นที่ datastore", "ให้ผู้ดูแลต้นทางวางแผน consolidate แล้วทดสอบใหม่"),
        "#migrate",
        "Consolidate existing ESXi snapshots before replication",
    ),
    Rule(
        "checksum",
        "chunk length or SHA256 mismatch",
        "ข้อมูลที่ส่งมาไม่ตรงกับ checksum",
        "ข้อมูลต้นทางอาจเปลี่ยนระหว่างอ่าน",
        ("ตรวจ log และความเสถียรของต้นทาง", "เริ่มรอบส่งข้อมูลใหม่จากต้นทางที่คงที่"),
        "#migrate",
        "chunk length or SHA256 mismatch; source may have changed",
    ),
    Rule(
        "secure_boot",
        "Secure Boot requires UEFI and Q35",
        "การตั้งค่า Secure Boot ไม่เข้ากัน",
        "Secure Boot ต้องใช้ firmware และ chipset ที่รองรับ",
        ("เลือก UEFI และ Q35 ในการตั้งค่า VM", "ตรวจว่า guest OS รองรับก่อนบันทึก"),
        None,
        "Secure Boot requires UEFI and Q35",
    ),
    Rule(
        "cpu_topology",
        "vcpus must equal sockets multiplied by cores",
        "จำนวน CPU ไม่ตรง topology",
        "vCPU ต้องเท่ากับ sockets คูณ cores",
        ("ตรวจจำนวน sockets และ cores", "ปรับให้ผลคูณตรงกับ vCPU แล้วบันทึก"),
        None,
        "vcpus must equal sockets multiplied by cores",
    ),
    Rule(
        "disk_shrink",
        "cannot shrink, only grow",
        "ลดขนาดดิสก์ด้วยคำสั่งนี้ไม่ได้",
        "การลดขนาดอาจทำให้ข้อมูลสูญหาย",
        ("ตรวจขนาดดิสก์เดิม", "เลือกขนาดที่มากกว่าหรือเท่าเดิม หากต้องลดให้วางแผนย้ายข้อมูลก่อน"),
        None,
        "disk 1 cannot shrink, only grow",
    ),
    Rule(
        "invalid_vlan",
        "VLAN ID must be 1 to 4094",
        "หมายเลข VLAN อยู่นอกช่วง",
        "รองรับ VLAN ตั้งแต่ 1 ถึง 4094",
        ("ตรวจ VLAN กับผู้ดูแลเครือข่าย", "กรอกเลขในช่วง 1–4094 ที่ยังไม่ถูกใช้"),
        "#network",
        "VLAN ID must be 1 to 4094",
    ),
)


def explain(exc_or_text, status=None) -> dict:
    """Return fresh JSON-safe guidance while leaving the original detail untouched.

    The card follows the Web UI language (English); the Thai text rides along as "th"."""
    from .fixes_en import localize

    return localize(_explain_th(exc_or_text, status))


def _explain_th(exc_or_text, status=None) -> dict:
    text = str(exc_or_text)
    for rule in RULES:
        match = re.search(rule.pattern, text, re.IGNORECASE)
        if not match:
            continue
        fix = (
            {"kind": "navigate", "label": "Fix it · เปิดหน้าที่เกี่ยวข้อง", "hash": rule.destination}
            if rule.destination
            else None
        )
        if rule.code == "maintenance":
            fix = {
                "kind": "api",
                "label": "Fix it · ออกจาก Maintenance",
                "method": "POST",
                "path": f"/nodes/{quote(match['node'], safe='')}/maintenance",
                "body": {"on": False},
            }
        if rule.code == "migration_certificate_missing":
            node = re.search(
                r"migration certificate missing on node ([\w.-]+)(?=:|\s|$)",
                text,
                re.IGNORECASE | re.ASCII,
            )
            if node and node[1] not in {".", ".."}:
                fix = {
                    "kind": "api",
                    "label": "Fix it · ออกใบรับรอง",
                    "method": "POST",
                    "path": f"/cluster/migration-tls/nodes/{node[1]}/enroll",
                    "body": {},
                }
        return dict(
            code=rule.code, title=rule.title, cause=rule.cause, steps=list(rule.steps), fix=fix
        )
    fallback = {
        401: (
            "ต้องลงชื่อเข้าใช้ใหม่",
            "Session หมดอายุหรือข้อมูลเข้าสู่ระบบไม่ถูกต้อง",
            ["ตรวจบัญชีและรหัสผ่าน", "ลงชื่อเข้าใช้อีกครั้ง"],
        ),
        403: ("สิทธิ์ไม่เพียงพอ", "บัญชีนี้ยังไม่ได้รับอนุญาต", ["ตรวจบัญชีที่ใช้", "ขอสิทธิ์ที่จำเป็นจากผู้ดูแล"]),
        404: (
            "ไม่พบรายการ",
            "รายการอาจถูกย้ายหรือไม่มีอยู่แล้ว",
            ["รีเฟรชรายการ", "ตรวจชื่อและ node แล้วลองใหม่"],
        ),
        422: (
            "ข้อมูลที่กรอกไม่ถูกต้อง",
            "ข้อมูลไม่ตรงข้อกำหนดของช่องกรอก",
            ["ตรวจรายละเอียด error และช่องกรอกที่ระบุ", "แก้ค่าแล้วส่งใหม่"],
        ),
        502: (
            "ติดต่อปลายทางไม่สำเร็จ",
            "บริการปลายทางหรือเครือข่ายมีปัญหา",
            ["ตรวจสถานะปลายทางและเครือข่าย", "อ่าน log ของงานก่อนลองใหม่"],
        ),
        503: (
            "ระบบยังไม่พร้อมรับงาน",
            "Node หรือ quorum อาจไม่พร้อม",
            ["เปิด Cluster ตรวจ node และ quorum", "กู้การเชื่อมต่อก่อนลองใหม่"],
        ),
    }
    title, cause, steps = fallback.get(
        status,
        (
            "ทำรายการไม่สำเร็จ",
            "ต้องตรวจรายละเอียดเพิ่มเติมเพื่อระบุสาเหตุ",
            [
                "อ่านรายละเอียด error และ log ใน Tasks",
                "ตรวจสถานะ node และพื้นที่ Storage",
                "หากยังแก้ไม่ได้ ให้ Copy details ส่งผู้ดูแลหรือน้อง ib",
            ],
        ),
    )
    return dict(
        code=f"http_{status}" if status else "unknown",
        title=title,
        cause=cause,
        steps=steps,
        fix={"kind": "navigate", "label": "Fix it · เปิด Cluster", "hash": "#cluster"}
        if status == 503
        else None,
    )


def with_help(data: dict) -> dict:
    """Enrich a serialized job (including replication history), without mutating it."""
    result = dict(data)
    if result.get("state") == "failed":
        result["help"] = explain(result.get("error") or result.get("detail") or "Task failed")
    if isinstance(result.get("history"), list):
        result["history"] = [with_help(item) for item in result["history"]]
    return result
