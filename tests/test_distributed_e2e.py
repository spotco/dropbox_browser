from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tools import network_workers_bootstrap as bootstrap
from tools import run_distributed_e2e as runner


class DistributedE2EShimTests(unittest.TestCase):
    def test_runner_has_no_legacy_orchestration_or_origin_push_paths(self) -> None:
        source = Path(runner.__file__).read_text(encoding="utf-8")
        for forbidden in (
            '["git", "push"',
            '["git", "fetch", "origin"',
            "def origin_has_commit",
            "def ensure_origin_has_head",
            "def create_local_worktree_patch",
            "class RemoteWorker",
            "class Assignment",
            "DEFAULT_WORKER_CONFIGS",
            "def load_workers",
            "def choose_assignments",
            "def run_remote_job",
            "def _remote_script",
            "def local_lane_settings",
            "def prepare_workers_for_run",
            "def worker_sync_target",
            "subprocess.run",
            "ThreadPoolExecutor",
        ):
            self.assertNotIn(forbidden, source, f"legacy orchestration symbol still present: {forbidden}")

    def test_supported_platforms_include_linux_and_exclude_non_intel_macos(self) -> None:
        self.assertTrue(runner.is_supported_platform("windows"))
        self.assertTrue(runner.is_supported_platform("linux"))
        self.assertTrue(runner.is_supported_platform("macos-intel"))
        self.assertFalse(runner.is_supported_platform("macos-arm"))

    def test_remote_notes_are_optional_and_parse_json_block(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "LOCAL_NOTES.md"
            path.write_text(
                "## Remote E2E\n\n```json\n"
                + json.dumps({"local": {"enabled": True}, "coord_owner": "dropbox_browser"})
                + "\n```\n",
                encoding="utf-8",
            )
            notes = bootstrap.remote_notes(path)
            self.assertEqual(notes["local"]["enabled"], True)
            self.assertEqual(notes["coord_owner"], "dropbox_browser")

    def test_shared_sdk_bootstrap_can_be_optional_for_explicit_local_mode(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            missing = Path(temp_dir) / "missing"
            self.assertIsNone(bootstrap.load_shared(missing, required=False))
            with self.assertRaises(bootstrap.BootstrapError):
                bootstrap.load_shared(missing, required=True)

    def test_spec_collection_is_deterministic(self) -> None:
        specs = runner.collect_specs([])
        self.assertEqual(specs, sorted(specs))
        self.assertTrue(all(spec.parent == runner.E2E_DIR for spec in specs))

    def test_relative_spec_uses_posix_path(self) -> None:
        spec = runner.E2E_DIR / "music-player.integration.spec.js"
        self.assertEqual(
            runner.relative_spec(spec),
            "tests/e2e/music-player.integration.spec.js",
        )

    def test_build_work_units_populates_shared_units_and_optional_video_group(self) -> None:
        class FakeUnit:
            def __init__(self, **kwargs):  # noqa: ANN003
                self.__dict__.update(kwargs)

        de2e = SimpleNamespace(E2EWorkUnit=FakeUnit)
        specs = [
            runner.E2E_DIR / "client-render.smoke.spec.js",
            runner.E2E_DIR / "video-initial-load-controls.integration.spec.js",
        ]
        timings = {"tests/e2e/client-render.smoke.spec.js": 7.5}

        default_units = runner.build_work_units(de2e, specs, timings, exclusive_video_group=False)
        self.assertEqual(default_units[0].unit_id, "client-render.smoke.spec")
        self.assertEqual(default_units[0].label, "tests/e2e/client-render.smoke.spec.js")
        self.assertEqual(default_units[0].estimated_seconds, 7.5)
        self.assertIsNone(default_units[0].exclusive_host_group)
        self.assertIsNone(default_units[1].exclusive_host_group)

        grouped_units = runner.build_work_units(de2e, specs, timings, exclusive_video_group=True)
        self.assertIsNone(grouped_units[0].exclusive_host_group)
        self.assertEqual(grouped_units[1].exclusive_host_group, "video")

    def test_adapter_build_remote_job_and_interpret_outcome(self) -> None:
        class FakeRemoteJobSpec:
            def __init__(self, **kwargs):  # noqa: ANN003
                self.__dict__.update(kwargs)

        class FakeOutcome:
            def __init__(self, **kwargs):  # noqa: ANN003
                self.__dict__.update(kwargs)

        de2e = SimpleNamespace(RemoteJobSpec=FakeRemoteJobSpec, E2EUnitOutcome=FakeOutcome)
        ssh_mod = SimpleNamespace(shell_quote=lambda text: f"'{text}'")
        adapter = runner.DropboxBrowserAdapter(de2e, ssh_mod, keep_remote=False)

        spec = runner.E2E_DIR / "client-render.smoke.spec.js"
        with tempfile.TemporaryDirectory() as tmp:
            local_dir = Path(tmp)
            ctx = SimpleNamespace(
                run_id="run123",
                attempt=1,
                local_dir=local_dir,
                remote_dir="/e/dev/dropbox_browser/Temp/remote-e2e/run123/client-render.smoke.spec",
                unit=SimpleNamespace(unit_id=spec.stem, payload=spec),
                lane=SimpleNamespace(
                    lane_id="w1#s2",
                    slot_index=1,
                    host=SimpleNamespace(
                        worker_id="w1",
                        path_prefix="/home/spotco/.local/bin",
                        browser="/usr/bin/google-chrome",
                        remote_shell_path=lambda: "/e/dev/dropbox_browser",
                    ),
                ),
            )
            job = adapter.build_remote_job(ctx)
            self.assertIn("DROPBOX_BROWSER_BROWSER_EXECUTABLE='/usr/bin/google-chrome'", job.script_body)
            self.assertIn("DROPBOX_BROWSER_E2E_DISTRIBUTED=1", job.script_body)
            self.assertIn("DROPBOX_BROWSER_E2E_LANE_INDEX=1", job.script_body)
            self.assertIn("cd '/e/dev/dropbox_browser'", job.script_body)
            self.assertIn("--output='Temp/remote-e2e/run123/pw-w1-s2-client-render.smoke.spec-try1'", job.script_body)
            self.assertIn("touch '/e/dev/dropbox_browser/Temp/remote-e2e/run123/client-render.smoke.spec/complete'", job.script_body)
            self.assertEqual(job.required_artifacts, ("result.json",))

            # Fail closed if result.json is missing.
            bad_res = SimpleNamespace(state="completed", local_dir=local_dir, duration_seconds=2.0, detail="")
            bad_outcome = adapter.interpret_remote_outcome(ctx, bad_res)
            self.assertFalse(bad_outcome.passed)
            self.assertIn("invalid remote result.json", bad_outcome.detail)

            # Pass when result.json reports exit_code == 0.
            (local_dir / "result.json").write_text('{"exit_code": 0}\n', encoding="utf-8")
            ok_outcome = adapter.interpret_remote_outcome(ctx, bad_res)
            self.assertTrue(ok_outcome.passed)
            self.assertEqual(ok_outcome.exit_code, 0)

    def test_publish_source_origin_fails_closed(self) -> None:
        args = runner.parse_args(["--publish-source", "origin"])
        with self.assertRaises(runner.RunnerError) as ctx:
            runner.run(args)
        self.assertIn("--publish-source origin is unsupported", str(ctx.exception))

    def test_publish_arguments_default_to_auto(self) -> None:
        args = runner.parse_args([])
        self.assertEqual(args.publish_workers, "auto")
        self.assertEqual(args.publish_source, "auto")
        self.assertTrue(args.include_worktree)
        self.assertFalse(args.exclusive_video_group)

    def test_run_dispatches_through_shared_run_distributed_session(self) -> None:
        """Prove actual dispatch through SPTMP2 run_distributed_session + DropboxBrowserAdapter."""
        shared_root = bootstrap.find_root()
        if shared_root is None:
            self.skipTest("sptmp2_network_computers checkout not present on this host")
        python_dir = str(shared_root / "python")
        if python_dir not in sys.path:
            sys.path.insert(0, python_dir)
        from network_computers import distributed_e2e as real_de2e

        if not hasattr(real_de2e, "run_distributed_session"):
            self.skipTest("sptmp2_network_computers checkout does not yet expose run_distributed_session (#274)")

        spec_rel = "tests/e2e/client-render.smoke.spec.js"
        remote_host = real_de2e.E2EWorkerHost(
            worker_id="gcp-c3-1",
            nickname="gcp-c3-1",
            label="gcp-c3-1",
            execution="remote",
            host="10.0.0.10",
            user="spotco",
            remote_repo="/home/spotco/dev/dropbox_browser",
            platform="linux",
            remote_os="Ubuntu",
            parallel_slots=2,
            is_ephemeral=True,
        )

        calls: dict[str, object] = {}
        leases_released: list[tuple[str, str]] = []

        class FakeStore:
            def claim(self, resources, **kwargs):  # noqa: ANN001, ANN003
                calls["claimed"] = list(resources)
                return {"lease_id": "lease-1"}

            def release(self, lease_id, **kwargs):  # noqa: ANN001, ANN003
                leases_released.append((lease_id, str(kwargs.get("reason", ""))))
                return {"status": "released"}

        fake_store = FakeStore()

        def fake_resolve(project, **kwargs):  # noqa: ANN001, ANN003
            calls["resolve_project"] = project
            return None, [remote_host], [], SimpleNamespace(remote_workers=[])

        def fake_probe_admit(ssh, workers, **kwargs):  # noqa: ANN001, ANN003
            calls["probed_hosts"] = [w.worker_id for w in workers]
            return list(workers), None, {}, [], 0.1

        def fake_sync(ssh, local_repo, workers, **kwargs):  # noqa: ANN001, ANN003
            calls["synced_hosts"] = [w.worker_id for w in workers]
            return SimpleNamespace(source=SimpleNamespace(head="a" * 40, branch="master"))

        def fake_exec_remote(ssh, host, spec, **kwargs):  # noqa: ANN001, ANN003
            calls["executed_remote_spec"] = spec.script_body
            spec.local_dir.mkdir(parents=True, exist_ok=True)
            (spec.local_dir / "result.json").write_text('{"exit_code": 0}\n', encoding="utf-8")
            (spec.local_dir / "stdout.log").write_text("1 passed\n", encoding="utf-8")
            return real_de2e.RemoteExecutionResult(
                state="completed",
                local_dir=spec.local_dir,
                remote_dir=spec.remote_dir,
                duration_seconds=1.25,
                started_at="2026-12-14T00:00:00Z",
                finished_at="2026-12-14T00:00:01Z",
                retrieved_files=("result.json", "stdout.log"),
            )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_shared = SimpleNamespace(
                root=shared_root,
                package=SimpleNamespace(),
                auth=SimpleNamespace(resolve_auth=lambda root, required: SimpleNamespace()),
                ssh=SimpleNamespace(
                    SshClient=lambda auth, connect_timeout=5: SimpleNamespace(),
                    shell_quote=lambda text: f"'{text}'",
                ),
                availability=SimpleNamespace(
                    select_available_workers=lambda ssh, workers, **kwargs: (list(workers), SimpleNamespace()),
                    format_plan_lines=lambda plan: [],
                ),
                coordination=SimpleNamespace(coordination_store=lambda root: fake_store),
                direct_sync=SimpleNamespace(
                    inspect_local_repo=lambda repo, branch_override=None: SimpleNamespace(
                        head="a" * 40, branch="master"
                    )
                ),
                adaptive=SimpleNamespace(
                    load_learning=lambda path: {},
                    record_observation=lambda *a, **kw: None,
                    save_learning=lambda path, learning: None,
                ),
                distributed_e2e=real_de2e,
            )

            args = runner.parse_args(["--spec", spec_rel, "--coord-owner", "test-owner", "--no-local"])
            with (
                mock.patch.object(runner, "load_shared", return_value=(shared_root, fake_shared.package)),
                mock.patch.object(runner, "_load_shared_bindings", return_value=fake_shared),
                mock.patch.object(runner, "remote_notes", return_value={}),
                mock.patch.object(runner, "TIMING_PATH", tmp_path / "timings.json"),
                mock.patch.object(runner, "ADAPTIVE_LEARNING_PATH", tmp_path / "adaptive.json"),
                mock.patch.object(runner, "RUNS_ROOT", tmp_path / "remote-e2e"),
                mock.patch.object(real_de2e, "resolve_hosts_from_topology", side_effect=fake_resolve),
                mock.patch.object(real_de2e, "probe_and_admit_workers", side_effect=fake_probe_admit),
                mock.patch.object(real_de2e, "sync_worker_hosts", side_effect=fake_sync),
                mock.patch.object(real_de2e, "start_run_power_guards", return_value=([], [])),
                mock.patch.object(real_de2e, "execute_remote_job", side_effect=fake_exec_remote),
            ):
                rc = runner.run(args)
                summaries = list((tmp_path / "remote-e2e").glob("*/summary.json"))
                self.assertEqual(len(summaries), 1)
                summary = json.loads(summaries[0].read_text(encoding="utf-8"))

        self.assertEqual(rc, 0)
        self.assertEqual(calls["resolve_project"], "dropbox_browser")
        self.assertEqual(calls["claimed"], ["gcp-c3-1"])
        self.assertEqual(calls["probed_hosts"], ["gcp-c3-1"])
        self.assertEqual(calls["synced_hosts"], ["gcp-c3-1"])
        self.assertIn(spec_rel, str(calls["executed_remote_spec"]))
        self.assertEqual(leases_released, [("lease-1", "distributed E2E finished")])
        self.assertEqual(summary["engine_format"], real_de2e.ENGINE_FORMAT)
        self.assertTrue(summary["passed"])
        self.assertIn("revision", summary["network_computers_library"])


if __name__ == "__main__":
    unittest.main()
