import unittest
from unittest import mock

from app.downloads import manager

from _state_isolation import isolate_downloads_state, restore_downloads_state


def setUpModule():
    isolate_downloads_state()


def tearDownModule():
    restore_downloads_state()


TITLE_ID = "0100000000AAA000"
KEY = f"{TITLE_ID}:196608"
OTHER_KEY = "0100000000BBB000:131072"


def _missing(title_id=TITLE_ID, version=196608):
    return [{"title_id": title_id, "title_name": "Example Title", "version": version}]


class PruneStaleCompletedTests(unittest.TestCase):
    def setUp(self):
        manager._ensure_downloads_state_loaded()
        with manager._state_lock:
            manager._state["pending"] = {}
            manager._state["completed"] = {KEY, OTHER_KEY}
            manager._state["failed_releases"] = []
        manager._completed_at.clear()
        patcher = mock.patch.object(manager, "_persist_downloads_state_locked")
        self.persist = patcher.start()
        self.addCleanup(patcher.stop)

    def test_completed_key_for_missing_version_is_pruned(self):
        pruned = manager._prune_stale_completed(_missing())
        self.assertEqual(pruned, [KEY])
        self.assertNotIn(KEY, manager._state["completed"])
        self.assertIn(OTHER_KEY, manager._state["completed"])
        self.persist.assert_called_once()
        self.assertFalse(manager._already_tracked(KEY))

    def test_recent_completion_waits_for_library_scan(self):
        with manager._state_lock:
            manager._mark_completed_locked(KEY)
        now = manager._completed_at[KEY] + 60
        self.assertEqual(manager._prune_stale_completed(_missing(), now=now), [])
        self.assertIn(KEY, manager._state["completed"])
        later = manager._completed_at[KEY] + manager._COMPLETED_STALE_GRACE_SECONDS + 1
        self.assertEqual(manager._prune_stale_completed(_missing(), now=later), [KEY])

    def test_pending_key_is_kept(self):
        with manager._state_lock:
            manager._state["pending"] = {KEY: {"title_id": TITLE_ID, "version": 196608}}
        self.assertEqual(manager._prune_stale_completed(_missing()), [])
        self.assertIn(KEY, manager._state["completed"])

    def test_owned_versions_are_untouched(self):
        self.assertEqual(manager._prune_stale_completed([]), [])
        self.assertEqual(manager._state["completed"], {KEY, OTHER_KEY})
        self.persist.assert_not_called()


class ProcessDownloadsTests(unittest.TestCase):
    def setUp(self):
        manager._ensure_downloads_state_loaded()
        with manager._state_lock:
            manager._state["pending"] = {}
            manager._state["completed"] = {KEY}
            manager._state["failed_releases"] = []
        manager._completed_at.clear()
        patches = [
            mock.patch.object(manager, "_persist_downloads_state_locked"),
            mock.patch.object(manager, "_get_configured_protocols", return_value=["usenet"]),
            mock.patch.object(manager, "_get_download_activity_snapshot", return_value={}),
            mock.patch.object(manager, "_restore_pending_from_active"),
            mock.patch.object(manager, "_reconcile_missing_pending_downloads"),
            mock.patch.object(manager, "_retry_failed_pending_downloads"),
            mock.patch.object(manager, "_check_completed"),
            mock.patch.object(manager, "_get_missing_updates", return_value=_missing()),
            mock.patch.object(manager, "ProwlarrClient"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.downloads = {"prowlarr": {"url": "http://prowlarr.test", "api_key": "test"}}

    def test_stale_completed_update_is_searched_again(self):
        with mock.patch.object(
            manager, "_search_and_queue", return_value=(True, "Queued download.")
        ) as search:
            manager._process_downloads(self.downloads)
        search.assert_called_once()
        self.assertEqual(search.call_args.kwargs["update"]["version"], 196608)
        self.assertNotIn(KEY, manager._state["completed"])

    def test_unqueued_search_is_logged(self):
        with mock.patch.object(
            manager, "_search_and_queue", return_value=(False, "No matching results found.")
        ):
            with self.assertLogs(manager.logger, level="INFO") as logs:
                manager._process_downloads(self.downloads)
        self.assertTrue(any("No matching results found." in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
