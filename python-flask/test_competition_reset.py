import sqlite3
import unittest
from unittest.mock import patch

import app
import dal
from test_auto_picks import Connection

INITIAL = [("alice", 0, "Paid", "Eliminated"), ("bob", 2, "Paid", "Playing")]


class CompetitionResetTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE users (username TEXT, lives INTEGER, "
                        "PaymentStatus TEXT, CompStatus TEXT)")
        self.db.executemany("INSERT INTO users VALUES (?, ?, ?, ?)", INITIAL)
        self.db.commit()
        patcher = patch.object(dal, "get_connection", side_effect=lambda: Connection(self.db))
        patcher.start()
        self.addCleanup(patcher.stop)
        flask_app = app.create_app()
        flask_app.config["TESTING"] = True
        self.client = flask_app.test_client()

    def login(self, privilege):
        user = {"id": 1, "username": "admin", "email": "admin@example.test",
                "PrivLevel": privilege}
        patcher = patch.object(dal, "get_user_by_id", return_value=user)
        patcher.start()
        self.addCleanup(patcher.stop)
        with self.client.session_transaction() as session:
            session["_user_id"] = "1"
            session["_fresh"] = True

    def reset(self, **data):
        return self.client.post("/api/reset-competition", data=data)

    def users(self):
        return [tuple(r) for r in self.db.execute("SELECT * FROM users ORDER BY username")]

    def test_reset_updates_only_lives_and_payment_status(self):
        self.login(3)
        self.assertEqual(self.reset(confirmation="YES").get_json()["status"], 1)
        self.assertEqual(self.users(), [("alice", 3, "Pending", "Eliminated"),
                                        ("bob", 3, "Pending", "Playing")])

    def test_requires_exact_confirmation(self):
        self.login(3)
        for data in ({}, {"confirmation": "yes"}, {"confirmation": "YES "}):
            with self.subTest(data=data):
                self.assertEqual(self.reset(**data).status_code, 400)
        self.assertEqual(self.users(), INITIAL)

    def test_non_admin_is_rejected(self):
        self.login(1)
        self.assertEqual(self.reset(confirmation="YES").status_code, 403)
        self.assertEqual(self.users(), INITIAL)

    def test_admin_page_has_reset_button(self):
        self.login(3)
        self.assertIn(b'id="btnCompetitionReset"', self.client.get("/admin").data)


if __name__ == "__main__":
    unittest.main()
