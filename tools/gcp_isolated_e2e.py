"""Isolated GCP-only E2E pool & runner for Dropbox Browser.

Reuses the shared ``sptmp2_network_computers`` Python SDK read-only (SSH,
direct worktree sync, JobClient, scheduler, GCP network/hydration/teardown
helpers) WITHOUT touching ``sptmp2``'s shared ``.ephemeral-workers.local.json``,
``coordination/state.json``, or ``sptmp2/Temp/``, and without running any local
(Mac-Pro) or LAN remote lanes.
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import getpass
import json
import math
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Sequence


REPO = Path(__file__).resolve().parents[1]
DEFAULT_DROPBOX_GCP_IMAGE = "sptmp2-e2e-ubuntu2404-node22-pw160-dropbox-v1"
DEFAULT_GCP_POOL_ROOT = REPO / "Temp" / "gcp-e2e"
DEFAULT_POLL_SECONDS = 2.0

# Explicit allowlist: machine_type -> (vcpus, ram_gb, est_hourly_usd_incl_disk, region_quota_metric)
GCP_MACHINE_SPECS: dict[str, tuple[int, int, float, str]] = {
    "c3-standard-4": (4, 16, 0.075, "C3_CPUS"),
    "c3-standard-8": (8, 32, 0.15, "C3_CPUS"),
}

# Spread up to 8 VMs evenly across us-east1 (4 VMs) and us-central1 (4 VMs),
# keeping each region <= 16 vCPUs on c3-standard-4 (regional C3_CPUS limit=24)
# and total <= 32 vCPUs (global CPUS_ALL_REGIONS limit=32) & <= 8 external IPs.
DEFAULT_8VM_ZONES: tuple[str, ...] = (
    "us-east1-b",
    "us-east1-c",
    "us-east1-d",
    "us-east1-b",
    "us-central1-a",
    "us-central1-b",
    "us-central1-c",
    "us-central1-f",
)

FALLBACK_ZONES_BY_REGION: dict[str, tuple[str, ...]] = {
    "us-east1": ("us-east1-b", "us-east1-c", "us-east1-d"),
    "us-central1": ("us-central1-a", "us-central1-b", "us-central1-c", "us-central1-f"),
    "us-east4": ("us-east4-a", "us-east4-b", "us-east4-c"),
    "us-west1": ("us-west1-a", "us-west1-b", "us-west1-c"),
}


class IsolatedGcpError(RuntimeError):
    """Actionable failure in the isolated GCP-only E2E runner."""


@dataclass(frozen=True)
class IsolatedGcpVm:
    nickname: str
    vm_name: str
    zone: str
    region: str
    external_ip: str
    internal_ip: str
    machine_type: str
    user: str
    repo: str
    vcpus: int
    ram_gb: int
    image: str
    created_at_utc: str
    expires_at_utc: str

    def to_ssh_target(self, ssh_module: Any, *, identity_file: Path, known_hosts: Path) -> Any:
        return ssh_module.SshTarget(
            host=self.external_ip,
            user=self.user,
            nickname=self.nickname,
            label=self.nickname,
            remote_os="Ubuntu",
            ssh_auth="key",
            identity_file=str(identity_file),
            strict_host_key_checking="accept-new",
            known_hosts_file=str(known_hosts),
        )


def _region_from_zone(zone: str) -> str:
    parts = zone.strip().rsplit("-", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise IsolatedGcpError(f"invalid GCP zone: {zone!r}")
    return parts[0]


def choose_machine_type(requested: str | None, count: int) -> str:
    if requested:
        mt = requested.strip()
        if mt not in GCP_MACHINE_SPECS:
            raise IsolatedGcpError(
                f"unsupported GCP machine type {mt!r}; supported: {', '.join(sorted(GCP_MACHINE_SPECS))}"
            )
        return mt
    # Auto-pick c3-standard-4 when >4 VMs are requested so 8 VMs fit within the
    # 32-vCPU global CPUS_ALL_REGIONS quota.
    return "c3-standard-4" if count > 4 else "c3-standard-8"


def verify_isolated_preflight(
    gcp_workers: Any,
    *,
    gcp_project: str,
    count: int,
    zones: Sequence[str],
    machine_type: str,
    max_run_duration_seconds: int,
    max_budget_usd: float,
) -> dict[str, Any]:
    if machine_type not in GCP_MACHINE_SPECS:
        raise IsolatedGcpError(f"unsupported machine type: {machine_type!r}")
    vcpus_per_vm, ram_gb_per_vm, hourly_usd, quota_metric = GCP_MACHINE_SPECS[machine_type]
    if count < 1 or count > 8:
        raise IsolatedGcpError(f"requested GCP machine count {count} outside allowed range 1..8")
    if max_run_duration_seconds < 300 or max_run_duration_seconds > gcp_workers.DEFAULT_MAX_RUN_DURATION_SECONDS:
        raise IsolatedGcpError(
            f"max_run_duration_seconds {max_run_duration_seconds} must be 300..{gcp_workers.DEFAULT_MAX_RUN_DURATION_SECONDS}"
        )
    if not math.isfinite(max_budget_usd) or max_budget_usd <= 0:
        raise IsolatedGcpError(f"max_budget_usd must be positive, got {max_budget_usd!r}")

    effective_zones = gcp_workers.resolve_effective_zones(zones, count)

    auth_list = gcp_workers._gcloud_json(["auth", "list"]) or []
    active_accounts = [a["account"] for a in auth_list if a.get("status") == "ACTIVE"]
    if not active_accounts:
        raise IsolatedGcpError("no active gcloud account configured")

    billing = gcp_workers._gcloud_json(["billing", "projects", "describe", gcp_project]) or {}
    if not billing.get("billingEnabled"):
        raise IsolatedGcpError(f"billing is not enabled on GCP project {gcp_project!r}")

    existing_managed = gcp_workers.list_managed_instances(gcp_project=gcp_project)
    active_managed = [
        item for item in existing_managed
        if str(item.get("status") or "").upper() not in {"TERMINATED", "STOPPING"}
    ]

    # Budget check across this pool + any already-active managed VMs.
    existing_hourly = 0.0
    for item in active_managed:
        mtype = str(item.get("machineType", "")).rsplit("/", 1)[-1]
        existing_hourly += GCP_MACHINE_SPECS.get(mtype, (8, 32, 0.15, "C3_CPUS"))[2]
    worst_case_usd = round(
        (existing_hourly + count * hourly_usd) * (max_run_duration_seconds / 3600.0),
        4,
    )
    if worst_case_usd > max_budget_usd:
        raise IsolatedGcpError(
            f"worst-case gross spend estimate ${worst_case_usd:.2f} for {count} {machine_type} VM(s) "
            f"(+{len(active_managed)} existing) exceeds budget cap ${max_budget_usd:.2f}"
        )

    proj_info = gcp_workers._gcloud_json(["compute", "project-info", "describe", f"--project={gcp_project}"]) or {}
    proj_quotas = {q["metric"]: (float(q["limit"]), float(q["usage"])) for q in proj_info.get("quotas", [])}
    global_cpu_lim, global_cpu_use = proj_quotas.get("CPUS_ALL_REGIONS", (0.0, 0.0))
    needed_vcpus = count * vcpus_per_vm
    if global_cpu_lim - global_cpu_use < needed_vcpus:
        raise IsolatedGcpError(
            f"insufficient global CPUS_ALL_REGIONS quota: need {needed_vcpus}, "
            f"available {global_cpu_lim - global_cpu_use:.1f} (limit {global_cpu_lim:.1f}, usage {global_cpu_use:.1f})"
        )
    addr_lim, addr_use = proj_quotas.get("IN_USE_ADDRESSES", (0.0, 0.0))
    if addr_lim > 0 and addr_lim - addr_use < count:
        raise IsolatedGcpError(
            f"insufficient global IN_USE_ADDRESSES quota: need {count}, "
            f"available {addr_lim - addr_use:.1f} (limit {addr_lim:.1f}, usage {addr_use:.1f})"
        )

    needed_by_region: dict[str, tuple[int, int]] = {}
    for zone in effective_zones:
        region = _region_from_zone(zone)
        prev_vcpus, prev_vms = needed_by_region.get(region, (0, 0))
        needed_by_region[region] = (prev_vcpus + vcpus_per_vm, prev_vms + 1)

    region_quotas: dict[str, dict[str, Any]] = {}
    for region, (need_vcpus, need_vms) in needed_by_region.items():
        reg_info = gcp_workers._gcloud_json(["compute", "regions", "describe", region, f"--project={gcp_project}"]) or {}
        qmap = {q["metric"]: (float(q["limit"]), float(q["usage"])) for q in reg_info.get("quotas", [])}
        lim, use = qmap.get(quota_metric, (0.0, 0.0))
        if lim - use < need_vcpus:
            raise IsolatedGcpError(
                f"insufficient {quota_metric} quota in {region}: need {need_vcpus}, "
                f"available {lim - use:.1f} (limit {lim:.1f}, usage {use:.1f})"
            )
        r_addr_lim, r_addr_use = qmap.get("IN_USE_ADDRESSES", (0.0, 0.0))
        if r_addr_lim > 0 and r_addr_lim - r_addr_use < need_vms:
            raise IsolatedGcpError(
                f"insufficient IN_USE_ADDRESSES quota in {region}: need {need_vms}, "
                f"available {r_addr_lim - r_addr_use:.1f}"
            )
        region_quotas[region] = {
            "metric": quota_metric,
            "limit": lim,
            "usage": use,
            "needed_vcpus": need_vcpus,
            "needed_vms": need_vms,
        }

    return {
        "active_account": active_accounts[0],
        "gcp_project": gcp_project,
        "machine_type": machine_type,
        "vcpus_per_vm": vcpus_per_vm,
        "ram_gb_per_vm": ram_gb_per_vm,
        "hourly_usd_per_vm": hourly_usd,
        "effective_zones": effective_zones,
        "existing_active_managed_vms": len(active_managed),
        "global_cpus_limit": global_cpu_lim,
        "global_cpus_usage": global_cpu_use,
        "needed_vcpus": needed_vcpus,
        "region_quotas": region_quotas,
        "worst_case_gross_usd": worst_case_usd,
        "max_budget_usd": max_budget_usd,
    }


def _create_spot_vm_isolated(
    gcp_workers: Any,
    *,
    gcp_project: str,
    vm_name: str,
    zone: str,
    machine_type: str,
    image: str,
    vpc_name: str,
    worker_tag: str,
    boot_disk_gb: int,
    boot_disk_type: str,
    max_run_duration_seconds: int,
    user: str,
    ssh_public_key: str,
    labels: dict[str, str],
) -> dict[str, Any]:
    if machine_type not in GCP_MACHINE_SPECS:
        raise IsolatedGcpError(f"unsupported machine type: {machine_type!r}")
    if max_run_duration_seconds < 300 or max_run_duration_seconds > gcp_workers.DEFAULT_MAX_RUN_DURATION_SECONDS:
        raise IsolatedGcpError(f"invalid max_run_duration_seconds: {max_run_duration_seconds}")

    ssh_keys_fd, ssh_keys_path = tempfile.mkstemp(prefix="dbb-gcp-ssh-keys-", suffix=".txt")
    try:
        with os.fdopen(ssh_keys_fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(f"{user}:{ssh_public_key}\n")
        label_str = ",".join(f"{k}={gcp_workers._sanitize_label(v)}" for k, v in labels.items())
        cmd = [
            "compute", "instances", "create", vm_name,
            f"--project={gcp_project}",
            f"--zone={zone}",
            f"--machine-type={machine_type}",
            "--provisioning-model=SPOT",
            "--instance-termination-action=DELETE",
            f"--max-run-duration={int(max_run_duration_seconds)}s",
            "--no-service-account",
            "--no-scopes",
            f"--network={vpc_name}",
            f"--tags={worker_tag}",
            f"--boot-disk-type={boot_disk_type}",
            f"--boot-disk-size={int(boot_disk_gb)}GB",
            "--boot-disk-auto-delete",
            "--metadata=block-project-ssh-keys=TRUE,enable-oslogin=FALSE",
            f"--metadata-from-file=ssh-keys={ssh_keys_path}",
            f"--labels={label_str}",
            f"--image={image}",
            f"--image-project={gcp_project}",
            "--format=json",
        ]
        res = gcp_workers._run_gcloud(cmd, timeout=180, check=True)
        created = json.loads(res.stdout)
        return created[0] if isinstance(created, list) else created
    finally:
        Path(ssh_keys_path).unlink(missing_ok=True)


def _create_spot_vm_with_fallback(
    gcp_workers: Any,
    *,
    preferred_zone: str,
    **kwargs: Any,
) -> tuple[str, dict[str, Any]]:
    region = _region_from_zone(preferred_zone)
    candidates = [preferred_zone] + [
        z for z in FALLBACK_ZONES_BY_REGION.get(region, ()) if z != preferred_zone
    ]
    last_exc: Exception | None = None
    for zone in candidates:
        try:
            return zone, _create_spot_vm_isolated(gcp_workers, zone=zone, **kwargs)
        except Exception as exc:  # noqa: BLE001
            text = str(exc)
            if any(marker in text for marker in ("ZONE_RESOURCE_POOL_EXHAUSTED", "stockout", "does not have enough resources")):
                last_exc = exc
                continue
            raise
    raise IsolatedGcpError(f"Spot capacity unavailable across {candidates}: {last_exc}")


def spin_up_isolated_pool(
    shared: Any,
    *,
    count: int,
    machine_type: str | None = None,
    gcp_project: str | None = None,
    image: str = DEFAULT_DROPBOX_GCP_IMAGE,
    zones: Sequence[str] = DEFAULT_8VM_ZONES,
    max_run_duration_seconds: int = 3600,
    max_budget_usd: float = 2.00,
    pool_id: str | None = None,
) -> dict[str, Any]:
    gcp_workers = shared.gcp_workers
    resolved_project = gcp_project or gcp_workers.DEFAULT_GCP_PROJECT
    resolved_mt = choose_machine_type(machine_type, count)
    ssh_user = getpass.getuser()
    resolved_pool_id = gcp_workers._sanitize_label(pool_id or f"dbb{uuid.uuid4().hex[:6]}")
    remote_repo = f"/home/{ssh_user}/dev/dropbox_browser"

    t0 = time.monotonic()
    preflight = verify_isolated_preflight(
        gcp_workers,
        gcp_project=resolved_project,
        count=count,
        zones=zones,
        machine_type=resolved_mt,
        max_run_duration_seconds=max_run_duration_seconds,
        max_budget_usd=max_budget_usd,
    )
    t_pre = time.monotonic()

    network = gcp_workers.ensure_restricted_network(gcp_project=resolved_project)
    t_net = time.monotonic()

    key_path = gcp_workers.ensure_gcp_ssh_key()
    pub_key = gcp_workers.read_ssh_public_key(key_path)

    pool_dir = DEFAULT_GCP_POOL_ROOT / resolved_pool_id
    pool_dir.mkdir(parents=True, exist_ok=True)
    known_hosts = pool_dir / "known_hosts"
    known_hosts.touch(mode=0o600)

    target_head = gcp_workers._git_output(REPO, ["rev-parse", "HEAD"])
    try:
        target_branch = gcp_workers._git_output(REPO, ["symbolic-ref", "--quiet", "--short", "HEAD"]) or None
    except Exception:  # noqa: BLE001
        target_branch = None
    try:
        clone_url = gcp_workers._git_output(REPO, ["remote", "get-url", "origin"])
    except Exception:  # noqa: BLE001
        clone_url = None
    gh_key = (
        Path(os.environ["SPTMP2_GIT_SSH_KEY"])
        if os.environ.get("SPTMP2_GIT_SSH_KEY")
        else Path.home() / ".ssh" / "id_ed25519_github"
    ).expanduser()

    vcpus_per_vm = int(preflight["vcpus_per_vm"])
    ram_gb_per_vm = int(preflight["ram_gb_per_vm"])
    effective_zones = list(preflight["effective_zones"])
    now_utc = dt.datetime.now(dt.timezone.utc)
    expires_at_utc = (now_utc + dt.timedelta(seconds=max_run_duration_seconds)).isoformat().replace("+00:00", "Z")

    print(
        f"gcp-only: creating {count} {resolved_mt} Spot VM(s) (pool {resolved_pool_id}, "
        f"zones={effective_zones}, image={image})...",
        flush=True,
    )

    vms: list[IsolatedGcpVm] = []
    per_vm_timings: dict[str, dict[str, Any]] = {}
    try:
        with gcp_workers._sigterm_as_interrupt():
            t_create = time.monotonic()
            with concurrent.futures.ThreadPoolExecutor(max_workers=count) as pool:
                futs = {}
                for idx in range(1, count + 1):
                    nickname = f"gcp-{resolved_pool_id}-{idx}"
                    vm_name = f"{gcp_workers.VM_NAME_PREFIX}{resolved_pool_id}-{idx}"
                    zone = effective_zones[idx - 1]
                    fut = pool.submit(
                        _create_spot_vm_with_fallback,
                        gcp_workers,
                        preferred_zone=zone,
                        gcp_project=resolved_project,
                        vm_name=vm_name,
                        machine_type=resolved_mt,
                        image=image,
                        vpc_name=gcp_workers.DEFAULT_VPC_NAME,
                        worker_tag=gcp_workers.DEFAULT_WORKER_TAG,
                        boot_disk_gb=gcp_workers.DEFAULT_BOOT_DISK_GB,
                        boot_disk_type=gcp_workers.DEFAULT_BOOT_DISK_TYPE,
                        max_run_duration_seconds=max_run_duration_seconds,
                        user=ssh_user,
                        ssh_public_key=pub_key,
                        labels={
                            "managed-by": gcp_workers.MANAGED_BY_LABEL,
                            "pool-id": resolved_pool_id,
                            "project-scope": "dropbox_browser",
                        },
                    )
                    futs[fut] = (idx, nickname, vm_name)

                created_by_idx: dict[int, IsolatedGcpVm] = {}
                for fut in concurrent.futures.as_completed(futs):
                    idx, nickname, vm_name = futs[fut]
                    actual_zone, vm_json = fut.result()
                    ext_ip, int_ip = gcp_workers._extract_ips(vm_json)
                    created_by_idx[idx] = IsolatedGcpVm(
                        nickname=nickname,
                        vm_name=vm_name,
                        zone=actual_zone,
                        region=_region_from_zone(actual_zone),
                        external_ip=ext_ip,
                        internal_ip=int_ip,
                        machine_type=resolved_mt,
                        user=ssh_user,
                        repo=remote_repo,
                        vcpus=vcpus_per_vm,
                        ram_gb=ram_gb_per_vm,
                        image=image,
                        created_at_utc=now_utc.isoformat().replace("+00:00", "Z"),
                        expires_at_utc=expires_at_utc,
                    )
                vms = [created_by_idx[i] for i in sorted(created_by_idx)]
            vm_create_s = round(time.monotonic() - t_create, 2)
            print(f"gcp-only: created {len(vms)} VM(s) in {vm_create_s:.1f}s; waiting for SSH...", flush=True)

            t_ssh = time.monotonic()
            with concurrent.futures.ThreadPoolExecutor(max_workers=count) as pool:
                ssh_futs = {
                    pool.submit(
                        gcp_workers._wait_for_ssh,
                        host=vm.external_ip,
                        user=vm.user,
                        identity_file=key_path,
                        known_hosts=known_hosts,
                        deadline_seconds=120,
                    ): vm
                    for vm in vms
                }
                for fut in concurrent.futures.as_completed(ssh_futs):
                    vm = ssh_futs[fut]
                    per_vm_timings.setdefault(vm.nickname, {})["ssh_ready_seconds"] = fut.result()
            ssh_ready_s = round(time.monotonic() - t_ssh, 2)
            print(f"gcp-only: SSH ready on all {len(vms)} VM(s) in {ssh_ready_s:.1f}s; hydrating repo...", flush=True)

            t_hyd = time.monotonic()
            with concurrent.futures.ThreadPoolExecutor(max_workers=count) as pool:
                hyd_futs = {}
                for vm in vms:
                    gw_inst = gcp_workers.GcpWorkerInstance(
                        nickname=vm.nickname,
                        vm_name=vm.vm_name,
                        zone=vm.zone,
                        region=vm.region,
                        external_ip=vm.external_ip,
                        internal_ip=vm.internal_ip,
                        machine_type=vm.machine_type,
                        user=vm.user,
                        repo=vm.repo,
                        slots=1,
                        vcpus=vm.vcpus,
                        ram_gb=vm.ram_gb,
                        created_at_utc=vm.created_at_utc,
                        expires_at_utc=vm.expires_at_utc,
                        image=vm.image,
                    )
                    hyd_futs[pool.submit(
                        gcp_workers._hydrate_worker_repo,
                        worker=gw_inst,
                        identity_file=key_path,
                        known_hosts=known_hosts,
                        local_repo=REPO,
                        target_head=target_head,
                        target_branch=target_branch,
                        git_clone_url=clone_url,
                        github_key_path=gh_key,
                    )] = vm
                for fut in concurrent.futures.as_completed(hyd_futs):
                    vm = hyd_futs[fut]
                    per_vm_timings.setdefault(vm.nickname, {}).update(fut.result())
            hydrate_s = round(time.monotonic() - t_hyd, 2)
            print(f"gcp-only: hydrated all {len(vms)} VM(s) in {hydrate_s:.1f}s", flush=True)

            pool_file = pool_dir / "pool.json"
            record = {
                "format": "dropbox-browser-isolated-gcp-pool-v1",
                "pool_id": resolved_pool_id,
                "gcp_project": resolved_project,
                "machine_type": resolved_mt,
                "image": image,
                "identity_file": str(key_path),
                "known_hosts": str(known_hosts),
                "pool_dir": str(pool_dir),
                "pool_file": str(pool_file),
                "created_at_utc": now_utc.isoformat().replace("+00:00", "Z"),
                "expires_at_utc": expires_at_utc,
                "vms": [asdict(vm) for vm in vms],
                "preflight": preflight,
                "network": network,
                "timings": {
                    "preflight_seconds": round(t_pre - t0, 2),
                    "network_seconds": round(t_net - t_pre, 2),
                    "vm_create_seconds": vm_create_s,
                    "ssh_ready_seconds": ssh_ready_s,
                    "hydrate_seconds": hydrate_s,
                    "total_up_seconds": round(time.monotonic() - t0, 2),
                    "per_vm": per_vm_timings,
                },
            }
            pool_file.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
            return record
    except BaseException:
        with gcp_workers._defer_signals_for_teardown():
            try:
                gcp_workers.delete_managed_instances(
                    gcp_project=resolved_project,
                    pool_id=resolved_pool_id,
                )
            except Exception:  # noqa: BLE001
                pass
            shutil.rmtree(pool_dir, ignore_errors=True)
        raise


def load_pool_record(pool_file: Path) -> dict[str, Any]:
    path = pool_file.expanduser().resolve()
    if not path.is_file():
        raise IsolatedGcpError(f"pool file not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("format") != "dropbox-browser-isolated-gcp-pool-v1":
        raise IsolatedGcpError(f"unrecognized isolated pool file format: {path}")
    return data


def tear_down_isolated_pool(shared: Any, pool_record: dict[str, Any]) -> dict[str, Any]:
    gcp_workers = shared.gcp_workers
    gcp_project = str(pool_record["gcp_project"])
    pool_id = str(pool_record["pool_id"])
    vms = [IsolatedGcpVm(**item) for item in pool_record.get("vms", [])]
    explicit_targets = [(vm.vm_name, vm.zone) for vm in vms]
    vm_names = {vm.vm_name for vm in vms}
    disk_prefix = f"{gcp_workers.VM_NAME_PREFIX}{gcp_workers._sanitize_label(pool_id)}-"

    with gcp_workers._defer_signals_for_teardown():
        raw = gcp_workers.delete_managed_instances(
            gcp_project=gcp_project,
            pool_id=pool_id,
            instances=explicit_targets if explicit_targets else None,
        )
        # Filter remaining disks strictly to OUR pool so sibling pools (e.g. osphoto)
        # never trigger false-positive incomplete-teardown errors.
        own_remaining_disks = [
            d for d in raw.get("remaining_matching_disks", [])
            if d in vm_names or str(d).startswith(disk_prefix)
        ]
        own_remaining_vms = list(raw.get("remaining_managed_instances", []))
        clean = not raw.get("errors") and not own_remaining_vms and not own_remaining_disks
        pool_dir = Path(str(pool_record.get("pool_dir") or ""))
        if clean and pool_dir.is_dir():
            pool_file = pool_dir / "pool.json"
            if pool_file.is_file():
                pool_file.unlink(missing_ok=True)
            known_hosts = pool_dir / "known_hosts"
            if known_hosts.is_file():
                known_hosts.unlink(missing_ok=True)
        out = {
            "pool_id": pool_id,
            "deleted": raw.get("deleted", []),
            "errors": raw.get("errors", []),
            "remaining_pool_instances": own_remaining_vms,
            "remaining_pool_disks": own_remaining_disks,
            "teardown_seconds": raw.get("teardown_seconds", 0.0),
            "clean": clean,
        }
        print(
            f"gcp-only: teardown pool {pool_id}: deleted={len(out['deleted'])} "
            f"clean={clean} ({out['teardown_seconds']:.1f}s)",
            flush=True,
        )
        if not clean:
            raise IsolatedGcpError(f"GCP pool teardown incomplete: {json.dumps(out)}")
        return out


def sync_pool_worktrees(
    shared: Any,
    pool_record: dict[str, Any],
    *,
    publish_mode: str = "auto",
    force_reset: bool = False,
) -> Any:
    vms = [IsolatedGcpVm(**item) for item in pool_record["vms"]]
    identity_file = Path(pool_record["identity_file"])
    known_hosts = Path(pool_record["known_hosts"])
    ssh = shared.ssh.SshClient(auth=None, connect_timeout=15)
    targets = [
        shared.direct_sync.WorkerSyncTarget(
            name=vm.nickname,
            target=vm.to_ssh_target(shared.ssh, identity_file=identity_file, known_hosts=known_hosts),
            remote_repo=vm.repo,
            scp_repo=vm.repo,
            git="git",
            command_prefix='export PATH="/usr/local/bin:/usr/bin:/bin:$PATH"',
        )
        for vm in vms
    ]
    t0 = time.monotonic()
    res = shared.direct_sync.synchronize_workers(
        ssh,
        REPO,
        targets,
        publish_mode=publish_mode,
        force_reset=force_reset,
        max_parallel=max(1, len(targets)),
        timeout=300,
    )
    print(f"gcp-only: synced worktree to {len(targets)} VM(s) in {time.monotonic() - t0:.1f}s", flush=True)
    return res


def _build_lane_script(
    shared: Any,
    *,
    repo_path: str,
    specs: Sequence[str],
    remote_dir: str,
    job_id: str,
    lane_index: int,
) -> str:
    quote = shared.ssh.shell_quote
    spec_args = " ".join(quote(s) for s in specs)
    stdout_path = quote(f"{remote_dir}/stdout.log")
    result_path = quote(f"{remote_dir}/result.json")
    spec_tsv_path = quote(f"{remote_dir}/spec_results.tsv")
    output_dir = quote(f"{remote_dir}/test-results")
    playwright_port = 8010 + (lane_index * 100)
    return "\n".join(
        [
            "set -e",
            'export PATH="/usr/local/bin:/usr/bin:/bin:$PATH"',
            "export DROPBOX_BROWSER_E2E_DISTRIBUTED=1",
            f"export DROPBOX_BROWSER_E2E_LANE_INDEX={lane_index}",
            f"export PLAYWRIGHT_PORT={playwright_port}",
            f"cd {quote(repo_path)}",
            f"mkdir -p {quote(remote_dir)} {output_dir}",
            f": > {stdout_path}",
            f": > {spec_tsv_path}",
            "set +e",
            "overall=0",
            f"for spec in {spec_args}; do",
            "  t0=$(python3 -c 'import time; print(f\"{time.monotonic():.3f}\")')",
            f"  printf '\\n=== START %s (lane_index=%s port=%s) ===\\n' \"$spec\" \"$DROPBOX_BROWSER_E2E_LANE_INDEX\" \"$PLAYWRIGHT_PORT\" >> {stdout_path}",
            f"  npx playwright test \"$spec\" --reporter=line --output={output_dir} >> {stdout_path} 2>&1",
            "  code=$?",
            "  t1=$(python3 -c 'import time; print(f\"{time.monotonic():.3f}\")')",
            "  dur=$(python3 -c \"print(f'{float('$t1') - float('$t0'):.3f}')\")",
            f"  printf '%s\\t%s\\t%s\\n' \"$spec\" \"$code\" \"$dur\" >> {spec_tsv_path}",
            f"  printf '=== END %s exit=%s duration=%ss ===\\n' \"$spec\" \"$code\" \"$dur\" >> {stdout_path}",
            "  if test $code -ne 0; then",
            "    overall=$code",
            f"    find {output_dir} -name 'error-context.md' -type f 2>/dev/null | head -n 5 | while IFS= read -r f; do printf '\\n=== ERROR_CONTEXT %s ===\\n' \"$f\" >> {stdout_path}; head -n 120 \"$f\" >> {stdout_path}; done",
            "  fi",
            "done",
            "python3 - "
            + quote(f"{remote_dir}/spec_results.tsv")
            + " "
            + quote(f"{remote_dir}/result.json")
            + " "
            + quote(job_id)
            + " \"$overall\" <<'PYEOF'",
            "import json, sys",
            "tsv_path, out_path, job_id, overall = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])",
            "specs = []",
            "with open(tsv_path, encoding='utf-8') as fh:",
            "    for line in fh:",
            "        parts = line.rstrip('\\n').split('\\t')",
            "        if len(parts) == 3:",
            "            specs.append({'spec': parts[0], 'exit_code': int(parts[1]), 'duration_s': float(parts[2])})",
            "payload = {'format': 'dropbox-browser-gcp-lane-v1', 'job_id': job_id, 'exit_code': overall, 'specs': specs}",
            "with open(out_path, 'w', encoding='utf-8') as fh:",
            "    json.dump(payload, fh, indent=2)",
            "PYEOF",
            "exit $overall",
        ]
    )


def _run_one_lane(
    shared: Any,
    ssh: Any,
    *,
    vm: IsolatedGcpVm,
    identity_file: Path,
    known_hosts: Path,
    lane_id: str,
    lane_index: int,
    specs: tuple[str, ...],
    run_id: str,
    local_dir: Path,
    keep_remote: bool,
) -> dict[str, Any]:
    target = vm.to_ssh_target(shared.ssh, identity_file=identity_file, known_hosts=known_hosts)
    client = shared.jobs.JobClient(ssh)
    job_id = f"{lane_id}-{uuid.uuid4().hex[:6]}"
    remote_dir = f"{vm.repo.rstrip('/')}/Temp/gcp-e2e/{run_id}/{lane_id}"
    local_dir.mkdir(parents=True, exist_ok=True)
    script = _build_lane_script(
        shared,
        repo_path=vm.repo,
        specs=specs,
        remote_dir=remote_dir,
        job_id=job_id,
        lane_index=lane_index,
    )
    started = time.monotonic()
    handle = client.start(target, job_id, script, run_id=run_id, remote_dir=remote_dir, local_dir=local_dir)
    while True:
        status, detail = client.poll(handle)
        if status == shared.jobs.JobPollStatus.RUNNING:
            time.sleep(DEFAULT_POLL_SECONDS)
            continue
        duration = round(time.monotonic() - started, 2)
        if status != shared.jobs.JobPollStatus.RESULT:
            if not keep_remote:
                client.cleanup(handle)
            return {
                "lane_id": lane_id,
                "vm": vm.vm_name,
                "zone": vm.zone,
                "lane_index": lane_index,
                "passed": False,
                "duration_s": duration,
                "detail": detail or str(status),
                "specs": [{"spec": s, "exit_code": -1, "duration_s": 0.0} for s in specs],
                "local_dir": str(local_dir),
            }
        try:
            payload = client.retrieve(handle, names=("result.json", "stdout.log"), local_dir=local_dir)
        except Exception as exc:  # noqa: BLE001
            if not keep_remote:
                client.cleanup(handle)
            return {
                "lane_id": lane_id,
                "vm": vm.vm_name,
                "zone": vm.zone,
                "lane_index": lane_index,
                "passed": False,
                "duration_s": duration,
                "detail": f"retrieve failed: {exc}",
                "specs": [{"spec": s, "exit_code": -1, "duration_s": 0.0} for s in specs],
                "local_dir": str(local_dir),
            }
        if not keep_remote:
            client.cleanup(handle)
        code = int(payload.get("exit_code", 1)) if isinstance(payload, dict) else 1
        spec_rows = payload.get("specs", []) if isinstance(payload, dict) else []
        return {
            "lane_id": lane_id,
            "vm": vm.vm_name,
            "zone": vm.zone,
            "lane_index": lane_index,
            "passed": code == 0,
            "duration_s": duration,
            "detail": f"exit {code}",
            "specs": spec_rows,
            "local_dir": str(local_dir),
        }


def run_specs_on_pool(
    shared: Any,
    pool_record: dict[str, Any],
    *,
    specs: Sequence[Path],
    lanes_per_vm: int,
    timings: dict[str, float],
    keep_remote: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    vms = [IsolatedGcpVm(**item) for item in pool_record["vms"]]
    if lanes_per_vm < 1 or lanes_per_vm > 4:
        raise IsolatedGcpError(f"lanes_per_vm must be 1..4, got {lanes_per_vm}")

    bins: list[Any] = []
    lane_meta: dict[str, tuple[IsolatedGcpVm, int]] = {}
    for vm_idx, vm in enumerate(vms, start=1):
        for slot in range(lanes_per_vm):
            lane_id = f"vm{vm_idx}-slot{slot + 1}"
            lane_meta[lane_id] = (vm, slot)
            bins.append(
                shared.schedule.LaneBin(
                    lane_id,
                    weight=1.0,
                    execution="remote",
                    label=f"{vm.nickname} slot {slot + 1}",
                    meta={"capacity": 1.0, "topology_key": f"{vm.machine_type}:{lanes_per_vm}"},
                )
            )

    rel_specs = [spec.relative_to(REPO).as_posix() for spec in specs]
    # LPT greedy bin-packing on known spec durations keeps all lanes balanced even
    # across 8 or 16 lanes (where exact search is exponential).
    units = [
        shared.schedule.WorkUnit(rel, size=float(timings.get(rel, 20.0)))
        for rel in rel_specs
    ]
    sorted_units = sorted(units, key=lambda u: (-u.size, u.id))
    bin_loads = {b.lane_id: 0.0 for b in bins}
    bin_specs: dict[str, list[str]] = {b.lane_id: [] for b in bins}
    for unit in sorted_units:
        chosen = min(bins, key=lambda b: (bin_loads[b.lane_id], len(bin_specs[b.lane_id]), b.lane_id))
        bin_specs[chosen.lane_id].append(unit.id)
        bin_loads[chosen.lane_id] += unit.size

    active_lanes = [(b.lane_id, tuple(bin_specs[b.lane_id])) for b in bins if bin_specs[b.lane_id]]
    print(
        f"gcp-only plan: {len(rel_specs)} spec(s) across {len(active_lanes)} lane(s) "
        f"on {len(vms)} VM(s) ({lanes_per_vm} lane(s)/VM)",
        flush=True,
    )
    for lane_id, lspecs in active_lanes:
        vm, slot = lane_meta[lane_id]
        est = bin_loads[lane_id]
        print(f"  {lane_id} ({vm.vm_name} {vm.zone}, slot={slot}): {len(lspecs)} spec(s), est={est:.1f}s", flush=True)

    if dry_run:
        return {"dry_run": True, "passed": True, "lanes": len(active_lanes)}

    run_id = f"run-{uuid.uuid4().hex[:8]}"
    run_dir = Path(str(pool_record["pool_dir"])) / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    identity_file = Path(pool_record["identity_file"])
    known_hosts = Path(pool_record["known_hosts"])
    ssh = shared.ssh.SshClient(auth=None, connect_timeout=15)

    t0 = time.monotonic()
    lane_results: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(active_lanes)) as executor:
        futs = {}
        for lane_id, lspecs in active_lanes:
            vm, slot = lane_meta[lane_id]
            futs[executor.submit(
                _run_one_lane,
                shared,
                ssh,
                vm=vm,
                identity_file=identity_file,
                known_hosts=known_hosts,
                lane_id=lane_id,
                lane_index=slot,
                specs=lspecs,
                run_id=run_id,
                local_dir=run_dir / lane_id,
                keep_remote=keep_remote,
            )] = lane_id

        for fut in concurrent.futures.as_completed(futs):
            lane_id = futs[fut]
            try:
                res = fut.result()
            except Exception as exc:  # noqa: BLE001
                vm, slot = lane_meta[lane_id]
                res = {
                    "lane_id": lane_id,
                    "vm": vm.vm_name,
                    "zone": vm.zone,
                    "lane_index": slot,
                    "passed": False,
                    "duration_s": round(time.monotonic() - t0, 2),
                    "detail": f"exception: {exc}",
                    "specs": [],
                    "local_dir": str(run_dir / lane_id),
                }
            lane_results.append(res)
            failed_specs = [s["spec"] for s in res.get("specs", []) if s.get("exit_code", 0) != 0]
            fail_note = f" failed={failed_specs}" if failed_specs else ""
            print(
                f"result: {res['lane_id']} ({res['vm']}): "
                f"{'PASSED' if res['passed'] else 'FAILED'} "
                f"({res['duration_s']:.1f}s; {res['detail']}){fail_note}",
                flush=True,
            )

    wall_s = round(time.monotonic() - t0, 2)
    lane_results.sort(key=lambda r: r["lane_id"])
    updated_timings = dict(timings)
    failed_specs_all: list[dict[str, Any]] = []
    passed_spec_count = 0
    for r in lane_results:
        for s in r.get("specs", []):
            if s.get("duration_s", 0) > 0:
                updated_timings[s["spec"]] = float(s["duration_s"])
            if s.get("exit_code", 1) == 0:
                passed_spec_count += 1
            else:
                failed_specs_all.append({
                    "lane_id": r["lane_id"],
                    "vm": r["vm"],
                    "zone": r["zone"],
                    "spec": s["spec"],
                    "exit_code": s.get("exit_code"),
                    "duration_s": s.get("duration_s"),
                    "log_path": str(Path(r["local_dir"]) / "stdout.log"),
                })

    all_passed = all(r["passed"] for r in lane_results) and len(lane_results) == len(active_lanes)
    summary = {
        "run_id": run_id,
        "pool_id": pool_record["pool_id"],
        "vm_count": len(vms),
        "lanes_per_vm": lanes_per_vm,
        "active_lanes": len(active_lanes),
        "total_specs": len(rel_specs),
        "passed_specs": passed_spec_count,
        "failed_specs": failed_specs_all,
        "wall_seconds": wall_s,
        "passed": all_passed,
        "run_dir": str(run_dir),
        "lanes": lane_results,
    }
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    summary["updated_timings"] = updated_timings
    print(
        f"gcp-only summary ({len(vms)} VMs x {lanes_per_vm} lane/VM): "
        f"{'PASSED' if all_passed else 'FAILED'} in {wall_s:.1f}s "
        f"({passed_spec_count}/{len(rel_specs)} specs passed; logs in {run_dir})",
        flush=True,
    )
    return summary
