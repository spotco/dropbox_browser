"""M0a.4 batch sync planning, immutable token binding, live revalidation, and cache policy tests."""
from __future__ import annotations

from http import HTTPStatus
from pathlib import Path
import typing
from urllib.error import HTTPError

from dropbox_browser.errors import BrowserError
from dropbox_browser.listingcache import ListingCacheManager
from dropbox_browser.paths import AmbiguousPathError, MissingPathError
from dropbox_browser.services import BatchPlanSnapshot, DropboxBrowser, PlannedSyncOperation
from dropbox_browser import syncstate

try:
    from tests.app_test_support import AppTestCase
    from tests.support import (
        SimulatedLsjsonResponse,
        SimulatedRclone,
        TestServer,
        remote_dir_item,
        remote_file_item,
        wait_until,
    )
except ImportError:
    from app_test_support import AppTestCase
    from support import (
        SimulatedLsjsonResponse,
        SimulatedRclone,
        TestServer,
        remote_dir_item,
        remote_file_item,
        wait_until,
    )


def _file(name: str, size: int, path: str | None = None) -> dict[str, object]:
    return {
        "Name": name,
        "Path": path or name,
        "IsDir": False,
        "Size": size,
        "ModTime": "2024-01-01T12:00:00Z",
    }


def _lsjson_targets(rclone: SimulatedRclone) -> list[str]:
    return [str(call["target"]) for call in rclone.calls if call["args"][0] == "lsjson"]


def _write_calls(rclone: SimulatedRclone) -> list[dict[str, object]]:
    return [call for call in rclone.calls if call["args"][0] in {"copyto", "rcat", "mkdir"}]


def _delete_calls(rclone: SimulatedRclone) -> list[dict[str, object]]:
    return [call for call in rclone.calls if call["args"][0] in {"delete", "deletefile", "purge", "rmdir"}]


class M0a4BatchSyncTests(AppTestCase):
    def _wait_plan(self, server: TestServer, fields: dict[str, str]) -> dict[str, object]:
        payload = server.post_json("/sync-batch-plan", fields)
        return wait_until(
            lambda: server.get_json("/sync-status?id=" + payload["id"])
            if server.get_json("/sync-status?id=" + payload["id"]).get("status") != "running"
            else None,
            description="batch plan completion",
        )

    def _wait_op(self, server: TestServer, op_id: str) -> dict[str, object]:
        return wait_until(
            lambda: server.get_json("/sync-status?id=" + op_id)
            if server.get_json("/sync-status?id=" + op_id).get("status") != "running"
            else None,
            description=f"sync op {op_id}",
        )

    def _post_batch_expect_error(
        self,
        server: TestServer,
        fields: dict[str, str],
        expected_status: int | set[int],
    ) -> str:
        allowed = {expected_status} if isinstance(expected_status, int) else set(expected_status)
        with self.assertRaises(HTTPError) as caught:
            server.post_json("/sync-batch", fields)
        with caught.exception as err:
            self.assertIn(err.code, allowed)
            return err.read().decode("utf-8", errors="replace")

    def test_immutable_plan_snapshot_is_isolated_from_public_payload_mutation(self) -> None:
        local_root = self.create_local_root({"alpha.txt": b"alpha"})
        rclone = SimulatedRclone({
            "dropbox:": [
                SimulatedLsjsonResponse(items=[]),
                SimulatedLsjsonResponse(items=[]),
            ],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=1)
        fields = {
            "path": "",
            "action": "local_to_dropbox_all",
            "recursive": "0",
            "enable_write_dropbox": "1",
        }
        with TestServer(app) as server:
            plan_status = self._wait_plan(server, fields)
            self.assertEqual(plan_status["status"], "complete")
            token = str(plan_status["plan_token"])

            # Mutate both the returned public plan dict and the live syncstate entry.
            plan_status["plan"]["groups"]["local_to_dropbox"].append({
                "path": "injected.txt",
                "local_path": str(local_root / "injected.txt"),
                "remote_path": "dropbox:injected.txt",
                "size": 1,
            })
            plan_status["plan"]["groups"]["local_to_dropbox"][0]["remote_path"] = "dropbox:tampered.txt"
            stored_record = app._batch_plans[token]
            self.assertIsInstance(stored_record.snapshot, BatchPlanSnapshot)
            self.assertEqual(stored_record.snapshot.total, 1)
            self.assertEqual(stored_record.snapshot.operations[0].remote_path, "dropbox:alpha.txt")

            run = server.post_json("/sync-batch", {**fields, "plan_token": token})
            finished = self._wait_op(server, run["id"])

        self.assertEqual(finished["status"], "complete")
        self.assertEqual(rclone.cat_data, {"dropbox:alpha.txt": b"alpha"})
        self.assertNotIn("dropbox:tampered.txt", rclone.cat_data)
        self.assertNotIn("dropbox:injected.txt", rclone.cat_data)
        self.assertEqual(_delete_calls(rclone), [])

    def test_token_lifecycle_missing_consumed_expired_and_mismatched_rejected_without_writes(self) -> None:
        local_root = self.create_local_root({"sub/a.txt": b"aaa", "root.txt": b"rrr"})
        rclone = SimulatedRclone({
            "dropbox:": [SimulatedLsjsonResponse(items=[remote_dir_item("sub")])],
            "dropbox:sub": [SimulatedLsjsonResponse(items=[])],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=1)
        fields = {
            "path": "",
            "action": "local_to_dropbox_all",
            "recursive": "0",
            "enable_write_dropbox": "1",
        }
        with TestServer(app) as server:
            # 1. Missing token
            body = self._post_batch_expect_error(server, fields, HTTPStatus.BAD_REQUEST)
            self.assertIn("token", body.casefold())

            # 2. Valid one-use consumption followed by replay rejection
            plan_status = self._wait_plan(server, fields)
            token = str(plan_status["plan_token"])
            run = server.post_json("/sync-batch", {**fields, "plan_token": token})
            finished = self._wait_op(server, run["id"])
            self.assertEqual(finished["status"], "complete")

            replay_body = self._post_batch_expect_error(server, {**fields, "plan_token": token}, HTTPStatus.BAD_REQUEST)
            self.assertIn("replan", replay_body.casefold())

            # 3. Mismatched root path
            plan2 = self._wait_plan(server, fields)
            mismatch_body = self._post_batch_expect_error(
                server,
                {**fields, "path": "sub", "plan_token": str(plan2["plan_token"])},
                HTTPStatus.BAD_REQUEST,
            )
            self.assertIn("match", mismatch_body.casefold())

            # 4. Expired token
            plan3 = self._wait_plan(server, fields)
            app.BATCH_PLAN_TTL_SECONDS = -1
            expired_body = self._post_batch_expect_error(
                server,
                {**fields, "plan_token": str(plan3["plan_token"])},
                HTTPStatus.BAD_REQUEST,
            )
            self.assertIn("replan", expired_body.casefold())

        self.assertEqual(len(_write_calls(rclone)), 1)
        self.assertEqual(_delete_calls(rclone), [])

    def test_remote_external_mutations_reject_stale_plans_without_overwrites(self) -> None:
        # Case A: local_only file appears remotely before confirmation -> must NOT overwrite remote.
        local_root = self.create_local_root({"new.txt": b"local-new"})
        rclone = SimulatedRclone(
            {
                "dropbox:": [
                    SimulatedLsjsonResponse(items=[]),
                    SimulatedLsjsonResponse(items=[_file("new.txt", 99)]),
                ],
            },
            cat_data={"dropbox:new.txt": b"remote-external"},
        )
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=1)
        fields = {"path": "", "action": "local_to_dropbox_all", "recursive": "0", "enable_write_dropbox": "1"}
        with TestServer(app) as server:
            planned = self._wait_plan(server, fields)
            body = self._post_batch_expect_error(
                server, {**fields, "plan_token": str(planned["plan_token"])}, HTTPStatus.CONFLICT
            )
            self.assertIn("replan", body.casefold())
        self.assertEqual(rclone.cat_data["dropbox:new.txt"], b"remote-external")
        self.assertEqual(_write_calls(rclone), [])

        # Case B: has_diffs file changes remote size before confirmation -> reject.
        local_root_b = self.create_local_root({"diff.txt": b"local"})
        rclone_b = SimulatedRclone(
            {
                "dropbox:": [
                    SimulatedLsjsonResponse(items=[_file("diff.txt", 10)]),
                    SimulatedLsjsonResponse(items=[_file("diff.txt", 25)]),
                ],
            },
            cat_data={"dropbox:diff.txt": b"updated-remote-bytes-25!!"},
        )
        app_b = self._build_app(rclone_b, local_root=local_root_b, workers=1, sync_workers=1)
        with TestServer(app_b) as server:
            planned = self._wait_plan(server, fields)
            body = self._post_batch_expect_error(
                server, {**fields, "plan_token": str(planned["plan_token"])}, HTTPStatus.CONFLICT
            )
            self.assertIn("replan", body.casefold())
        self.assertEqual(rclone_b.cat_data["dropbox:diff.txt"], b"updated-remote-bytes-25!!")
        self.assertEqual(_write_calls(rclone_b), [])

        # Case C: dropbox_only file changes remote size before confirmation -> reject.
        local_root_c = self.create_local_root({})
        rclone_c = SimulatedRclone(
            {
                "dropbox:": [
                    SimulatedLsjsonResponse(items=[_file("only.txt", 6)]),
                    SimulatedLsjsonResponse(items=[_file("only.txt", 12)]),
                ],
            },
            cat_data={"dropbox:only.txt": b"twelve-bytes"},
        )
        app_c = self._build_app(rclone_c, local_root=local_root_c, workers=1, sync_workers=1)
        dl_fields = {"path": "", "action": "dropbox_only_to_local_all", "recursive": "0", "enable_to_local": "1"}
        with TestServer(app_c) as server:
            planned = self._wait_plan(server, dl_fields)
            body = self._post_batch_expect_error(
                server, {**dl_fields, "plan_token": str(planned["plan_token"])}, HTTPStatus.CONFLICT
            )
            self.assertIn("replan", body.casefold())
        self.assertFalse((local_root_c / "only.txt").exists())
        self.assertEqual(_write_calls(rclone_c), [])

    def test_local_external_mutations_reject_stale_plans_without_overwrites(self) -> None:
        # Case A: local_to_dropbox file changes size after planning -> reject.
        local_root = self.create_local_root({"doc.txt": b"12345"})
        rclone = SimulatedRclone({
            "dropbox:": [
                SimulatedLsjsonResponse(items=[]),
                SimulatedLsjsonResponse(items=[]),
            ],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=1)
        up_fields = {"path": "", "action": "local_to_dropbox_all", "recursive": "0", "enable_write_dropbox": "1"}
        with TestServer(app) as server:
            planned = self._wait_plan(server, up_fields)
            (local_root / "doc.txt").write_bytes(b"1234567890")
            body = self._post_batch_expect_error(
                server, {**up_fields, "plan_token": str(planned["plan_token"])}, HTTPStatus.CONFLICT
            )
            self.assertIn("replan", body.casefold())
        self.assertEqual(_write_calls(rclone), [])

        # Case B: dropbox_only_to_local destination file appears locally after planning -> must NOT overwrite local!
        local_root_b = self.create_local_root({})
        rclone_b = SimulatedRclone(
            {
                "dropbox:": [
                    SimulatedLsjsonResponse(items=[_file("incoming.txt", 6)]),
                    SimulatedLsjsonResponse(items=[_file("incoming.txt", 6)]),
                ],
            },
            cat_data={"dropbox:incoming.txt": b"remote"},
        )
        app_b = self._build_app(rclone_b, local_root=local_root_b, workers=1, sync_workers=1)
        dl_fields = {"path": "", "action": "dropbox_only_to_local_all", "recursive": "0", "enable_to_local": "1"}
        with TestServer(app_b) as server:
            planned = self._wait_plan(server, dl_fields)
            (local_root_b / "incoming.txt").write_bytes(b"precious-local")
            body = self._post_batch_expect_error(
                server, {**dl_fields, "plan_token": str(planned["plan_token"])}, HTTPStatus.CONFLICT
            )
            self.assertIn("replan", body.casefold())
        self.assertEqual((local_root_b / "incoming.txt").read_bytes(), b"precious-local")
        self.assertEqual(_write_calls(rclone_b), [])

    def test_unicode_sibling_conflict_and_nested_parent_revalidation_fail_closed(self) -> None:
        local_root = self.create_local_root({"nested/Caf\u00e9.txt": b"local"})
        rclone = SimulatedRclone({
            "dropbox:": [
                SimulatedLsjsonResponse(items=[remote_dir_item("nested")]),
                SimulatedLsjsonResponse(items=[remote_dir_item("nested")]),
            ],
            "dropbox:nested": [
                SimulatedLsjsonResponse(items=[]),
                SimulatedLsjsonResponse(items=[]),
            ],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=1)
        fields = {"path": "", "action": "local_to_dropbox_all", "recursive": "1", "enable_write_dropbox": "1"}
        with TestServer(app) as server:
            planned = self._wait_plan(server, fields)
            self.assertEqual(planned["status"], "complete")
            # Introduce a normalization-colliding sibling locally after planning.
            nfd = local_root / "nested" / "cafe\u0301.txt"
            nfd.write_bytes(b"nfd-sibling")
            on_disk = {child.name for child in (local_root / "nested").iterdir()}
            if "Caf\u00e9.txt" not in on_disk or "cafe\u0301.txt" not in on_disk:
                self.skipTest(f"filesystem collapsed normalization variants: {sorted(on_disk)!r}")
            body = self._post_batch_expect_error(
                server, {**fields, "plan_token": str(planned["plan_token"])}, HTTPStatus.CONFLICT
            )
            self.assertIn("replan", body.casefold())
        self.assertEqual(_write_calls(rclone), [])
        self.assertEqual((local_root / "nested" / "Caf\u00e9.txt").read_bytes(), b"local")
        self.assertEqual(nfd.read_bytes(), b"nfd-sibling")

    def test_unknown_remote_listing_at_confirmation_fails_closed_even_with_warm_cache(self) -> None:
        local_root = self.create_local_root({"a.txt": b"local"})
        rclone = SimulatedRclone({
            "dropbox:": [
                SimulatedLsjsonResponse(items=[]),
                SimulatedLsjsonResponse(exception=BrowserError(HTTPStatus.BAD_GATEWAY, "transient remote outage")),
                SimulatedLsjsonResponse(exception=BrowserError(HTTPStatus.BAD_GATEWAY, "transient remote outage")),
            ],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=1)
        app.listing_retry_delay_seconds = 0.0
        assert app.listing_cache is not None
        app.listing_cache.set("dropbox:", [])
        fields = {"path": "", "action": "local_to_dropbox_all", "recursive": "0", "enable_write_dropbox": "1"}
        with TestServer(app) as server:
            planned = self._wait_plan(server, fields)
            self._post_batch_expect_error(
                server, {**fields, "plan_token": str(planned["plan_token"])}, HTTPStatus.BAD_GATEWAY
            )
        self.assertEqual(_write_calls(rclone), [])

    def test_confirmation_does_not_publish_to_listing_cache_while_reads_preserve_warm_cache(self) -> None:
        local_root = self.create_local_root({"local.txt": b"local"})
        rclone = SimulatedRclone({
            "dropbox:": [
                SimulatedLsjsonResponse(items=[]),  # plan
                SimulatedLsjsonResponse(items=[]),  # confirm (publish_cache=False)
                SimulatedLsjsonResponse(items=[_file("from-read.txt", 4)]),  # read (publish_cache=True)
            ],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=1)
        assert app.listing_cache is not None
        self.assertIsNone(app.listing_cache.get("dropbox:"))

        snapshot = app.build_batch_plan_snapshot("", "local_to_dropbox_all", recursive=False)
        ops = app.batch_sync_operations(snapshot)
        self.assertEqual(len(ops), 1)
        # Live confirmation must NOT populate read listing_cache.
        self.assertIsNone(app.listing_cache.get("dropbox:"))

        # Ordinary read populates listing_cache and subsequent read is a warm cache hit.
        first_read = app.fresh_directory_listing("")
        self.assertEqual([item["Name"] for item in first_read], ["from-read.txt"])
        self.assertIsNotNone(app.listing_cache.get("dropbox:"))
        cached_before = app.cached_identity_listings
        second_read = app.fresh_directory_listing("")
        self.assertEqual([item["Name"] for item in second_read], ["from-read.txt"])
        self.assertEqual(app.cached_identity_listings, cached_before + 1)

    def test_legacy_directional_asymmetry_characterized_and_preserved(self) -> None:
        local_root = self.create_local_root({
            "local-only.txt": b"local-only",
            "diff.txt": b"local-diff",
            "same.txt": b"same",
        })
        rclone = SimulatedRclone(
            {
                "dropbox:": [
                    SimulatedLsjsonResponse(items=[
                        _file("diff.txt", 99),
                        _file("remote-only.txt", 11),
                        remote_file_item("same.txt", local_root / "same.txt"),
                    ]),
                ],
            },
            cat_data={
                "dropbox:diff.txt": b"R" * 99,
                "dropbox:remote-only.txt": b"remote-only",
            },
        )
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=1)

        to_dropbox = app.build_batch_plan_snapshot("", "local_to_dropbox_all", recursive=False)
        to_local = app.build_batch_plan_snapshot("", "dropbox_only_to_local_all", recursive=False)

        # local_to_dropbox_all includes BOTH local_only and has_diffs.
        self.assertEqual(
            [(op.path, op.source_status) for op in to_dropbox.operations],
            [("diff.txt", "has_diffs"), ("local-only.txt", "local_only")],
        )
        # dropbox_only_to_local_all includes ONLY dropbox_only (NOT has_diffs).
        self.assertEqual(
            [(op.path, op.source_status) for op in to_local.operations],
            [("remote-only.txt", "dropbox_only")],
        )
        self.assertEqual(_delete_calls(rclone), [])

    def test_confirmation_only_revalidates_affected_parents_once(self) -> None:
        local_root = self.create_local_root({
            "synced-a/same.txt": b"same",
            "synced-b/same.txt": b"same",
            "dirty/one.txt": b"one",
            "dirty/two.txt": b"two",
        })
        rclone = SimulatedRclone({
            "dropbox:": [
                SimulatedLsjsonResponse(items=[
                    remote_dir_item("synced-a"),
                    remote_dir_item("synced-b"),
                    remote_dir_item("dirty"),
                ]),
            ],
            "dropbox:synced-a": [SimulatedLsjsonResponse(items=[remote_file_item("same.txt", local_root / "synced-a" / "same.txt")])],
            "dropbox:synced-b": [SimulatedLsjsonResponse(items=[remote_file_item("same.txt", local_root / "synced-b" / "same.txt")])],
            "dropbox:dirty": [SimulatedLsjsonResponse(items=[])],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=2)

        snapshot = app.build_batch_plan_snapshot("", "local_to_dropbox_all", recursive=True)
        plan_targets = _lsjson_targets(rclone)
        self.assertEqual(len(plan_targets), 4)

        ops = app.batch_sync_operations(snapshot)
        confirm_targets = _lsjson_targets(rclone)[len(plan_targets):]
        self.assertEqual(len(ops), 2)
        # Confirmation lists only affected parents (root + dirty), each once, skipping synced-a and synced-b.
        self.assertEqual(confirm_targets, ["dropbox:", "dropbox:dirty"])

    def test_sync_facade_return_annotations_match_implementations(self) -> None:
        annotations = {
            "build_batch_plan_snapshot": DropboxBrowser.build_batch_plan_snapshot.__annotations__["return"],
            "plan_batch_sync": DropboxBrowser.plan_batch_sync.__annotations__["return"],
            "local_only_delete_batch": DropboxBrowser.local_only_delete_batch.__annotations__["return"],
            "store_batch_plan": DropboxBrowser.store_batch_plan.__annotations__["return"],
            "consume_batch_plan_snapshot": DropboxBrowser.consume_batch_plan_snapshot.__annotations__["return"],
            "consume_batch_plan": DropboxBrowser.consume_batch_plan.__annotations__["return"],
            "start_batch_plan": DropboxBrowser.start_batch_plan.__annotations__["return"],
            "batch_sync_operations": DropboxBrowser.batch_sync_operations.__annotations__["return"],
            "single_sync_operation": DropboxBrowser.single_sync_operation.__annotations__["return"],
            "execute_sync_operation": DropboxBrowser.execute_sync_operation.__annotations__["return"],
            "invalidate_sync_parents": DropboxBrowser.invalidate_sync_parents.__annotations__["return"],
            "sync_item": DropboxBrowser.sync_item.__annotations__["return"],
        }
        self.assertEqual(annotations["build_batch_plan_snapshot"], "BatchPlanSnapshot")
        self.assertEqual(annotations["plan_batch_sync"], "dict[str, Any]")
        self.assertEqual(annotations["local_only_delete_batch"], "tuple[str, int]")
        self.assertEqual(annotations["store_batch_plan"], "str")
        self.assertEqual(annotations["consume_batch_plan_snapshot"], "BatchPlanSnapshot")
        self.assertEqual(annotations["consume_batch_plan"], "dict[str, Any]")
        self.assertEqual(annotations["start_batch_plan"], "str")
        self.assertEqual(annotations["batch_sync_operations"], "list[tuple[str, dict[str, Any]]]")
        self.assertEqual(annotations["single_sync_operation"], "tuple[str, dict[str, str]]")
        self.assertEqual(annotations["execute_sync_operation"], "None")
        self.assertEqual(annotations["invalidate_sync_parents"], "None")
        self.assertEqual(annotations["sync_item"], "None")

    def test_download_confirmation_rejects_parent_whose_sibling_reservation_was_stolen(self) -> None:
        local_root = self.create_local_root({"docs/existing.txt": b"keep"})
        wide_dir = "\uff44\uff4f\uff43\uff53"  # fullwidth 'docs' (NFKC matches 'docs')
        rclone = SimulatedRclone(
            {
                "dropbox:": [
                    SimulatedLsjsonResponse(items=[remote_dir_item(wide_dir)]),
                    # Before confirmation, exact remote 'docs' appears and reserves local 'docs'!
                    SimulatedLsjsonResponse(items=[remote_dir_item(wide_dir), remote_dir_item("docs")]),
                ],
                f"dropbox:{wide_dir}": [
                    SimulatedLsjsonResponse(items=[_file("new.txt", 4, f"{wide_dir}/new.txt")]),
                    SimulatedLsjsonResponse(items=[_file("new.txt", 4, f"{wide_dir}/new.txt")]),
                ],
            },
            cat_data={f"dropbox:{wide_dir}/new.txt": b"data"},
        )
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=1)
        fields = {"path": "", "action": "dropbox_only_to_local_all", "recursive": "1", "enable_to_local": "1"}
        with TestServer(app) as server:
            planned = self._wait_plan(server, fields)
            self.assertEqual(planned["status"], "complete")
            body = self._post_batch_expect_error(
                server, {**fields, "plan_token": str(planned["plan_token"])}, HTTPStatus.CONFLICT
            )
            self.assertIn("replan", body.casefold())
        self.assertFalse((local_root / "docs" / "new.txt").exists())
        self.assertEqual(_write_calls(rclone), [])

    def test_legacy_dict_callers_preserve_and_enforce_remote_presence_and_size_evidence(self) -> None:
        # 1. plan_batch_sync() dict -> remote file appears -> rejected!
        local_root = self.create_local_root({"local.txt": b"local"})
        rclone = SimulatedRclone({
            "dropbox:": [
                SimulatedLsjsonResponse(items=[]),
                SimulatedLsjsonResponse(items=[_file("local.txt", 99)]),
            ],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=1)
        plan_dict = app.plan_batch_sync("", "local_to_dropbox_all", recursive=False)
        with self.assertRaises(BrowserError) as ctx:
            app.batch_sync_operations(plan_dict)
        self.assertEqual(ctx.exception.status, HTTPStatus.CONFLICT)

        # 2. consume_batch_plan() dict -> remote size changes on has_diffs -> rejected!
        local_root_b = self.create_local_root({"diff.txt": b"local"})
        rclone_b = SimulatedRclone({
            "dropbox:": [
                SimulatedLsjsonResponse(items=[_file("diff.txt", 10)]),
                SimulatedLsjsonResponse(items=[_file("diff.txt", 20)]),
            ],
        })
        app_b = self._build_app(rclone_b, local_root=local_root_b, workers=1, sync_workers=1)
        snap = app_b.build_batch_plan_snapshot("", "local_to_dropbox_all", recursive=False)
        tok = app_b.store_batch_plan("", "local_to_dropbox_all", False, snap)
        consumed_dict = app_b.consume_batch_plan(tok, "", "local_to_dropbox_all", False)
        with self.assertRaises(BrowserError) as ctx_b:
            app_b.batch_sync_operations(consumed_dict)
        self.assertEqual(ctx_b.exception.status, HTTPStatus.CONFLICT)

        # 3. Hand-crafted dict lacking remote_exists evidence -> rejected fail-closed!
        hand_crafted = {
            "action": "local_to_dropbox_all",
            "recursive": False,
            "groups": {
                "local_dir_to_dropbox": [],
                "dropbox_dir_to_local": [],
                "dropbox_to_local": [],
                "local_to_dropbox": [{
                    "path": "local.txt",
                    "local_path": str(local_root / "local.txt"),
                    "remote_path": "dropbox:local.txt",
                    "size": 5,
                }],
            },
            "total": 1,
        }
        with self.assertRaises(BrowserError) as ctx_c:
            app.batch_sync_operations(hand_crafted)
        self.assertEqual(ctx_c.exception.status, HTTPStatus.CONFLICT)

        # 4. Download dicts: explicit remote_size mismatch, missing size evidence, and inconsistent size/remote_size -> all rejected!
        local_root_d = self.create_local_root({})
        rclone_d = SimulatedRclone({
            "dropbox:": [SimulatedLsjsonResponse(items=[_file("dl.txt", 20)])],
        })
        app_d = self._build_app(rclone_d, local_root=local_root_d, workers=1, sync_workers=1)
        for bad_item in (
            {"path": "dl.txt", "local_path": str(local_root_d / "dl.txt"), "remote_path": "dropbox:dl.txt", "remote_size": 10},
            {"path": "dl.txt", "local_path": str(local_root_d / "dl.txt"), "remote_path": "dropbox:dl.txt"},
            {"path": "dl.txt", "local_path": str(local_root_d / "dl.txt"), "remote_path": "dropbox:dl.txt", "size": 20, "remote_size": 10},
        ):
            bad_dl_plan = {
                "action": "dropbox_only_to_local_all",
                "recursive": False,
                "groups": {
                    "local_dir_to_dropbox": [],
                    "dropbox_dir_to_local": [],
                    "local_to_dropbox": [],
                    "dropbox_to_local": [bad_item],
                },
                "total": 1,
            }
            with self.assertRaises(BrowserError) as ctx_d:
                app_d.batch_sync_operations(bad_dl_plan)
            self.assertEqual(ctx_d.exception.status, HTTPStatus.CONFLICT)

    def test_missing_non_root_remote_listing_fails_closed_at_confirmation(self) -> None:
        local_root = self.create_local_root({"docs/note.txt": b"local"})
        rclone = SimulatedRclone({
            "dropbox:": [
                SimulatedLsjsonResponse(items=[remote_dir_item("docs")]),
                SimulatedLsjsonResponse(items=[remote_dir_item("docs")]),
            ],
            "dropbox:docs": [
                SimulatedLsjsonResponse(items=[]),
                SimulatedLsjsonResponse(exception=BrowserError(HTTPStatus.NOT_FOUND, "directory not found")),
            ],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=1)
        fields = {"path": "docs", "action": "local_to_dropbox_all", "recursive": "0", "enable_write_dropbox": "1"}
        with TestServer(app) as server:
            planned = self._wait_plan(server, fields)
            self.assertEqual(planned["status"], "complete")
            self._post_batch_expect_error(
                server,
                {**fields, "plan_token": str(planned["plan_token"])},
                {HTTPStatus.NOT_FOUND, HTTPStatus.CONFLICT},
            )
        self.assertEqual(_write_calls(rclone), [])

    def test_store_batch_plan_rejects_mismatched_snapshot_envelope_and_empty_plan_succeeds(self) -> None:
        local_root = self.create_local_root({"same.txt": b"same"})
        rclone = SimulatedRclone({
            "dropbox:": [SimulatedLsjsonResponse(items=[remote_file_item("same.txt", local_root / "same.txt")])],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=1)
        snap = app.build_batch_plan_snapshot("", "local_to_dropbox_all", recursive=False)
        self.assertEqual(snap.total, 0)

        # Mismatched action/recursive/rel_path envelope must be rejected at storage time.
        with self.assertRaises(BrowserError) as ctx:
            app.store_batch_plan("", "dropbox_only_to_local_all", False, snap)
        self.assertEqual(ctx.exception.status, HTTPStatus.BAD_REQUEST)

        # Empty plan succeeds with 0 confirmation lsjson calls and 0 writes.
        before_lsjson = len(_lsjson_targets(rclone))
        tok = app.store_batch_plan("", "local_to_dropbox_all", False, snap)
        consumed = app.consume_batch_plan_snapshot(tok, "", "local_to_dropbox_all", False)
        ops = app.batch_sync_operations(consumed)
        self.assertEqual(ops, [])
        self.assertEqual(len(_lsjson_targets(rclone)), before_lsjson)
        self.assertEqual(_write_calls(rclone), [])

    def test_rclone_escaped_local_name_revalidates_unchanged_and_rejects_mutation(self) -> None:
        marker = "\u201b\uff1f"
        local_root = self.create_local_root({f"{marker}/{marker}.txt": b"marked"})
        rclone = SimulatedRclone({
            "dropbox:": [
                SimulatedLsjsonResponse(items=[]),
                SimulatedLsjsonResponse(items=[]),
                SimulatedLsjsonResponse(items=[]),
                SimulatedLsjsonResponse(items=[]),
            ],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=1)
        snap = app.build_batch_plan_snapshot("", "local_to_dropbox_all", recursive=True)
        ops = app.batch_sync_operations(snap)
        self.assertEqual(len(ops), 2)

        # Mutate the rclone-escaped local file size -> must reject!
        (local_root / marker / f"{marker}.txt").write_bytes(b"marked-changed")
        with self.assertRaises(BrowserError) as ctx:
            app.batch_sync_operations(snap)
        self.assertEqual(ctx.exception.status, HTTPStatus.CONFLICT)

    def test_local_root_mismatch_and_outside_root_path_rejected_before_writes(self) -> None:
        local_root = self.create_local_root({"a.txt": b"aaa"})
        outside_root = (local_root.parent / "outside-root").resolve()
        outside_root.mkdir(parents=True, exist_ok=True)
        (outside_root / "escape.txt").write_bytes(b"escaped")
        rclone = SimulatedRclone({"dropbox:": [SimulatedLsjsonResponse(items=[])]})
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=1)
        snap = app.build_batch_plan_snapshot("", "local_to_dropbox_all", recursive=False)
        tok = app.store_batch_plan("", "local_to_dropbox_all", False, snap)

        # Changing active local_root or remote invalidates token consumption.
        app.local_root = outside_root
        with self.assertRaises(BrowserError) as ctx:
            app.consume_batch_plan_snapshot(tok, "", "local_to_dropbox_all", False)
        self.assertEqual(ctx.exception.status, HTTPStatus.BAD_REQUEST)
        app.local_root = local_root

        # An operation pointing outside local_root is rejected before queuing writes.
        escaped_snap = BatchPlanSnapshot(
            rel_path="",
            action="local_to_dropbox_all",
            recursive=False,
            remote=app.remote,
            local_root=str(local_root),
            operations=(
                PlannedSyncOperation(
                    kind="local_to_dropbox",
                    path="escape.txt",
                    local_path=str(outside_root / "escape.txt"),
                    remote_path="dropbox:escape.txt",
                    size=7,
                    source_status="local_only",
                    remote_exists=False,
                    local_exists=True,
                    local_size=7,
                ),
            ),
        )
        with self.assertRaises(BrowserError) as ctx2:
            app.batch_sync_operations(escaped_snap)
        self.assertEqual(ctx2.exception.status, HTTPStatus.CONFLICT)
        self.assertEqual(_write_calls(rclone), [])

