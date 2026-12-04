"""锁定“先提交终态再返回拒绝”的事务契约。"""
from pathlib import Path
from tempfile import TemporaryDirectory
import sqlite3
import unittest

from service.errors import ServiceError
from service.storage import CommittedRejection, Storage


class CommittedRejectionTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "tx.sqlite3"

    def storage(self):
        return Storage(self.path, lambda db: db.execute(
            "CREATE TABLE IF NOT EXISTS flags(name TEXT PRIMARY KEY, state TEXT)"))

    def test_committed_rejection_persists_writes_before_propagating(self):
        storage = self.storage()
        with storage.connection() as db:
            with self.assertRaises(CommittedRejection) as caught:
                with storage.committing_transaction(db):
                    db.execute("INSERT INTO flags VALUES('o1','deactivated')")
                    raise CommittedRejection(
                        ServiceError(409, "order_deactivated", "stopped"))
            self.assertIsInstance(caught.exception.error, ServiceError)
            self.assertEqual(caught.exception.error.code, "order_deactivated")
            # 事务已提交：同连接随后能读到终态。
            row = db.execute("SELECT state FROM flags WHERE name='o1'").fetchone()
            self.assertEqual(row[0], "deactivated")

    def test_terminal_state_survives_across_a_new_connection(self):
        storage = self.storage()
        with storage.connection() as db:
            with self.assertRaises(CommittedRejection):
                with storage.committing_transaction(db):
                    db.execute("INSERT INTO flags VALUES('o1','deactivated')")
                    raise CommittedRejection(
                        ServiceError(409, "order_deactivated", "stopped"))
        # 重新打开连接，终态仍在（确为提交而非仅连接内可见）。
        with storage.connection() as db:
            row = db.execute("SELECT state FROM flags WHERE name='o1'").fetchone()
            self.assertEqual(row[0], "deactivated")

    def test_plain_transaction_still_rolls_back_on_error(self):
        storage = self.storage()
        with storage.connection() as db:
            with self.assertRaises(RuntimeError):
                with storage.transaction(db):
                    db.execute("INSERT INTO flags VALUES('o1','pending')")
                    raise RuntimeError("boom")
            count = db.execute("SELECT count(*) FROM flags").fetchone()[0]
            self.assertEqual(count, 0)

    def test_committed_rejection_rolls_back_other_errors(self):
        storage = Storage(self.path, lambda db: db.execute(
            "CREATE TABLE IF NOT EXISTS only_one(name TEXT PRIMARY KEY)"))
        with storage.connection() as db:
            with self.assertRaises(sqlite3.IntegrityError):
                with storage.committing_transaction(db):
                    db.execute("INSERT INTO only_one VALUES('a')")
                    db.execute("INSERT INTO only_one VALUES('a')")  # 主键冲突
            self.assertEqual(db.execute("SELECT count(*) FROM only_one").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
