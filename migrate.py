"""Control Plane CLI for esxi2prox (runs on third-party Ubuntu server)."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
import time
from typing import Dict, List, Optional

from esxi2prox.cleanup.manager import CleanupManager
from esxi2prox.cleanup.models import CleanupMode, CleanupPlan, CleanupScope
from esxi2prox.control.orchestrator import MigrationOrchestrator
from esxi2prox.control.proxmox_client import ProxmoxClient
from esxi2prox.control.vmware_client import VMwareClient
from esxi2prox.control.worker_manager import PreflightResult, WorkerManager
from esxi2prox.models import ESXiCredentials, ProxmoxCredentials, TransferProgress
from esxi2prox.state import MigrationJobState, StateStore


def _format_bytes(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024.0:
            return f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{value:.2f} PiB"


def _format_duration(seconds: float) -> str:
    secs = max(0, int(round(seconds)))
    hours, rem = divmod(secs, 3600)
    minutes, s = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}h:{minutes:02d}m:{s:02d}s"
    if minutes > 0:
        return f"{minutes:02d}m:{s:02d}s"
    return f"{s}s"


def _collect_esxi_creds(args: argparse.Namespace) -> ESXiCredentials:
    password = args.esxi_password or os.environ.get("ESXI_PASSWORD")
    if not password:
        password = getpass.getpass(f"ESXi password for {args.esxi_user}@{args.esxi_host}: ")
    return ESXiCredentials(
        host=args.esxi_host,
        username=args.esxi_user,
        password=password,
        port=args.esxi_port,
        thumbprint=getattr(args, "esxi_thumbprint", None),
    )


def _collect_proxmox_creds(args: argparse.Namespace) -> ProxmoxCredentials:
    password = args.pve_password or os.environ.get("PVE_PASSWORD")
    token_name = getattr(args, "pve_token_name", None) or os.environ.get("PVE_TOKEN_NAME")
    token_value = getattr(args, "pve_token_value", None) or os.environ.get("PVE_TOKEN_VALUE")
    if not password and not (token_name and token_value):
        password = getpass.getpass(f"Proxmox password for {args.pve_user}@{args.pve_host}: ")
    return ProxmoxCredentials(
        host=args.pve_host,
        username=args.pve_user,
        password=password,
        token_name=token_name,
        token_value=token_value,
        api_port=args.pve_port,
        ssh_user=args.pve_ssh_user,
        ssh_port=args.pve_ssh_port,
        ssh_key_path=args.pve_ssh_key,
        node=args.pve_node,
    )


def _add_connection_args(parser: argparse.ArgumentParser, required: bool = True) -> None:
    parser.add_argument("--esxi-host", required=required)
    parser.add_argument("--esxi-user", default="root")
    parser.add_argument("--esxi-password", default=None)
    parser.add_argument("--esxi-port", type=int, default=443)
    parser.add_argument("--esxi-thumbprint", default=None)
    parser.add_argument("--pve-host", required=required)
    parser.add_argument("--pve-user", default="root@pam")
    parser.add_argument("--pve-password", default=None)
    parser.add_argument("--pve-token-name", default=None)
    parser.add_argument("--pve-token-value", default=None)
    parser.add_argument("--pve-port", type=int, default=8006)
    parser.add_argument("--pve-node", default="pve")
    parser.add_argument("--pve-ssh-user", default="root")
    parser.add_argument("--pve-ssh-port", type=int, default=22)
    parser.add_argument("--pve-ssh-key", default=None)


def _print_cleanup_plan(plan: CleanupPlan) -> None:
    vmw_snaps = [c for c in plan.eligible_candidates if c.resource_type == "vmware_snapshot"]
    pve_res = [
        c
        for c in plan.eligible_candidates
        if c.resource_type in ("proxmox_vm", "proxmox_disk")
    ]
    local_files = [c for c in plan.eligible_candidates if c.resource_type == "local_file"]

    print(f"Cleanup Mode: {plan.mode.value}")
    print(f"Selected Jobs: {', '.join(plan.job_ids) or '(none)'}")
    print("\n1. VMware snapshots eligible for deletion:")
    if not vmw_snaps:
        print("   (none)")
    for c in vmw_snaps:
        print(f"   - [{c.job_id}] {c.identifier} ({_format_bytes(c.size_bytes)}) - {c.reason}")

    print("\n2. Proxmox VM and disk resources eligible for deletion:")
    if not pve_res:
        print("   (none)")
    for c in pve_res:
        print(f"   - [{c.job_id}] {c.identifier} ({_format_bytes(c.size_bytes)}) - {c.reason}")

    print("\n3. Temporary files eligible for deletion:")
    if not local_files:
        print("   (none)")
    for c in local_files:
        print(f"   - [{c.job_id}] {c.identifier} ({_format_bytes(c.size_bytes)}) - {c.reason}")

    if plan.skipped_candidates:
        print("\nSkipped / Protected resources:")
        for c in plan.skipped_candidates:
            print(f"   - [{c.job_id}] {c.identifier}: {c.reason}")

    print(
        f"\nTotal reclaimable storage: {_format_bytes(plan.total_reclaimable_bytes)} "
        f"({plan.total_reclaimable_bytes} bytes)"
    )


def _confirm_migration(state: MigrationJobState, preflight: PreflightResult) -> bool:
    print(f"\nMigration Plan for job {state.job_id}:")
    print(f"  Source VM : {state.source_vm_name} ({state.esxi_host})")
    print(f"  Target VM : {state.target_vm_name} (vmid={state.target_vmid} on {state.target_node}@{state.proxmox_host})")
    print(f"  Data Path : DIRECT ESXi -> Proxmox (backend={preflight.recommended_backend})")
    for d in state.disks:
        print(f"  Disk {d.disk_key}: {d.vmdk_path} ({_format_bytes(d.size_bytes)}) -> {d.target_storage}")
    ans = input("\nProceed with migration? Type 'yes' to confirm: ").strip().lower()
    return ans == "yes"


def _confirm_cleanup(plan: CleanupPlan) -> bool:
    _print_cleanup_plan(plan)
    if not plan.eligible_candidates:
        print("\nNo eligible resources to delete.")
        return False
    ans = input("\nType 'CONFIRM' to permanently delete the eligible resources above: ").strip()
    return ans == "CONFIRM"


def _confirm_cutover(state: MigrationJobState, is_powered_on_fn: object) -> bool:
    print(f"\n[Phase 1 Complete] Pre-copy finished for {state.source_vm_name}.")
    print("Please POWER OFF the source VM on ESXi before starting the final CBT cutoff.")
    while True:
        ans = input("Type 'yes' once the source VM is powered off (or 'no' to abort): ").strip().lower()
        if ans == "no":
            return False
        if ans != "yes":
            continue
        if callable(is_powered_on_fn) and is_powered_on_fn():
            print("WARNING: Source VM is still powered on! Power it off first to avoid missing final writes.")
            continue
        return True


def cmd_preflight(args: argparse.Namespace) -> int:
    pve_creds = _collect_proxmox_creds(args)
    with WorkerManager(pve_creds) as wm:
        res = wm.run_preflight(
            esxi_host=args.esxi_host,
            esxi_port=args.esxi_port,
            vddk_libdir=args.vddk_libdir,
        )
    print(f"Preflight OK: {res.ok}")
    print(f"  Recommended Backend : {res.recommended_backend}")
    print(f"  VDDK Available      : {res.vddk_available} ({res.vddk_version})")
    print(f"  Direct ESXi 443/TLS : {res.esxi_port_443_ok}")
    print(f"  Direct ESXi 902/NFC : {res.esxi_port_902_ok}")
    print(f"  Direct Path Verified: {res.direct_path_verified}")
    if res.errors:
        print("Errors:")
        for e in res.errors:
            print(f"  - {e}")
    return 0 if res.ok else 1


def cmd_migrate(args: argparse.Namespace) -> int:
    esxi_creds = _collect_esxi_creds(args)
    pve_creds = _collect_proxmox_creds(args)
    orch = MigrationOrchestrator(esxi_creds=esxi_creds, proxmox_creds=pve_creds)

    start_time = time.monotonic()
    phase_start_times: Dict[tuple[str, int], float] = {}
    phase_start_bytes: Dict[tuple[str, int], int] = {}
    completed_phases: set[tuple[str, int]] = set()
    phase_totals: Dict[tuple[str, int], int] = {}

    def _on_progress(prog: TransferProgress) -> None:
        key = (prog.job_id, prog.disk_key)
        now = time.monotonic()
        if key not in phase_start_times:
            phase_start_times[key] = now
            phase_start_bytes[key] = prog.bytes_transferred

        elapsed = max(0.001, now - phase_start_times[key])
        delta_bytes = max(0, prog.bytes_transferred - phase_start_bytes[key])
        speed_mibs = (delta_bytes / elapsed) / (1024 * 1024)

        pct = (prog.bytes_transferred / prog.total_bytes * 100.0) if prog.total_bytes else 100.0
        copied_str = _format_bytes(prog.bytes_transferred)
        total_str = _format_bytes(prog.total_bytes)
        phase_totals[key] = prog.bytes_transferred

        line = (
            f"\r\033[K[{prog.job_id}] disk={prog.disk_key} {pct:5.1f}% | "
            f"{copied_str} / {total_str} | {speed_mibs:.2f} MiB/s "
            f"(extents {prog.completed_extents}/{prog.total_extents})"
        )
        print(line, end="", flush=True)
        if prog.state == "completed" and key not in completed_phases:
            completed_phases.add(key)
            print(flush=True)

    warm_flag: Optional[bool] = None
    if args.warm_cutover:
        warm_flag = True
    elif args.no_warm_cutover:
        warm_flag = False

    state = orch.run_migration(
        source_vm_name=args.vm_name,
        target_storage=args.target_storage,
        target_vm_name=args.target_name,
        target_vmid=args.target_vmid,
        vddk_libdir=args.vddk_libdir,
        warm_cutover=warm_flag,
        auto_cleanup_snapshot=not args.keep_snapshot,
        confirm_callback=None if args.yes else _confirm_migration,
        cutover_confirm_callback=_confirm_cutover,
        progress_callback=_on_progress,
    )

    total_elapsed = max(0.001, time.monotonic() - start_time)
    total_bytes = sum(phase_totals.values()) or sum(p.bytes_transferred for p in state.progress.values())
    total_mismatches = sum(p.checksum_mismatches for p in state.progress.values())
    avg_bps = total_bytes / total_elapsed
    avg_mibs = avg_bps / (1024 * 1024)
    avg_mbps = (avg_bps * 8) / 1_000_000

    print(f"\n=== Migration Summary ({state.job_id}) ===")
    print(f"  Status           : {state.status}")
    print(f"  Source -> Target : {state.source_vm_name} -> {state.target_vm_name} (vmid={state.target_vmid}@{state.target_node})")
    print(f"  Data Transferred : {_format_bytes(total_bytes)} ({len(state.disks)} disk(s))")
    print(f"  Elapsed Time     : {_format_duration(total_elapsed)} ({total_elapsed:.1f}s)")
    print(f"  Average Speed    : {avg_mibs:.2f} MiB/s ({avg_mbps:.1f} Mbps)")
    print(f"  Checksum Errors  : {total_mismatches}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    store = StateStore()
    if args.job_id:
        jobs = [store.load(args.job_id)]
    else:
        jobs = store.list_jobs()
    if not jobs:
        print("No migration jobs found.")
        return 0
    for j in jobs:
        print(f"{j.job_id} | {j.status} | {j.source_vm_name} -> {j.target_vm_name} (vmid={j.target_vmid})")
    return 0


def cmd_cleanup(args: argparse.Namespace) -> int:
    dry_run = not args.execute
    mode = CleanupMode(args.mode)
    scopes = [CleanupScope(s) for s in args.scope] if args.scope else None

    vmw_client = None
    pve_client = None
    if not dry_run:
        if args.esxi_host:
            vmw_client = VMwareClient(_collect_esxi_creds(args))
            vmw_client.connect()
        if args.pve_host:
            pve_client = ProxmoxClient(_collect_proxmox_creds(args))
            pve_client.connect()

    try:
        mgr = CleanupManager(vmware_client=vmw_client, proxmox_client=pve_client)
        report = mgr.run(
            mode=mode,
            job_id=args.job_id,
            scopes=scopes,
            dry_run=dry_run,
            confirm_callback=None if dry_run else _confirm_cleanup,
            abandoned_after_hours=args.abandoned_hours,
        )
        if dry_run:
            _print_cleanup_plan(report.plan)
        else:
            print("\nCleanup execution results:")
            for r in report.results:
                print(f"  - [{r.action.upper()}] {r.candidate.identifier}: {r.message}")
            if report.remaining_snapshots:
                print(f"Remaining snapshots: {', '.join(report.remaining_snapshots)}")
            if report.consolidation_errors:
                print(f"Consolidation errors: {', '.join(report.consolidation_errors)}")
            print(f"Audit log: {report.log_path}")
        return 0
    finally:
        if vmw_client is not None:
            vmw_client.disconnect()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="migrate.py",
        description="esxi2prox Control Plane CLI (direct ESXi -> Proxmox data plane)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_pre = sub.add_parser("preflight", help="Validate VDDK & direct ESXi->Proxmox network path")
    _add_connection_args(p_pre, required=True)
    p_pre.add_argument("--vddk-libdir", default=None)
    p_pre.set_defaults(func=cmd_preflight)

    p_mig = sub.add_parser("migrate", help="Run a direct ESXi-to-Proxmox VM migration")
    _add_connection_args(p_mig, required=True)
    p_mig.add_argument("--vm-name", required=True, help="Source VMware VM name")
    p_mig.add_argument("--target-storage", required=True, help="Proxmox target storage ID")
    p_mig.add_argument("--target-name", default=None, help="Target Proxmox VM name")
    p_mig.add_argument("--target-vmid", type=int, default=None, help="Target Proxmox VMID")
    p_mig.add_argument("--vddk-libdir", default=None)
    cutover_group = p_mig.add_mutually_exclusive_group()
    cutover_group.add_argument(
        "--warm-cutover",
        action="store_true",
        help="Force 3-phase live migration (auto-enabled when source VM is powered on)",
    )
    cutover_group.add_argument(
        "--no-warm-cutover",
        action="store_true",
        help="Disable auto warm-cutover and run a single-pass copy",
    )
    p_mig.add_argument(
        "--keep-snapshot",
        action="store_true",
        help="Do not auto-delete migration snapshot on source ESXi after transfer",
    )
    p_mig.add_argument("--yes", action="store_true", help="Skip migration confirmation prompt")
    p_mig.set_defaults(func=cmd_migrate)

    p_stat = sub.add_parser("status", help="Show migration job states")
    p_stat.add_argument("--job-id", default=None)
    p_stat.set_defaults(func=cmd_status)

    p_cln = sub.add_parser("cleanup", help="Independent cleanup manager")
    mode_group = p_cln.add_mutually_exclusive_group(required=True)
    mode_group.add_argument("--dry-run", action="store_true", help="Preview eligible cleanup items")
    mode_group.add_argument("--execute", action="store_true", help="Execute cleanup after confirmation")
    p_cln.add_argument(
        "--mode",
        choices=[m.value for m in CleanupMode],
        default=CleanupMode.SELECTIVE.value,
    )
    p_cln.add_argument("--job-id", default=None, help="Target a specific migration job ID")
    p_cln.add_argument(
        "--scope",
        action="append",
        choices=[s.value for s in CleanupScope],
        default=None,
        help="Restrict cleanup scope (repeatable)",
    )
    p_cln.add_argument("--abandoned-hours", type=int, default=24)
    _add_connection_args(p_cln, required=False)
    p_cln.set_defaults(func=cmd_cleanup)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
