"""Direct ESXi -> Proxmox HTTPS /folder/ datastore reader (no VDDK required).

Works on standalone ESXi hosts (including powered-on VMs after snapshot creation,
when ESXi freezes the parent VMDK/delta chain and writes new blocks only to the
active child delta).
"""

from __future__ import annotations

import base64
import os
from pathlib import Path
import re
import shutil
import ssl
import subprocess
from typing import List, Optional, Tuple
import urllib.error
import urllib.parse
import urllib.request


_DS_RE = re.compile(r"^\[(?P<ds>[^\]]+)\]\s+(?P<path>.+)$")
_RW_RE = re.compile(r'^RW\s+\d+\s+(?P<kind>\S+)\s+"(?P<file>[^"]+)"')
_PARENT_RE = re.compile(r'^parentFileNameHint="(?P<parent>[^"]+)"')


def parse_datastore_path(vmdk_path: str) -> Tuple[str, str]:
    m = _DS_RE.match(vmdk_path.strip())
    if not m:
        raise ValueError(f"Invalid ESXi datastore path: {vmdk_path!r}")
    return m.group("ds"), m.group("path").lstrip("/")


class ESXiDatastoreClient:
    """Downloads frozen VMDK descriptors and extents directly from ESXi /folder/."""

    def __init__(
        self,
        esxi_host: str,
        esxi_port: int,
        username: str,
        password: str,
        datacenter: str = "ha-datacenter",
        timeout: float = 120.0,
    ) -> None:
        self.esxi_host = esxi_host
        self.esxi_port = esxi_port
        self.datacenter = datacenter
        self.timeout = timeout
        token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
        self._auth_header = f"Basic {token}"
        self._ssl_ctx = ssl._create_unverified_context()

    def build_url(self, ds_name: str, rel_path: str) -> str:
        encoded_path = urllib.parse.quote(rel_path.lstrip("/"), safe="/")
        query = urllib.parse.urlencode(
            {"dcPath": self.datacenter, "dsName": ds_name},
            quote_via=urllib.parse.quote,
        )
        return f"https://{self.esxi_host}:{self.esxi_port}/folder/{encoded_path}?{query}"

    def _open_request(
        self, ds_name: str, rel_path: str, extra_headers: Optional[dict] = None
    ) -> urllib.request.addinfourl:
        headers = {"Authorization": self._auth_header}
        if extra_headers:
            headers.update(extra_headers)
        url = self.build_url(ds_name, rel_path)
        req = urllib.request.Request(url, headers=headers)
        try:
            return urllib.request.urlopen(req, context=self._ssl_ctx, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            raise RuntimeError(
                f"ESXi HTTP {exc.code} for {url}: {body or exc.reason}"
            ) from exc

    def read_text(self, ds_name: str, rel_path: str) -> str:
        with self._open_request(ds_name, rel_path) as resp:
            return resp.read().decode("utf-8", errors="replace")

    def read_range(self, ds_name: str, rel_path: str, offset: int, length: int) -> bytes:
        end = offset + length - 1
        with self._open_request(
            ds_name, rel_path, {"Range": f"bytes={offset}-{end}"}
        ) as resp:
            status = getattr(resp, "status", 200)
            if status == 206:
                data = resp.read()
            elif status == 200:
                skip = offset
                while skip > 0:
                    chunk = resp.read(min(1024 * 1024, skip))
                    if not chunk:
                        raise EOFError(f"Unexpected EOF skipping to {offset}")
                    skip -= len(chunk)
                data = resp.read(length)
            else:
                raise IOError(f"Unexpected HTTP {status} reading {rel_path}")
        if len(data) != length:
            raise IOError(
                f"Short read on {rel_path} at {offset}: expected={length}, got={len(data)}"
            )
        return data

    def download_file_resumable(
        self, ds_name: str, rel_path: str, dest_path: Path, chunk_size: int = 4 * 1024 * 1024
    ) -> int:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        existing = dest_path.stat().st_size if dest_path.exists() else 0
        headers = {"Range": f"bytes={existing}-"} if existing > 0 else None

        with self._open_request(ds_name, rel_path, headers) as resp:
            status = getattr(resp, "status", 200)
            mode = "ab" if (existing > 0 and status == 206) else "wb"
            total_written = existing if mode == "ab" else 0
            with dest_path.open(mode) as fh:
                while True:
                    buf = resp.read(chunk_size)
                    if not buf:
                        break
                    fh.write(buf)
                    total_written += len(buf)
        return total_written


class DatastoreFlatReader:
    """Streams a single non-snapshot flat VMDK directly via HTTP Range."""

    def __init__(self, client: ESXiDatastoreClient, ds_name: str, flat_rel_path: str) -> None:
        self.client = client
        self.ds_name = ds_name
        self.flat_rel_path = flat_rel_path

    def open(self, _vmdk_path: str = "") -> None:
        pass

    def read_extent(self, offset: int, length: int) -> bytes:
        return self.client.read_range(self.ds_name, self.flat_rel_path, offset, length)

    def close(self) -> None:
        pass


def parse_vmdk_descriptor(text: str) -> Tuple[Optional[str], List[Tuple[str, str]]]:
    """Return (parent_file_hint, [(extent_kind, extent_filename), ...])."""
    parent: Optional[str] = None
    extents: List[Tuple[str, str]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        pm = _PARENT_RE.match(line)
        if pm:
            parent = pm.group("parent")
            continue
        rm = _RW_RE.match(line)
        if rm:
            extents.append((rm.group("kind").upper(), rm.group("file")))
    return parent, extents


def resolve_vmdk_chain(
    client: ESXiDatastoreClient, top_vmdk_path: str
) -> List[Tuple[str, str, Optional[str], List[Tuple[str, str]]]]:
    """Walk VMDK descriptor chain from top snapshot down to base disk."""
    ds_name, rel_path = parse_datastore_path(top_vmdk_path)
    chain: List[Tuple[str, str, Optional[str], List[Tuple[str, str]]]] = []
    seen = set()

    cur_rel = rel_path
    while cur_rel and cur_rel not in seen:
        seen.add(cur_rel)
        desc_text = client.read_text(ds_name, cur_rel)
        parent_hint, extents = parse_vmdk_descriptor(desc_text)
        chain.append((ds_name, cur_rel, parent_hint, extents))
        if parent_hint:
            base_dir = os.path.dirname(cur_rel)
            cur_rel = f"{base_dir}/{parent_hint}".lstrip("/") if base_dir else parent_hint
        else:
            cur_rel = ""
    return chain


def convert_snapshot_chain_to_proxmox(
    client: ESXiDatastoreClient,
    job_id: str,
    disk_key: int,
    top_vmdk_path: str,
    target_device_path: str,
    cache_root: Path = Path("/var/lib/esxi2prox/cache"),
) -> None:
    """Download frozen VMDK chain directly to Proxmox and convert via qemu-img."""
    chain = resolve_vmdk_chain(client, top_vmdk_path)
    work_dir = cache_root / os.path.basename(job_id) / f"disk_{disk_key}"
    work_dir.mkdir(parents=True, exist_ok=True)
    try:
        top_local_vmdk: Optional[Path] = None
        for idx, (ds_name, rel_path, _parent, extents) in enumerate(chain):
            local_desc = work_dir / os.path.basename(rel_path)
            client.download_file_resumable(ds_name, rel_path, local_desc)
            if idx == 0:
                top_local_vmdk = local_desc
            base_dir = os.path.dirname(rel_path)
            for _kind, ext_file in extents:
                ext_rel = f"{base_dir}/{ext_file}".lstrip("/") if base_dir else ext_file
                client.download_file_resumable(ds_name, ext_rel, work_dir / os.path.basename(ext_file))

        if top_local_vmdk is None:
            raise RuntimeError(f"Empty VMDK chain for {top_vmdk_path}")

        subprocess.run(
            [
                "qemu-img",
                "convert",
                "-f",
                "vmdk",
                "-O",
                "raw",
                str(top_local_vmdk),
                target_device_path,
            ],
            check=True,
        )
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
