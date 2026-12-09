import os
import tempfile
import unittest
from unittest.mock import patch

from coros.coros_db import CorosDB
from garmin.garmin_db import GarminDB
from sqlite_db import SqliteDB


class ActivityDiscoveryTest(unittest.TestCase):
    def test_rediscovery_preserves_history_and_inserts_new_ids_once(self):
        for source, cls in (("garmin", GarminDB), ("coros", CorosDB)):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, "history.db")
                with patch("sqlite_db.DB_DIR", tmp):
                    db = cls(path)
                    db.initDB()
                    def row(activity_id):
                        return (activity_id,) if source == "garmin" else (activity_id, 4)

                    db.saveActivity(*row(1))
                    db.saveActivity(*row(2))
                    db.updateSyncStatus(1)
                    db.updateExceptionSyncStatus(2)
                    db.saveActivities(row(i) for i in ("1", 2, 3, "3"))
                    with SqliteDB(path) as cursor:
                        dest = "coros" if source == "garmin" else "garmin"
                        rows = cursor.execute(
                            f"SELECT activity_id, is_sync_{dest} FROM {source}_activity ORDER BY id"
                        ).fetchall()
                    self.assertEqual(rows, [(1, 1), (2, 2), (3, 0)])
                    with self.assertRaises(ValueError):
                        def broken_rows():
                            yield row(4)
                            raise ValueError("incomplete listing")
                        db.saveActivities(broken_rows())
                    expected = [2, 3] if source == "garmin" else [{"id": i, "sportType": 4} for i in (2, 3)]
                    self.assertEqual(db.getUnSyncActivity(), expected)
