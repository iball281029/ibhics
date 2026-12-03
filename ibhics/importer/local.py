"""Local appliance descriptors and safe, streaming archive extraction."""

import stat
import tarfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from urllib.parse import unquote

from .sources import IMAGE_SUFFIXES, OVF_NS, parse_ovf

ARCHIVE_SUFFIXES = (".ova", ".tar", ".tar.gz", ".tgz", ".zip")


def safe_path(folder: Path, name: str) -> Path:
    path = folder / unquote(name)
    if (
        "\\" in name
        or Path(name).is_absolute()
        or not path.resolve().is_relative_to(folder.resolve())
    ):
        raise ValueError(f"Unsafe archive or disk path: {name}")
    return path


def ovf_disks(text: str) -> list[str]:
    root = ET.fromstring(text)
    ovf = "{" + OVF_NS["ovf"] + "}"
    files = {
        f.get(ovf + "id"): f.get(ovf + "href")
        for f in root.findall(".//ovf:References/ovf:File", OVF_NS)
    }
    disks = {
        d.get(ovf + "diskId"): files.get(d.get(ovf + "fileRef"))
        for d in root.findall(".//ovf:DiskSection/ovf:Disk", OVF_NS)
    }
    items = []
    for index, item in enumerate(root.findall(".//ovf:VirtualHardwareSection/ovf:Item", OVF_NS)):
        if item.findtext("rasd:ResourceType", "", OVF_NS) != "17":
            continue
        host = item.findtext("rasd:HostResource", "", OVF_NS).rsplit("/", 1)[-1]
        parent = item.findtext("rasd:Parent", "0", OVF_NS)
        unit = item.findtext("rasd:AddressOnParent", "0", OVF_NS)
        items.append(
            (
                (int(parent) if parent.isdigit() else 0, int(unit) if unit.isdigit() else 0, index),
                host,
            )
        )
    ordered = [key for _, key in sorted(items)] if items else list(disks)
    if not ordered or any(not disks.get(key) for key in ordered):
        raise ValueError("OVF has no readable disk references")
    return [disks[key] for key in ordered]


def archive_descriptor(path: Path) -> tuple[str, str] | None:
    """Read only the descriptor during discovery; never extract an upload there."""
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as archive:
            for entry in archive.infolist():
                safe_path(Path("/archive"), entry.filename)
                if stat.S_ISLNK(entry.external_attr >> 16):
                    raise ValueError("Archive links are not supported")
            names = [n for n in archive.namelist() if n.lower().endswith(".ovf")]
            if len(names) == 1:
                return names[0], archive.read(names[0]).decode()
            disks = [n for n in archive.namelist() if n.lower().endswith(IMAGE_SUFFIXES)]
            if names or len(disks) != 1:
                raise ValueError("Archive must contain one OVF appliance or one disk image")
            return None
    with tarfile.open(path) as archive:
        members = archive.getmembers()
        for member in members:
            safe_path(Path("/archive"), member.name)
            if not (member.isfile() or member.isdir()):
                raise ValueError("Archive links and special files are not supported")
        names = [m for m in members if m.isfile() and m.name.lower().endswith(".ovf")]
        if len(names) == 1:
            return names[0].name, archive.extractfile(names[0]).read().decode()
        disks = [m for m in members if m.isfile() and m.name.lower().endswith(IMAGE_SUFFIXES)]
        if names or len(disks) != 1:
            raise ValueError("Archive must contain one OVF appliance or one disk image")
        return None


def extract_archive(path: Path, folder: Path, check=lambda: None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            for entry in entries:
                safe_path(folder, entry.filename)
                if stat.S_ISLNK(entry.external_attr >> 16):
                    raise ValueError("Archive links are not supported")
            for entry in entries:
                check()
                target = safe_path(folder, entry.filename)
                if entry.is_dir():
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(entry) as src, target.open("wb") as dst:
                    copy_stream(src, dst, check)
    else:
        with tarfile.open(path) as archive:
            entries = archive.getmembers()
            for entry in entries:
                safe_path(folder, entry.name)
                if not (entry.isfile() or entry.isdir()):
                    raise ValueError("Archive links and special files are not supported")
            for entry in entries:
                check()
                if not entry.isfile():
                    continue
                target = safe_path(folder, entry.name)
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(entry) as src, target.open("wb") as dst:
                    copy_stream(src, dst, check)
    descriptors = [p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() == ".ovf"]
    if len(descriptors) == 1:
        return descriptors[0]
    disks = [p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES]
    if not descriptors and len(disks) == 1:
        return disks[0]
    raise ValueError("Archive must contain one OVF appliance or one disk image")


def copy_stream(src, dst, check):
    while True:
        check()
        chunk = src.read(4 * 1024 * 1024)
        if not chunk:
            break
        dst.write(chunk)


def describe_appliance(path: Path):
    if path.suffix.lower() == ".ovf":
        vm = parse_ovf(path.read_text())
        for disk in ovf_disks(path.read_text()):
            safe_path(path.parent, disk)
    else:
        descriptor = archive_descriptor(path)
        if descriptor is None:
            from .sources import SourceVM

            return SourceVM(ref=str(path), name=path.name.split(".")[0], disks_gb=[0])
        vm = parse_ovf(descriptor[1])
    vm.ref = str(path)
    return vm
