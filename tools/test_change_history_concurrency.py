"""First UI readers and the first source recorder may arrive simultaneously."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import patch
from tools.test_conversations import ConversationFixture
from loop import change_history as H
from loop import code_service as C


class HistoryConcurrencyTests(ConversationFixture,unittest.TestCase):
    def test_code_operation_first_readers_and_writer_share_safe_initialization(self):
        barrier=threading.Barrier(8)
        def request(index):
            barrier.wait()
            with C.database() as db:
                if index==0:
                    db.execute('INSERT INTO operations(id,thread,data) VALUES(?,?,?)',('fixture','thread','{}'))
                    time.sleep(.04)
                else:db.execute('SELECT COUNT(*) FROM operations').fetchone()
            return True
        with ThreadPoolExecutor(max_workers=8) as pool:self.assertTrue(all(pool.map(request,range(8))))
    def test_simultaneous_first_open_and_writer_do_not_fail_wal_initialization(self):
        for attempt in range(6):
            root=self.root/str(attempt);root.mkdir()
            barrier=threading.Barrier(8)
            def request(index):
                barrier.wait()
                with H.database() as db:
                    if index==0:
                        db.execute('INSERT INTO snapshots VALUES(?,?)',('fixture','{}'))
                        time.sleep(.04)
                    else:db.execute('SELECT COUNT(*) FROM changes').fetchone()
                return True
            with patch.object(H.W,'home',return_value=root),ThreadPoolExecutor(max_workers=8) as pool:
                self.assertTrue(all(pool.map(request,range(8))))


if __name__=='__main__':unittest.main()
