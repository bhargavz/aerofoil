import os
import shutil
import unittest
import uuid
from unittest import mock

from app.downloads import manager

from _state_isolation import isolate_downloads_state, restore_downloads_state


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP_ROOT = os.path.join(REPO_ROOT, ".tmp")


def setUpModule():
    isolate_downloads_state()


def tearDownModule():
    restore_downloads_state()


def _make_tmp_dir():
    path = os.path.join(TMP_ROOT, f"completed-resilience-{uuid.uuid4().hex}")
    os.makedirs(path)
    return path


def _touch(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(b"x")


class UnwrapHdfDownloadTests(unittest.TestCase):
    def setUp(self):
        self.root = _make_tmp_dir()
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_renames_wrapped_files_inside_download_folder(self):
        release = os.path.join(self.root, "Example Release NSW-GRP")
        _touch(os.path.join(release, "Example Title.nsp.hdf"))
        _touch(os.path.join(release, "sub", "Example DLC.nsz.hdf"))
        _touch(os.path.join(release, "readme.nfo"))
        item = {"path": release}

        renamed = manager._unwrap_hdf_download(item)

        self.assertEqual(renamed, 2)
        self.assertTrue(os.path.isfile(os.path.join(release, "Example Title.nsp")))
        self.assertTrue(os.path.isfile(os.path.join(release, "sub", "Example DLC.nsz")))
        self.assertTrue(os.path.isfile(os.path.join(release, "readme.nfo")))
        self.assertFalse(os.path.exists(os.path.join(release, "Example Title.nsp.hdf")))
        self.assertEqual(item["path"], release)

    def test_single_wrapped_file_updates_item_path(self):
        wrapped = os.path.join(self.root, "Example Title.nsp.hdf")
        _touch(wrapped)
        item = {"path": wrapped}

        manager._unwrap_hdf_download(item)

        self.assertEqual(item["path"], os.path.join(self.root, "Example Title.nsp"))
        self.assertTrue(os.path.isfile(item["path"]))

    def test_missing_path_is_ignored(self):
        self.assertEqual(manager._unwrap_hdf_download({"path": os.path.join(self.root, "gone")}), 0)
        self.assertEqual(manager._unwrap_hdf_download({}), 0)


class CompletedBucketResilienceTests(unittest.TestCase):
    def test_failing_client_is_skipped_and_others_still_load(self):
        usenet_item = {"id": "nzo1", "name": "Example Release NSW-GRP", "path": "X:\\fixture-root\\a"}

        def fake_list(protocol, client_cfg):
            if protocol == "torrent":
                raise ConnectionError("connection refused")
            return [usenet_item]

        with mock.patch.object(manager, "list_completed_downloads", side_effect=fake_list):
            buckets = manager._load_completed_download_buckets([
                ("torrent", {"type": "qbittorrent"}),
                ("usenet", {"type": "sabnzbd"}),
            ])

        self.assertNotIn("torrent", buckets)
        self.assertEqual(buckets["usenet"]["items"], [usenet_item])

    def test_check_completed_imports_usenet_when_torrent_client_is_down(self):
        root = _make_tmp_dir()
        self.addCleanup(shutil.rmtree, root, True)
        release = os.path.join(root, "Example Release NSW-GRP")
        _touch(os.path.join(release, "Example Title.nsp.hdf"))
        usenet_item = {"id": "nzo1", "name": "Example Release NSW-GRP", "path": release}

        def fake_list(protocol, client_cfg):
            if protocol == "torrent":
                raise ConnectionError("connection refused")
            return [usenet_item]

        seen_protocols = []

        def fake_untracked(protocol, bucket):
            seen_protocols.append(protocol)
            return [], 0

        with mock.patch.object(manager, "_restore_pending_from_active"), \
                mock.patch.object(manager, "_get_completed_poll_targets", return_value=[
                    ("torrent", {"type": "qbittorrent"}),
                    ("usenet", {"type": "sabnzbd"}),
                ]), \
                mock.patch.object(manager, "list_completed_downloads", side_effect=fake_list), \
                mock.patch.object(manager, "_process_untracked_completed_bucket_locked", side_effect=fake_untracked), \
                mock.patch.object(manager, "_persist_downloads_state_locked"):
            manager._check_completed({})

        self.assertEqual(seen_protocols, ["usenet"])
        self.assertTrue(os.path.isfile(os.path.join(release, "Example Title.nsp")))

    def test_seeding_torrent_keeps_wrapped_names(self):
        torrent_item = {"hash": "abc", "name": "Example Release NSW-GRP", "path": "X:\\fixture-root\\t"}
        with mock.patch.object(manager, "_restore_pending_from_active"), \
                mock.patch.object(manager, "_get_completed_poll_targets", return_value=[
                    ("torrent", {"type": "qbittorrent", "remove_completed_torrents_on_finish": False}),
                ]), \
                mock.patch.object(manager, "list_completed_downloads", return_value=[torrent_item]), \
                mock.patch.object(manager, "_should_remove_completed_torrent", return_value=False), \
                mock.patch.object(manager, "_unwrap_hdf_download") as unwrap_mock, \
                mock.patch.object(manager, "_process_untracked_completed_bucket_locked", return_value=([], 0)), \
                mock.patch.object(manager, "_persist_downloads_state_locked"):
            manager._check_completed({})

        unwrap_mock.assert_not_called()


KEY = "0100000000001000:196608"


class StalePartialImportTests(unittest.TestCase):
    def setUp(self):
        manager._ensure_downloads_state_loaded()
        with manager._state_lock:
            manager._state["pending"] = {KEY: {
                "title_id": "0100000000001000",
                "version": 196608,
                "protocol": "usenet",
                "client_type": "sabnzbd",
                "expected_name": "Example Release NSW-GRP",
            }}
            manager._state["completed"] = set()
            manager._state["failed_releases"] = []
            manager._state["duplicates"] = []
        self.match = {"id": "nzo1", "name": "Example Release NSW-GRP", "path": "X:\\fixture-root\\x"}
        self.bucket = {"items": [self.match], "matched_ids": set(), "client_cfg": {"type": "sabnzbd"}}
        patches = [
            mock.patch.object(manager, "_match_completed_item", return_value=self.match),
            mock.patch.object(manager, "_resolve_completed_update_info", side_effect=lambda info, m: info),
            mock.patch.object(manager, "remove_completed_download", return_value=(True, "")),
            mock.patch.object(manager, "_persist_downloads_state_locked"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _run(self, moved, reason):
        with mock.patch.object(manager, "_move_completed_with_reason", return_value=(moved, reason)):
            with manager._state_lock:
                info = manager._state["pending"][KEY]
                return manager._process_tracked_completed_item_locked(KEY, info, self.bucket)

    def test_partial_import_with_stale_update_blacklists_release(self):
        moved = self._run(
            "X:\\fixture-root\\library\\Example Base.nsp",
            "duplicate update: downloaded v131072 is not newer than known v131072",
        )

        self.assertEqual(moved, ["X:\\fixture-root\\library\\Example Base.nsp"])
        failed = manager._state["failed_releases"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["name"], "Example Release NSW-GRP")
        self.assertTrue(failed[0].get("stale"))
        self.assertNotIn(KEY, manager._state["pending"])

    def test_import_without_requested_update_blacklists_release(self):
        root = _make_tmp_dir()
        self.addCleanup(shutil.rmtree, root, True)
        library = os.path.join(root, "library")
        os.makedirs(library)
        release = os.path.join(root, "Example Release NSW-GRP")
        _touch(os.path.join(release, "Example Base.nsp"))
        self.match["path"] = release

        with mock.patch.object(manager, "get_libraries_path", return_value=[library]):
            with manager._state_lock:
                info = manager._state["pending"][KEY]
                moved = manager._process_tracked_completed_item_locked(KEY, info, self.bucket)

        self.assertEqual(moved, [os.path.join(library, "Example Base.nsp")])
        failed = manager._state["failed_releases"]
        self.assertEqual([entry["reason"] for entry in failed], ["no update file found"])
        self.assertNotIn("stale", failed[0])

    def test_clean_import_does_not_blacklist(self):
        self._run("X:\\fixture-root\\library\\Example Update.nsp", None)
        self.assertEqual(manager._state["failed_releases"], [])


if __name__ == "__main__":
    unittest.main()
