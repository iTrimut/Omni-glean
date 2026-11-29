"""Isolated check that a custom archive is the only archive written."""
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch
import monitor

class SingleArchiveTests(unittest.TestCase):
    def test_collected_records_are_archived_once(self):
        db=sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE source_health (source TEXT PRIMARY KEY,last_attempt TEXT,last_success TEXT,count INTEGER,error TEXT)')
        db.execute('CREATE TABLE posts (source TEXT,id TEXT)')
        records=[{'source':'douyin','id':'1','published_at':'2026-11-25T08:00:00+08:00'}]
        collector=Mock(spec=['fetch_posts'])
        collector.fetch_posts.return_value=records
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            archive=Mock(return_value={'created':1,'updated':0,'errors':[]})
            with patch.object(monitor,'STATE',root), patch.object(monitor,'ARCHIVE',root/'custom'), patch.object(monitor.importlib,'import_module',return_value=collector), patch.object(monitor.archive_md,'sync_source_records',archive):
                result=monitor.collect(db,['douyin'],10)
            self.assertTrue(result['douyin']['ok'])
            archive.assert_called_once_with(records,root/'custom')

if __name__ == '__main__':
    unittest.main()
