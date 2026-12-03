"""Post-round result check (web version of py/runPostRoundResultCheck.py).

Fetches results for a round, updates fixtures, evaluates predictions via the
checkResultsVsPredictions procedure and awards dynamite.
"""
import json
import os
from datetime import datetime, timedelta

import requests

import dal

TOURNAMENT_ID = 17  # Premier League
SEASON_ID = 96668  # 26/27 season
FOOTAPI_HOST = "footapi7.p.rapidapi.com"
MATCH_FINISHED_CODE = 100
TEAM_NAMES_PATH = os.path.join(os.path.dirname(__file__), "team_names.json")


class PostRoundError(Exception):
    pass


def _current_round() -> int:
    with dal.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT GameWeek FROM gameweekmap WHERE DateFrom <= NOW() "
                "ORDER BY DateFrom DESC LIMIT 1"
            )
            row = cur.fetchone()
    if not row:
        raise PostRoundError("Could not determine the current game week")
    return int(row["GameWeek"])


def _fetch_events(round_number: int) -> list:
    api_key = os.environ.get("LMS_RAPIDAPI_KEY") or os.environ.get("RAPIDAPI_KEY")
    if not api_key:
        raise PostRoundError("No RapidAPI key configured (LMS_RAPIDAPI_KEY)")
    url = (f"https://{FOOTAPI_HOST}/api/tournament/{TOURNAMENT_ID}"
           f"/season/{SEASON_ID}/matches/round/{round_number}")
    headers = {"X-RapidAPI-Key": api_key, "X-RapidAPI-Host": FOOTAPI_HOST}
    try:
        response = requests.get(url, headers=headers, timeout=15)
        response.raise_for_status()
        return response.json()["events"]
    except (requests.RequestException, ValueError, KeyError) as exc:
        raise PostRoundError(f"Results API call failed: {exc}") from exc


def _prediction_snapshot(cur, round_number: int) -> dict:
    cur.execute(
        """SELECT p.PredictionID, p.UserName, p.TeamName, p.FixtureID,
                  p.PredictedResult, p.PredictionCorrect,
                  f.HomeTeam, f.AwayTeam
           FROM predictions p
           JOIN fixtureresults f ON f.FixtureId = p.FixtureID
           WHERE p.GameWeek = %s AND p.PredictionStatus = 'A'""",
        (round_number,),
    )
    return {r["PredictionID"]: r for r in cur.fetchall()}


def run_post_round_check(round_number: int | None = None) -> dict:
    round_number = round_number or _current_round()
    events = _fetch_events(round_number)
    with open(TEAM_NAMES_PATH, "r") as fh:
        team_names = json.load(fh)

    fixtures_updated = []
    fixtures_pending = []
    unmapped = []

    with dal.get_connection() as conn:
        with conn.cursor() as cur:
            for event in events:
                home = event["homeTeam"]["shortName"]
                away = event["awayTeam"]["shortName"]
                if event["status"]["code"] != MATCH_FINISHED_CODE:
                    fixtures_pending.append(f"{home} vs {away}")
                    continue
                if home not in team_names or away not in team_names:
                    unmapped.append(f"{home} vs {away}")
                    continue
                home_score = event["homeScore"]["normaltime"]
                away_score = event["awayScore"]["normaltime"]
                result = 1 if home_score > away_score else 2 if home_score == away_score else 3
                cur.execute(
                    """UPDATE fixtureresults
                       SET HomeTeamScore = %s, AwayTeamScore = %s, Result = %s
                       WHERE HomeTeam = %s AND AwayTeam = %s
                         AND KickOffTime BETWEEN
                           (SELECT DateFrom FROM gameweekmap WHERE GameWeek = %s)
                           AND (SELECT DateTo FROM gameweekmap WHERE GameWeek = %s)""",
                    (home_score, away_score, result,
                     team_names[home], team_names[away], round_number, round_number),
                )
                if cur.rowcount:
                    fixtures_updated.append({
                        "home": team_names[home], "away": team_names[away],
                        "score": f"{home_score} - {away_score}", "result": result,
                    })
            conn.commit()

            before = _prediction_snapshot(cur, round_number)
            cur.execute("CALL checkResultsVsPredictions")
            while cur.nextset():
                pass
            conn.commit()
            after = _prediction_snapshot(cur, round_number)

            predictions = []
            for pid, row in after.items():
                if row["PredictionCorrect"] is None:
                    continue
                if before.get(pid, {}).get("PredictionCorrect") == row["PredictionCorrect"]:
                    continue
                predictions.append({
                    "username": row["UserName"],
                    "team": row["TeamName"],
                    "outcome": "won" if row["PredictionCorrect"] == 1 else "lost",
                })

            # Dynamite: a correct prediction on a fixture whose KillerTeam matches the pick
            cur.execute(
                """SELECT p.UserName, p.FixtureID, u.id AS user_id
                   FROM predictions p
                   JOIN fixtureresults f ON f.FixtureId = p.FixtureID
                   JOIN users u ON u.username = p.UserName
                   WHERE p.GameWeek = %s AND p.PredictionCorrect = 1
                     AND f.KillerTeam IN (1, 3)
                     AND p.PredictedResult = f.KillerTeam
                     AND u.CompStatus = 'Playing'""",
                (round_number,),
            )
            candidates = cur.fetchall()
            expiry = (datetime.now() + timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
            dynamite = []
            for cand in candidates:
                # unique key (user, fixture) makes this idempotent across re-runs
                cur.execute(
                    """INSERT IGNORE INTO dynamite
                       (granted_to_user_fk, won_in_fixture_id, status, expiry)
                       VALUES (%s, %s, 1, %s)""",
                    (cand["user_id"], cand["FixtureID"], expiry),
                )
                if cur.rowcount:
                    dynamite.append({"username": cand["UserName"],
                                     "fixtureId": cand["FixtureID"]})
            conn.commit()

    return {
        "round": round_number,
        "fixtures_updated": fixtures_updated,
        "fixtures_pending": fixtures_pending,
        "unmapped": unmapped,
        "predictions": predictions,
        "dynamite": dynamite,
    }
