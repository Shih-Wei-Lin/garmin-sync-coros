import subprocess
import sys
import unittest
from contextlib import chdir, redirect_stdout
from datetime import date
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from zipfile import ZipFile

from cryptography.fernet import Fernet

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from coros.coros_client import CorosActivityUploadError
from garmin.personal_sync import CorosUploader, list_activity_ids, sync
from garmin.sync_state import SyncState


class PersonalSyncTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.remote = str(self.directory / 'remote.git')
        checkout = self.directory / 'checkout'
        subprocess.run(['git', 'init', '-q', '--bare', self.remote], check=True)
        subprocess.run(['git', 'init', '-q', str(checkout)], check=True)
        self.enterContext(chdir(checkout))
        self.enterContext(redirect_stdout(StringIO()))
        self.key = Fernet.generate_key().decode()
        self.store = SyncState(self.key, self.remote)
        self.today = date(2026, 12, 2)
        self.state = {'start_date': '2026-12-01', 'last_scan': None, 'activities': {}}
        self.garmin = Mock()
        self.garmin.search_activities.side_effect = lambda **args: (
            [] if args['start'] else [{'activityId': 456}, {'activityId': 123}]
        )
        zipped = BytesIO()
        with ZipFile(zipped, 'w') as archive:
            archive.writestr('activity.fit', b'fit')
        self.garmin.download_activity.return_value = zipped.getvalue()
        self.uploader = Mock()
        self.uploader.upload.return_value = ('user/file.zip', 'checksum')
        self.uploader.coros.uploadActivity.return_value = True

    def run_sync(self, **options):
        return sync(self.garmin, self.uploader, self.store, self.state, self.today, self.directory, **options)

    def test_preview_downloads_one_zip_and_never_uploads_or_saves(self):
        self.assertEqual(self.run_sync(preview=True), 0)
        self.garmin.download_activity.assert_called_once_with('123')
        self.uploader.upload.assert_not_called()
        self.assertIsNone(self.store.load())

    def test_persisted_success_survives_new_runner_and_is_not_reuploaded(self):
        self.assertEqual(self.run_sync(limit=1), 0)
        self.assertEqual(self.store.load()['activities'], {'123': 'synced'})
        self.store = SyncState(self.key, self.remote)
        self.state = self.store.load()
        self.garmin.download_activity.reset_mock()
        self.assertEqual(self.run_sync(), 0)
        self.garmin.download_activity.assert_called_once_with('456')
        self.assertEqual(self.store.load()['activities'], {'123': 'synced', '456': 'synced'})
        self.garmin.download_activity.reset_mock()
        self.assertEqual(self.run_sync(), 0)
        self.garmin.download_activity.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, 'Could not read encrypted sync state'):
            SyncState(Fernet.generate_key().decode(), self.remote).load()

    def test_unknown_import_result_is_saved_before_request_and_not_resent(self):
        def import_activity(*args):
            self.assertEqual(SyncState(self.key, self.remote).load()['activities']['123'], 'importing')
            raise CorosActivityUploadError('Failed')

        self.uploader.coros.uploadActivity.side_effect = import_activity
        self.assertEqual(self.run_sync(limit=1), 1)
        self.state = self.store.load()
        self.uploader.coros.uploadActivity.side_effect = None
        self.garmin.download_activity.reset_mock()
        self.assertEqual(self.run_sync(), 1)
        self.garmin.download_activity.assert_called_once_with('456')

    def test_failed_download_keeps_the_scan_window_open(self):
        self.garmin.download_activity.side_effect = [OSError(), b'not a zip']
        self.assertEqual(self.run_sync(), 1)
        self.uploader.upload.assert_not_called()
        self.assertIsNone(self.store.load()['last_scan'])

    def test_stale_writer_cannot_replace_sync_progress(self):
        self.store.save(self.state)
        stale = SyncState(self.key, self.remote)
        self.assertEqual(stale.load(), self.state)
        self.state['activities']['123'] = 'synced'
        self.store.save(self.state)
        with self.assertRaisesRegex(RuntimeError, 'push'):
            stale.save({'start_date': '2026-12-01', 'last_scan': None, 'activities': {}})
        self.assertEqual(self.store.load(), self.state)

    def test_pagination_handles_small_pages_and_checks_repeated_responses(self):
        self.assertEqual(list_activity_ids(self.garmin, self.today, self.today), ['123', '456'])
        self.garmin.search_activities.side_effect = None
        self.garmin.search_activities.return_value = [{'activityId': 123}]
        with self.assertRaisesRegex(ValueError, 'repeated activity page'):
            list_activity_ids(self.garmin, self.today, self.today)

    def test_uploader_reuses_storage_across_activities(self):
        path = self.directory / 'activity.zip'
        path.write_bytes(b'zip')
        coros = Mock(regionId=1, accessToken='token', userId='user')
        uploader = CorosUploader(coros)
        with patch('garmin.personal_sync.AwsOssClient') as storage:
            uploader.upload(path)
            uploader.upload(path)
            storage.assert_called_once_with('token', 1)
            self.assertEqual(storage.return_value.multipart_upload.call_count, 2)


if __name__ == '__main__':
    unittest.main()
