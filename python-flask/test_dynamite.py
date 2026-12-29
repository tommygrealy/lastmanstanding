import sqlite3
import unittest
from unittest.mock import patch

import app
import dal
from test_auto_picks import Clock, Connection  # Clock is fixed at 2026-11-22 18:00

FUTURE = "2026-11-22 19:30:00"
PAST = "2026-11-22 17:59:59"


class DynamiteTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.executescript(f"""
            CREATE TABLE users (id INTEGER, username TEXT, lives INTEGER, CompStatus TEXT);
            CREATE TABLE dynamite (dynamite_id INTEGER, granted_to_user_fk INTEGER,
                                   target_user_fk INTEGER, won_in_fixture_id INTEGER,
                                   status INTEGER, updated_at TEXT, expiry TEXT);
            INSERT INTO users VALUES (1, 'alice', 3, 'Playing'), (2, 'bob', 3, 'Playing'),
                                     (3, 'carol', 1, 'Playing'), (4, 'dave', 0, 'Eliminated');
            INSERT INTO dynamite VALUES
                (10, 1, NULL, 100, 1, '2026-11-22 10:00:00', '{FUTURE}'),
                (11, 1, NULL, 101, 1, '2026-11-20 10:00:00', '{PAST}'),
                (12, 1, 2,    102, 0, '2026-11-20 11:00:00', '{FUTURE}'),
                (20, 2, NULL, 100, 1, '2026-11-22 11:00:00', '{FUTURE}');
            -- Stands in for MySQL's ON UPDATE CURRENT_TIMESTAMP
            CREATE TRIGGER touch AFTER UPDATE OF status ON dynamite BEGIN
                UPDATE dynamite SET updated_at = '2026-11-22 18:00:00'
                WHERE dynamite_id = NEW.dynamite_id;
            END;
        """)
        users = {str(i): {"id": i, "username": name, "email": "", "PrivLevel": 1}
                 for i, name in ((1, "alice"), (2, "bob"))}
        for patcher in (
            patch.object(dal, "get_connection", side_effect=lambda: Connection(self.db)),
            patch.object(dal, "datetime", Clock),
            patch.object(dal, "get_user_by_id", side_effect=lambda uid: users[str(uid)]),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        flask_app = app.create_app()
        flask_app.config["TESTING"] = True
        self.alice = self.login(flask_app, "1")
        self.bob = self.login(flask_app, "2")

    def login(self, flask_app, user_id):
        client = flask_app.test_client()
        with client.session_transaction() as session:
            session["_user_id"] = user_id
            session["_fresh"] = True
        return client

    def options(self, client):
        return client.get("/api/dynamite-options").get_json()

    def drop(self, client, dynamite_id, target, last_update=None):
        return client.post("/api/drop-dynamite", data={
            "user_last_update": last_update or dal.get_dynamite_last_updated(),
            "drop_on_user": target, "dynamite_id": dynamite_id}).get_json()

    def state(self):
        return [[tuple(r) for r in self.db.execute(f"SELECT * FROM {t}")]
                for t in ("users", "dynamite")]

    def user(self, username):
        return tuple(self.db.execute("SELECT lives, CompStatus FROM users WHERE username = ?",
                                     (username,)).fetchone())

    def assert_rejected(self, reason, *args):
        before = self.state()
        response = self.drop(*args)
        self.assertEqual((response["status"], response["reason"]), (0, reason))
        self.assertTrue(response["message"])
        self.assertEqual(self.state(), before)

    def test_options_hide_expired_and_used(self):
        self.assertEqual([r["dynamite_id"] for r in self.options(self.alice)], [10])

    def test_no_options_when_all_expired(self):
        self.db.execute("UPDATE dynamite SET expiry = ?", (PAST,))
        self.assertEqual(self.options(self.alice)["reason"], "No dynamite")

    def test_drop_takes_a_life_and_uses_dynamite(self):
        response = self.drop(self.alice, 10, "bob")
        self.assertEqual(response, {"status": 1, "reason": {"player_hit": "bob",
                                                            "lives_remaining": 2}})
        self.assertEqual(self.user("bob"), (2, "Playing"))
        row = self.db.execute("SELECT status, target_user_fk FROM dynamite "
                              "WHERE dynamite_id = 10").fetchone()
        self.assertEqual(tuple(row), (0, 2))

    def test_last_life_eliminates(self):
        self.assertEqual(self.drop(self.alice, 10, "carol")["reason"]["lives_remaining"], 0)
        self.assertEqual(self.user("carol"), (0, "Eliminated"))

    def test_older_dynamite_is_not_blocked_by_a_newer_award(self):
        # Alice's row is older than Bob's, which used to look like stale data
        shown = self.options(self.alice)[0]["updated_at"]
        self.assertEqual(self.drop(self.alice, 10, "bob", shown)["reason"],
                         {"player_hit": "bob", "lives_remaining": 2})

    def test_drop_by_another_user_is_stale_until_refresh(self):
        shown = self.options(self.alice)[0]["updated_at"]
        self.drop(self.bob, 20, "carol")
        self.assertEqual(self.drop(self.alice, 10, "bob", shown)["reason"], "stale data")
        self.assertEqual(self.user("bob"), (3, "Playing"))
        shown = self.options(self.alice)[0]["updated_at"]
        self.assertEqual(self.drop(self.alice, 10, "bob", shown)["reason"]["lives_remaining"], 2)

    def test_rejects_expired(self):
        self.assert_rejected("dynamite unavailable", self.alice, 11, "bob")

    def test_expires_exactly_at_the_deadline(self):
        self.db.execute("UPDATE dynamite SET expiry = '2026-11-22 18:00:00'")
        self.db.commit()
        self.assert_rejected("dynamite unavailable", self.alice, 10, "bob")

    def test_rejects_reuse(self):
        self.drop(self.alice, 10, "bob")
        self.assert_rejected("dynamite unavailable", self.alice, 10, "bob")

    def test_rejects_another_users_dynamite(self):
        self.assert_rejected("dynamite unavailable", self.alice, 20, "carol")

    def test_bad_target_does_not_use_up_dynamite(self):
        for target in ("dave", "nobody"):
            with self.subTest(target=target):
                self.assert_rejected("target unavailable", self.alice, 10, target)

    def test_non_numeric_id_is_invalid(self):
        self.assertEqual(self.drop(self.alice, "abc", "bob")["message"], "Invalid request")


if __name__ == "__main__":
    unittest.main()
