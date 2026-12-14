#!/usr/bin/env python3
"""Thin declarative job-populating shim for Dropbox Browser distributed E2E.

All distributed execution behavior — topology resolution, availability/wake,
worker admission, keep-awake power guards, single-pass direct worktree sync,
lane expansion, run-scoped port allocation, staged remote launch/poll/retry,
artifact retrieval, lost-lane recovery, and work-stealing scheduling — lives
exclusively in ``sptmp2_network_computers`` (``network_computers.distributed_e2e``).

This shim owns only Dropbox Browser specifics:
- Playwright spec discovery under ``tests/e2e/``
- Work-unit population (cold-start size estimates and optional video group)
- ``DropboxBrowserAdapter`` (Playwright command/script construction and outcome
  interpretation)
- Product-specific worker preflight (``npx`` + ``@playwright/test``)
- Adaptive timing persistence and summary formatting
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Iterable, Sequence

try:
    from network_workers_bootstrap import BootstrapError, load_shared, remote_notes
except ModuleNotFoundError:  # package import from the repository test suite
    from tools.network_workers_bootstrap import BootstrapError, load_shared, remote_notes


REPO = Path(__file__).resolve().parents[1]
E2E_DIR = REPO / "tests" / "e2e"
DISTRIBUTION_STATE_ROOT = REPO / "sptmp2" / "e2e"
RUNS_ROOT = REPO / "Temp" / "remote-e2e"
TIMING_PATH = DISTRIBUTION_STATE_ROOT / "spec-timing.json"
ADAPTIVE_LEARNING_PATH = DISTRIBUTION_STATE_ROOT / "adaptive-schedule.json"
DEFAULT_POLL_SECONDS = 2.0
SUPPORTED_PLATFORMS = ("windows", "linux", "macos-intel")


class RunnerError(RuntimeError):
    """Actionable distributed-runner failure."""


def fail(message: str) -> None:
    raise RunnerError(message)


def is_supported_platform(platform: str) -> bool:
    return str(platform or "").strip().casefold() in SUPPORTED_PLATFORMS


def collect_specs(values: Iterable[str]) -> list[Path]:
    if values:
        specs: list[Path] = []
        for value in values:
            path = (REPO / value).resolve()
            if not path.is_file() or path.suffix != ".js" or E2E_DIR not in path.parents:
                fail(f"E2E spec must be a .js file under tests/e2e: {value}")
            specs.append(path)
    else:
        specs = sorted(E2E_DIR.glob("*.spec.js"))
    if not specs:
        fail("no E2E specs were found")
    return list(dict.fromkeys(specs))


def relative_spec(path: Path) -> str:
    return path.relative_to(REPO).as_posix()


def load_timings() -> dict[str, float]:
    if not TIMING_PATH.is_file():
        return {}
    try:
        payload = json.loads(TIMING_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {
        str(key): float(value)
        for key, value in payload.items()
        if isinstance(value, (int, float)) and value > 0
    }


def save_timings(values: dict[str, float]) -> None:
    TIMING_PATH.parent.mkdir(parents=True, exist_ok=True)
    TIMING_PATH.write_text(json.dumps(dict(sorted(values.items())), indent=2) + "\n", encoding="utf-8")


def _npx_command() -> str:
    return shutil.which("npx.cmd") or shutil.which("npx") or ("npx.cmd" if os.name == "nt" else "npx")


def _path_export(path_prefix: str) -> str:
    if not path_prefix:
        return ""
    return f"export PATH={shlex.quote(path_prefix)}:\"$PATH\"; "


def _is_video_heavy_spec(spec: Path) -> bool:
    return spec.name.casefold().startswith("video-")


def build_work_units(
    de2e: Any,
    specs: Sequence[Path],
    timings: dict[str, float],
    *,
    exclusive_video_group: bool = False,
) -> list[Any]:
    """Populate shared ``E2EWorkUnit`` items for Dropbox Browser Playwright specs."""
    units: list[Any] = []
    for spec in specs:
        rel = relative_spec(spec)
        est = timings.get(rel, max(2.0, spec.stat().st_size / 1024.0))
        group = "video" if (exclusive_video_group and _is_video_heavy_spec(spec)) else None
        units.append(
            de2e.E2EWorkUnit(
                unit_id=spec.stem,
                label=rel,
                estimated_seconds=est,
                exclusive_host_group=group,
                payload=spec,
            )
        )
    return units


class DropboxBrowserAdapter:
    """Declarative ``DistributedE2EAdapter`` shim for Dropbox Browser."""

    def __init__(self, de2e: Any, ssh_module: Any, *, keep_remote: bool = False) -> None:
        self.de2e = de2e
        self.ssh = ssh_module
        self.keep_remote = keep_remote

    def build_remote_job(self, ctx: Any) -> Any:
        spec: Path = ctx.unit.payload
        host = ctx.lane.host
        quote = self.ssh.shell_quote
        remote_dir = str(ctx.remote_dir)
        repo_path = host.remote_shell_path()
        safe_lane = ctx.lane.lane_id.replace("#", "-").replace("/", "_")
        # Repo-relative Playwright output dir works uniformly on Linux, macOS,
        # and Windows Git Bash (even when MSYS_NO_PATHCONV=1).
        pw_output_rel = f"Temp/remote-e2e/{ctx.run_id}/pw-{safe_lane}-{spec.stem}-try{ctx.attempt}"
        browser_export = (
            f"export DROPBOX_BROWSER_BROWSER_EXECUTABLE={quote(host.browser)}; "
            if host.browser
            else ""
        )
        stdout_path = quote(f"{remote_dir}/stdout.log")
        result_path = quote(f"{remote_dir}/result.json")
        started_path = quote(f"{remote_dir}/STARTED")
        pid_path = quote(f"{remote_dir}/JOB_PID")
        complete_path = quote(f"{remote_dir}/complete")
        cleanup_pw = "" if self.keep_remote else f"rm -rf {quote(pw_output_rel)} >/dev/null 2>&1 || true"
        rel_spec = relative_spec(spec)
        script_body = "\n".join(
            line
            for line in (
                "set -e",
                f"mkdir -p {quote(remote_dir)}",
                f"echo $$ > {pid_path}",
                f"touch {started_path}",
                (
                    _path_export(host.path_prefix)
                    + browser_export
                    + "export DROPBOX_BROWSER_E2E_DISTRIBUTED=1; "
                    + f"export DROPBOX_BROWSER_E2E_LANE_INDEX={max(0, int(ctx.lane.slot_index))}; "
                    + f"cd {quote(repo_path)}"
                ),
                f"mkdir -p {quote(pw_output_rel)}",
                "set +e",
                (
                    f"npx playwright test {quote(rel_spec)} --reporter=line "
                    f"--output={quote(pw_output_rel)} > {stdout_path} 2>&1"
                ),
                "rc=$?",
                cleanup_pw,
                (
                    f"printf '{{\"format\":\"dropbox-browser-distributed-e2e-v2\","
                    f"\"spec\":{json.dumps(rel_spec)},\"exit_code\":%s}}\\n' \"$rc\" > {result_path}"
                ),
                f"touch {complete_path}",
                "exit $rc",
            )
            if line
        )
        return self.de2e.RemoteJobSpec(
            script_body=script_body,
            remote_dir=remote_dir,
            local_dir=ctx.local_dir,
            required_artifacts=("result.json",),
            optional_artifacts=("stdout.log",),
            cleanup_remote=not self.keep_remote,
        )

    def build_local_job(self, ctx: Any) -> Any:
        spec: Path = ctx.unit.payload
        pw_output_dir = ctx.local_dir / f"pw-{spec.stem}"
        return self.de2e.LocalJobSpec(
            command=(
                _npx_command(),
                "playwright",
                "test",
                relative_spec(spec),
                "--reporter=line",
                f"--output={pw_output_dir}",
            ),
            cwd=REPO,
            env={
                **os.environ,
                "DROPBOX_BROWSER_E2E_DISTRIBUTED": "1",
                "DROPBOX_BROWSER_E2E_LANE_INDEX": str(max(0, int(ctx.lane.slot_index))),
            },
            local_dir=ctx.local_dir,
            stdout_path=ctx.local_dir / "stdout.log",
        )

    def interpret_remote_outcome(self, ctx: Any, exec_result: Any) -> Any:
        result_file = exec_result.local_dir / "result.json"
        stdout_file = exec_result.local_dir / "stdout.log"
        artifacts = {
            "result_json": str(result_file) if result_file.is_file() else None,
            "log": str(stdout_file) if stdout_file.is_file() else None,
        }
        if exec_result.state != "completed":
            return self.de2e.E2EUnitOutcome(
                unit_id=ctx.unit.unit_id,
                lane_id=ctx.lane.lane_id,
                host_id=ctx.lane.host.worker_id,
                execution="remote",
                passed=False,
                duration_seconds=exec_result.duration_seconds,
                exit_code=1,
                detail=exec_result.detail or f"remote execution {exec_result.state}",
                attempt=ctx.attempt,
                state=exec_result.state,
                artifacts=artifacts,
            )
        try:
            payload = json.loads(result_file.read_text(encoding="utf-8"))
            code = int(payload["exit_code"])
        except Exception as exc:  # noqa: BLE001 - fail closed on missing/corrupt receipt
            return self.de2e.E2EUnitOutcome(
                unit_id=ctx.unit.unit_id,
                lane_id=ctx.lane.lane_id,
                host_id=ctx.lane.host.worker_id,
                execution="remote",
                passed=False,
                duration_seconds=exec_result.duration_seconds,
                exit_code=1,
                detail=f"invalid remote result.json: {exc}",
                attempt=ctx.attempt,
                state="failed",
                artifacts=artifacts,
            )
        passed = code == 0
        return self.de2e.E2EUnitOutcome(
            unit_id=ctx.unit.unit_id,
            lane_id=ctx.lane.lane_id,
            host_id=ctx.lane.host.worker_id,
            execution="remote",
            passed=passed,
            duration_seconds=exec_result.duration_seconds,
            exit_code=code,
            detail=f"exit {code}",
            attempt=ctx.attempt,
            state="passed" if passed else "failed",
            artifacts=artifacts,
        )

    def interpret_local_outcome(self, ctx: Any, exec_result: Any) -> Any:
        spec: Path = ctx.unit.payload
        shutil.rmtree(ctx.local_dir / f"pw-{spec.stem}", ignore_errors=True)
        passed = exec_result.state == "completed" and int(exec_result.exit_code) == 0
        return self.de2e.E2EUnitOutcome(
            unit_id=ctx.unit.unit_id,
            lane_id=ctx.lane.lane_id,
            host_id=ctx.lane.host.worker_id,
            execution="local",
            passed=passed,
            duration_seconds=exec_result.duration_seconds,
            exit_code=int(exec_result.exit_code),
            detail=exec_result.detail or f"exit {exec_result.exit_code}",
            attempt=ctx.attempt,
            state="passed" if passed else ("cancelled" if exec_result.state == "cancelled" else "failed"),
            artifacts={"log": str(exec_result.stdout_path)},
        )


def dropbox_worker_preflight(ssh_module: Any, host: Any, ssh: Any) -> tuple[bool, str]:
    """Verify Dropbox Browser Playwright runtime prerequisites on a remote host."""
    target = host.target()
    repo_path = host.remote_shell_path()
    quote = ssh_module.shell_quote
    prefix = _path_export(host.path_prefix)
    try:
        res = ssh.run(
            target,
            f"{prefix}command -v npx >/dev/null 2>&1 || command -v npx.cmd >/dev/null 2>&1",
            timeout=30,
        )
        if res.returncode != 0:
            return False, "npx was not found on the configured remote PATH"
        res = ssh.run(
            target,
            f"{prefix}cd {quote(repo_path)} && test -d node_modules/@playwright/test",
            timeout=30,
        )
        if res.returncode != 0:
            return False, "Playwright dependencies are not installed in the remote checkout"
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[-800:]
    return True, "ready"


def coordination_owner(settings: dict[str, Any], args: argparse.Namespace) -> str:
    return str(
        getattr(args, "coord_owner", None)
        or os.environ.get("SPTMP2_COORD_OWNER")
        or settings.get("coord_owner")
        or ""
    ).strip()


def _validate_publish_source(publish_source: str, include_worktree: bool) -> None:
    source_mode = (publish_source or "auto").strip().lower()
    if source_mode == "origin":
        fail(
            "--publish-source origin is unsupported: direct worker synchronization "
            "never fetches or publishes origin; use the default local bundle path"
        )
    if source_mode not in {"auto", "local"}:
        fail("--publish-source must be auto or local; origin publication was removed")
    if not include_worktree:
        print(
            "note: --include-worktree is now the default compatibility behavior; "
            "all non-ignored Git-visible local dirt is synchronized",
            flush=True,
        )


def _load_shared_bindings(root: Path, package: Any) -> Any:
    return type(
        "SharedBindings",
        (),
        {
            "root": root,
            "package": package,
            "auth": __import__("network_computers.auth", fromlist=["resolve_auth"]),
            "availability": __import__("network_computers.availability", fromlist=["select_available_workers"]),
            "coordination": __import__("network_computers.coordination", fromlist=["coordination_store"]),
            "direct_sync": __import__("network_computers.direct_worktree_sync", fromlist=["inspect_local_repo"]),
            "adaptive": __import__("network_computers.adaptive_e2e", fromlist=["load_learning"]),
            "distributed_e2e": __import__("network_computers.distributed_e2e", fromlist=["run_distributed_session"]),
            "ssh": __import__("network_computers.ssh", fromlist=["SshClient"]),
        },
    )


def _claim_leases(
    shared: Any,
    hosts: Sequence[Any],
    *,
    owner: str,
    duration_seconds: float,
    grace_seconds: float,
    wait_for_release: bool,
    poll_seconds: float,
) -> tuple[list[Any], list[tuple[Any, str]]]:
    store = shared.coordination.coordination_store(root=shared.root)
    claimed: list[Any] = []
    leases: list[tuple[Any, str]] = []
    for host in hosts:
        while True:
            try:
                lease = store.claim(
                    [host.nickname],
                    owner=owner,
                    duration_seconds=duration_seconds,
                    grace_seconds=grace_seconds,
                    reason="Dropbox Browser distributed E2E",
                )
                leases.append((host, str(lease["lease_id"])))
                claimed.append(host)
                print(
                    f"coordination: claimed {host.nickname} for {duration_seconds:.0f}s "
                    f"(lease {lease['lease_id']})",
                    flush=True,
                )
                break
            except Exception as exc:  # noqa: BLE001
                conflicts = getattr(exc, "conflicts", None)
                if not wait_for_release or not conflicts:
                    print(
                        f"remote worker skipped: {host.label}: coordination claim failed: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )
                    break
                time.sleep(max(0.1, float(poll_seconds)))
    return claimed, leases


def _release_leases(shared: Any, leases: Sequence[tuple[Any, str]], *, owner: str, reason: str) -> None:
    if not leases:
        return
    store = shared.coordination.coordination_store(root=shared.root)
    for host, lease_id in leases:
        try:
            store.release(lease_id, owner=owner, reason=reason)
            print(f"coordination: released {host.nickname} ({lease_id})", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(
                f"coordination warning: could not release {host.nickname} ({lease_id}): {exc}",
                file=sys.stderr,
                flush=True,
            )


def run(args: argparse.Namespace) -> int:
    specs = collect_specs(args.spec)
    settings = remote_notes()
    local_config = settings.get("local") if isinstance(settings.get("local"), dict) else {}
    local_enabled = bool(local_config.get("enabled", True)) and not bool(getattr(args, "no_local", False))
    require_remote = args.mode != "local" or bool(args.require_remote)

    _validate_publish_source(args.publish_source, args.include_worktree)

    if args.mode == "local" and not local_enabled:
        fail("--mode local cannot be combined with --no-local / disabled local lane")

    try:
        shared_loaded = load_shared(args.shared_root, required=require_remote)
    except BootstrapError as exc:
        fail(str(exc))
    if shared_loaded is None:
        fail(
            "shared SPTMP2 SDK is unavailable; install or point NETWORK_COMPUTERS_ROOT / "
            "--shared-root at sptmp2_network_computers"
        )

    coord_owner = coordination_owner(settings, args)
    if args.mode != "local" and not args.dry_run and not coord_owner:
        fail("SPTMP2_COORD_OWNER or LOCAL_NOTES coord_owner is required before using remote workers")

    root, package = shared_loaded
    shared = _load_shared_bindings(root, package)
    de2e = shared.distributed_e2e
    project_name = str(settings.get("project") or "dropbox_browser").strip()

    try:
        source_state = shared.direct_sync.inspect_local_repo(REPO, branch_override=args.worker_branch)
    except Exception as exc:  # noqa: BLE001
        fail(str(exc))

    session_mode = "local" if args.mode == "local" else ("both" if local_enabled else "remote")
    only_workers = tuple(str(w).strip() for w in (getattr(args, "only_worker", []) or []) if str(w).strip())

    # Resolve topology up front for dry-run inspection and coordination lease claims.
    local_host = None
    remote_hosts: list[Any] = []
    skipped: list[str] = []
    topology_ok = False
    try:
        local_host, remote_hosts, skipped, _topo = de2e.resolve_hosts_from_topology(
            project_name,
            root=root,
            supported_platforms=SUPPORTED_PLATFORMS,
            only_workers=only_workers,
            local_repo=REPO,
        )
        topology_ok = True
    except Exception as exc:  # noqa: BLE001
        if session_mode != "local":
            fail(f"shared topology resolution failed: {exc}")
        skipped = [f"local-only diagnostic without project map: {exc}"]
        local_host = de2e.E2EWorkerHost(
            worker_id="local",
            nickname="local",
            label="local",
            execution="local",
            host="localhost",
            user="",
            remote_repo=str(REPO),
            parallel_slots=1,
            schedule_weight=1.0,
        )

    for msg in skipped:
        print(f"remote worker skipped: {msg}", file=sys.stderr, flush=True)

    if session_mode != "local" and not remote_hosts:
        fail("no compatible remote E2E workers are configured; use --mode local explicitly for a local-only diagnostic")

    if args.dry_run:
        lanes = de2e.expand_worker_lanes(
            local_host if session_mode != "remote" else None,
            remote_hosts if session_mode != "local" else (),
            include_local=(session_mode != "remote"),
        )
        print(
            f"dry-run ({de2e.ENGINE_FORMAT}): {len(specs)} spec(s) across {len(lanes)} lane(s) "
            f"[mode={session_mode}, head={source_state.head[:12]}]",
            flush=True,
        )
        return 0

    ssh = None
    if session_mode != "local":
        auth = shared.auth.resolve_auth(root=root, required=True)
        ssh = shared.ssh.SshClient(auth, connect_timeout=5)
        available_remotes, avail_plan = shared.availability.select_available_workers(
            ssh,
            remote_hosts,
            timeout=5,
            connect_timeout=5,
            coordination_owner=coord_owner or None,
            ensure_awake=True,
        )
        for line in shared.availability.format_plan_lines(avail_plan):
            print(line, flush=True)
        remote_hosts = list(available_remotes)
        if not remote_hosts and require_remote:
            fail("no compatible reachable remote E2E workers are available")

    leases: list[tuple[Any, str]] = []
    effective_only = only_workers
    if session_mode != "local":
        claimed_hosts, leases = _claim_leases(
            shared,
            remote_hosts,
            owner=coord_owner,
            duration_seconds=args.coord_duration_seconds,
            grace_seconds=args.coord_grace_seconds,
            wait_for_release=args.coord_wait_for_release,
            poll_seconds=args.coord_poll_seconds,
        )
        if not claimed_hosts and require_remote:
            fail("no remote E2E workers could be claimed on the shared coordination board")
        effective_only = tuple(h.worker_id for h in claimed_hosts)

    try:
        run_id = uuid.uuid4().hex[:12]
        run_root = RUNS_ROOT / run_id
        timings = load_timings()
        learning = shared.adaptive.load_learning(ADAPTIVE_LEARNING_PATH)
        units = build_work_units(
            de2e,
            specs,
            timings,
            exclusive_video_group=bool(getattr(args, "exclusive_video_group", False)),
        )
        adapter = DropboxBrowserAdapter(de2e, shared.ssh, keep_remote=args.keep_remote)
        config = de2e.DistributedE2ESessionConfig(
            project=project_name,
            local_repo=REPO,
            run_id=run_id,
            run_dir=run_root,
            mode=session_mode,
            root=root,
            source_pin=source_state.head,
            supported_platforms=SUPPORTED_PLATFORMS,
            only_workers=effective_only,
            skip_availability_probe=bool(leases),
            publish_mode=args.publish_workers,
            force_reset=args.sync_clean,
            branch_override=source_state.branch,
            poll_seconds=DEFAULT_POLL_SECONDS,
            keep_remote=args.keep_remote,
            max_retries_per_unit=max(0, int(getattr(args, "max_retries", 0) or 0)),
        )

        def _on_complete(outcome: Any) -> None:
            print(
                f"spec: {outcome.execution} {outcome.lane_id} {outcome.unit_id}: "
                f"{'PASS' if outcome.passed else 'FAIL'} ({outcome.duration_seconds:.1f}s; {outcome.detail})",
                flush=True,
            )

        if session_mode == "local" and not topology_ok:
            # Explicit --mode local without a project map: still dispatch through
            # SPTMP2's shared run_work_stealing + execute_local_job engine.
            lanes = de2e.expand_worker_lanes(local_host, (), include_local=True)
            run_root.mkdir(parents=True, exist_ok=True)
            port_base = de2e.allocate_run_port_base(run_id)

            def _exec_local_unit(lane: Any, unit: Any, attempt: int) -> Any:
                o_port, d_port = de2e.lane_ports(port_base, lane.slot_index)
                ctx = de2e.JobExecutionContext(
                    run_id=run_id,
                    lane=lane,
                    unit=unit,
                    attempt=attempt,
                    is_recovery=False,
                    local_dir=run_root / f"{unit.unit_id}{f'-try{attempt}' if attempt > 1 else ''}",
                    remote_dir=None,
                    port_base=port_base,
                    oracle_port=o_port,
                    dev_port=d_port,
                )
                local_res = de2e.execute_local_job(adapter.build_local_job(ctx), poll_seconds=0.5)
                return adapter.interpret_local_outcome(ctx, local_res)

            outcomes, metrics = de2e.run_work_stealing(
                units,
                lanes,
                _exec_local_unit,
                dispatch_db_path=run_root / "chunk-dispatch.sqlite3",
                run_id=run_id,
                source_pin=source_state.head,
                max_retries_per_unit=config.max_retries_per_unit,
                on_unit_complete=_on_complete,
            )
            metrics.total_wall_seconds = metrics.execute_seconds
            lib_evidence = getattr(de2e, "library_source_evidence", lambda _r: None)(root)
            session = type(
                "LocalOnlySession",
                (),
                {
                    "remote_hosts": [],
                    "outcomes": outcomes,
                    "metrics": metrics,
                    "library_evidence": lib_evidence,
                    "all_passed": bool(outcomes) and all(o.passed for o in outcomes),
                },
            )()
        else:
            session = de2e.run_distributed_session(
                config,
                units,
                adapter,
                ssh=ssh,
                custom_preflight=lambda host, client: dropbox_worker_preflight(shared.ssh, host, client),
                on_unit_complete=_on_complete,
                warning_callback=lambda msg: print(f"sptmp2: {msg}", file=sys.stderr, flush=True),
            )
        if session_mode != "local" and require_remote and not session.remote_hosts:
            fail("no compatible reachable remote E2E workers passed admission/sync")

        unit_label_by_id = {u.unit_id: u.label for u in units}
        for outcome in session.outcomes:
            if not outcome.passed or outcome.host_id == "none":
                continue
            rel = unit_label_by_id.get(outcome.unit_id, outcome.unit_id)
            prior_size = timings.get(rel, max(1.0, outcome.duration_seconds))
            shared.adaptive.record_observation(
                learning,
                lane_id=outcome.host_id,
                duration_seconds=outcome.duration_seconds,
                size=prior_size,
                execution=outcome.execution,
                topology_key=outcome.host_id,
            )
            timings[rel] = outcome.duration_seconds
        save_timings(timings)
        shared.adaptive.save_learning(ADAPTIVE_LEARNING_PATH, learning)

        passed_count = sum(1 for o in session.outcomes if o.passed)
        failed_count = len(session.outcomes) - passed_count
        passed = len(session.outcomes) == len(specs) and session.all_passed
        summary = {
            "format": "dropbox-browser-distributed-e2e-summary-v3",
            "engine_format": de2e.ENGINE_FORMAT,
            "network_computers_library": session.library_evidence,
            "run_id": run_id,
            "head": source_state.head,
            "branch": source_state.branch,
            "mode": session_mode,
            "total_specs": len(specs),
            "passed_specs": passed_count,
            "failed_specs": failed_count,
            "passed": passed,
            "metrics": session.metrics.to_dict(),
            "outcomes": [
                {
                    "unit_id": o.unit_id,
                    "spec": unit_label_by_id.get(o.unit_id, o.unit_id),
                    "lane_id": o.lane_id,
                    "host_id": o.host_id,
                    "execution": o.execution,
                    "state": o.effective_state,
                    "passed": o.passed,
                    "duration_seconds": round(o.duration_seconds, 3),
                    "exit_code": o.exit_code,
                    "detail": o.detail,
                    "attempt": o.attempt,
                    "recovered_from_host": o.recovered_from_host,
                    "log": o.artifacts.get("log"),
                }
                for o in sorted(session.outcomes, key=lambda item: item.unit_id)
            ],
        }
        summary_path = run_root / "summary.json"
        summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        m = session.metrics
        print(
            f"distributed E2E {'passed' if passed else 'failed'}: "
            f"{passed_count}/{len(specs)} passed | wall={m.total_wall_seconds:.1f}s "
            f"(admit={m.admit_seconds:.1f}s sync={m.sync_seconds:.1f}s exec={m.execute_seconds:.1f}s) "
            f"| lanes={m.total_lanes} util={m.aggregate_slot_utilization:.1%} "
            f"| summary={summary_path}",
            flush=True,
        )
        return 0 if passed else 1
    finally:
        _release_leases(shared, leases, owner=coord_owner, reason="distributed E2E finished")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("auto", "local"), default="auto")
    parser.add_argument(
        "--require-remote",
        action="store_true",
        help="deprecated compatibility flag; automatic mode already requires remote execution",
    )
    parser.add_argument("--shared-root", help="override the optional shared worker SDK root")
    parser.add_argument("--spec", action="append", default=[], help="run one tests/e2e spec; repeatable (default: all specs)")
    parser.add_argument("--dry-run", action="store_true", help="print the plan without starting Playwright")
    parser.add_argument(
        "--publish-workers",
        choices=("auto", "always", "never"),
        default="auto",
        help="sync policy delegated to sptmp2 direct_worktree_sync (default: auto)",
    )
    parser.add_argument(
        "--sync-clean",
        action="store_true",
        help="force the destructive shared reset path, then apply the local non-ignored overlay",
    )
    parser.add_argument(
        "--publish-source",
        choices=("auto", "origin", "local"),
        default="auto",
        help="deprecated compatibility flag; origin fails closed",
    )
    parser.add_argument(
        "--worker-branch",
        default=None,
        help="explicit worker branch override; default is the current local branch",
    )
    parser.add_argument(
        "--include-worktree",
        action="store_true",
        default=True,
        help="deprecated no-op; complete non-ignored Git-visible local dirt is always synchronized",
    )
    parser.add_argument("--keep-remote", action="store_true", help="retain remote job directories for inspection")
    parser.add_argument("--only-worker", action="append", default=[], help="restrict remote pool to matching worker id/nickname/label; repeatable")
    parser.add_argument("--no-local", action="store_true", help="exclude the local machine lane from execution")
    parser.add_argument("--max-retries", type=int, default=0, help="bounded retries per failed spec (default: 0)")
    parser.add_argument(
        "--exclusive-video-group",
        action="store_true",
        help="serialize video-*.spec.js per host via SPTMP2 shared exclusive_host_group",
    )
    parser.add_argument("--coord-owner", help="coordination-board owner; defaults to SPTMP2_COORD_OWNER or LOCAL_NOTES")
    parser.add_argument("--coord-duration-seconds", type=float, default=1800.0, help="worker lease duration for a remote run (default: 1800)")
    parser.add_argument("--coord-grace-seconds", type=float, default=30.0, help="worker lease grace period (default: 30)")
    parser.add_argument(
        "--coord-wait-for-release",
        action="store_true",
        help="wait for coordination lease/offline conflicts instead of skipping those workers",
    )
    parser.add_argument(
        "--coord-poll-seconds",
        type=float,
        default=DEFAULT_POLL_SECONDS,
        help="seconds between coordination release checks (default: 2)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    try:
        return run(parse_args(argv))
    except (RunnerError, OSError, ValueError) as exc:
        print(f"distributed E2E error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
