import sqlite3
import unittest
from unittest.mock import patch

import app
import dal
from test_auto_picks import Connection

INITIAL = [("alice", 0, "Paid", "Eliminated"), ("bob", 2, "Paid", "Playing")]
PREDICTIONS = [
    ("2026-12-01 10:00:00", "MANUAL", 1, 14, 100, "alice", "Arsenal", 1, "A", 0),
    ("2026-12-01 11:00:00", "AUTO", 2, 14, 101, "bob", "Chelsea", 3, "A", 2),
    ("2026-12-08 11:00:00", "MANUAL", 3, 15, 102, "bob", "Everton", 1, "A", None),
]


class CompetitionResetTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE users (username TEXT, lives INTEGER, "
                        "PaymentStatus TEXT, CompStatus TEXT)")
        self.db.executemany("INSERT INTO users VALUES (?, ?, ?, ?)", INITIAL)
        columns = ("DateTimeEntered TEXT, EntryType TEXT, PredictionID INTEGER, GameWeek INTEGER, "
                   "FixtureID INTEGER, UserName TEXT, TeamName TEXT, PredictedResult INTEGER, "
                   "PredictionStatus TEXT, PredictionCorrect INTEGER")
        self.db.execute(f"CREATE TABLE predictions ({columns})")
        self.db.execute(f"CREATE TABLE predictions_archive ({columns}, ArchivedAt TEXT)")
        self.db.executemany("INSERT INTO predictions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            PREDICTIONS)
        # An older archived row that shares a PredictionID with a live one
        self.db.execute("INSERT INTO predictions_archive VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                        PREDICTIONS[0])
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

    def predictions(self):
        return [tuple(r) for r in self.db.execute("SELECT * FROM predictions ORDER BY PredictionID")]

    def test_reset_moves_predictions_to_archive(self):
        self.login(3)
        self.assertEqual(dal.get_previously_selected_teams("bob"), ["Chelsea", "Everton"])
        self.assertIn("3 predictions archived", self.reset(confirmation="YES").get_json()["reason"])
        self.assertEqual(self.predictions(), [])
        self.assertEqual(dal.get_previously_selected_teams("bob"), [])
        rows = [tuple(r) for r in self.db.execute(
            "SELECT * FROM predictions_archive WHERE ArchivedAt IS NOT NULL ORDER BY PredictionID")]
        self.assertEqual([r[:-1] for r in rows], PREDICTIONS)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM predictions_archive").fetchone()[0], 4)

    def test_failure_part_way_commits_nothing(self):
        self.db.execute("CREATE TRIGGER fail BEFORE UPDATE ON users "
                        "BEGIN SELECT RAISE(ABORT, 'boom'); END")
        self.db.commit()
        with self.assertRaises(sqlite3.Error):
            dal.reset_competition()
        self.db.rollback()  # PyMySQL does this by closing the connection
        self.assertEqual(self.predictions(), PREDICTIONS)
        self.assertEqual(self.users(), INITIAL)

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
        self.assertEqual(self.predictions(), PREDICTIONS)

    def test_non_admin_is_rejected(self):
        self.login(1)
        self.assertEqual(self.reset(confirmation="YES").status_code, 403)
        self.assertEqual(self.users(), INITIAL)

    def test_admin_page_has_reset_button(self):
        self.login(3)
        self.assertIn(b'id="btnCompetitionReset"', self.client.get("/admin").data)


if __name__ == "__main__":
    unittest.main()
