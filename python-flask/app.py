"""
Last Man Standing — Python Flask application.

Replaces the PHP web application. All REST endpoints keep parity with the
original PHP restServices/ paths so that the existing JavaScript frontend
can be adapted with minimal changes.
"""

import os
import secrets
import time
from datetime import datetime

import requests
from flask import (
    Flask,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_login import (
    LoginManager,
    UserMixin,
    current_user,
    login_required,
    login_user,
    logout_user,
)

import dal
import email_notifier
import post_round

FOOTAPI_LIVE_MATCHES_URL = "https://footapi7.p.rapidapi.com/api/matches/live"
FOOTAPI_HOST = "footapi7.p.rapidapi.com"


def _format_fixture_kickoff(value) -> str:
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d %H:%M")
    return str(value)[:16]


def _format_public_kickoff(value) -> str:
    if not hasattr(value, "strftime"):
        return str(value)

    day_name = value.strftime("%A")
    hour = value.strftime("%I").lstrip("0") or "12"
    minute = value.strftime("%M")
    suffix = value.strftime("%p")
    formatted_time = f"{hour}{suffix}" if minute == "00" else f"{hour}:{minute}{suffix}"
    return f"{day_name} at {formatted_time}"


def _parse_datetime_local(value: str) -> datetime:
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    raise ValueError("Invalid datetime")


def _safe_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _kickoff_epoch(kickoff_value):
    if hasattr(kickoff_value, "timestamp"):
        return int(kickoff_value.timestamp())
    if isinstance(kickoff_value, str):
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
            try:
                return int(datetime.strptime(kickoff_value, fmt).timestamp())
            except ValueError:
                continue
    return None


def _should_fetch_live_matches(selections: list[dict], now_epoch: int) -> bool:
    two_hours_ago = now_epoch - (2 * 60 * 60)
    for selection in selections:
        kickoff_epoch = _kickoff_epoch(selection.get("KickOffTime"))
        if kickoff_epoch is None:
            continue
        if two_hours_ago <= kickoff_epoch <= now_epoch:
            return True
    return False


def _calculate_elapsed_minutes(status_code, period_start_timestamp, now_epoch: int):
    code = _safe_int(status_code)
    period_start = _safe_int(period_start_timestamp)
    if code not in (6, 7) or period_start is None:
        return None

    elapsed_seconds = now_epoch - period_start
    if elapsed_seconds < 0:
        elapsed_seconds = 0
    if code == 7:
        elapsed_seconds += 45 * 60
    return int(elapsed_seconds // 60)


def _prediction_currently_correct(predicted_team: str, home_team: str, away_team: str,
                                  home_score: int, away_score: int) -> bool:
    if home_score == away_score:
        return False
    if predicted_team == home_team:
        return home_score > away_score
    if predicted_team == away_team:
        return away_score > home_score
    return False


def _fetch_inprogress_live_events_by_match_id(match_ids: set[int]) -> dict[int, dict]:
    if not match_ids:
        return {}

    rapidapi_key = os.environ.get("LMS_RAPIDAPI_KEY") or os.environ.get("RAPIDAPI_KEY")
    if not rapidapi_key:
        return {}

    headers = {
        "X-RapidAPI-Key": rapidapi_key,
        "X-RapidAPI-Host": FOOTAPI_HOST,
    }

    try:
        response = requests.get(FOOTAPI_LIVE_MATCHES_URL, headers=headers, timeout=5)
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError):
        return {}

    events = payload.get("events")
    if not isinstance(events, list):
        return {}

    inprogress_events: dict[int, dict] = {}
    for event in events:
        if not isinstance(event, dict):
            continue
        event_id = _safe_int(event.get("id"))
        if event_id is None or event_id not in match_ids:
            continue
        status = event.get("status") or {}
        if status.get("type") != "inprogress":
            continue
        inprogress_events[event_id] = event
    return inprogress_events


def _add_live_match_status_to_selections(selections: list[dict]) -> None:
    if not selections:
        return

    now_epoch = int(time.time())
    if not _should_fetch_live_matches(selections, now_epoch):
        return

    match_ids = {
        _safe_int(row.get("FootApiMatchId"))
        for row in selections
        if _safe_int(row.get("FootApiMatchId")) is not None
    }
    live_events = _fetch_inprogress_live_events_by_match_id(match_ids)
    if not live_events:
        return

    for row in selections:
        match_id = _safe_int(row.get("FootApiMatchId"))
        if match_id is None:
            continue
        event = live_events.get(match_id)
        if not event:
            continue

        home_score = _safe_int((event.get("homeScore") or {}).get("current"))
        away_score = _safe_int((event.get("awayScore") or {}).get("current"))
        elapsed_minutes = _calculate_elapsed_minutes(
            (event.get("status") or {}).get("code"),
            (event.get("time") or {}).get("currentPeriodStartTimestamp"),
            now_epoch,
        )
        if home_score is None or away_score is None or elapsed_minutes is None:
            continue

        is_correct = _prediction_currently_correct(
            row.get("PredictedTeam"),
            row.get("HomeTeam"),
            row.get("AwayTeam"),
            home_score,
            away_score,
        )

        row["LiveStatusText"] = f"In Progress ({elapsed_minutes} mins): {home_score} - {away_score}"
        row["LivePredictionCorrect"] = is_correct
        row["LivePredictionIndicator"] = "🟢" if is_correct else "🔴"


def _build_form_guide(history: list[dict]) -> dict[str, str]:
    formguide: dict[str, str] = {}
    for row in history:
        result = row.get("Result")
        home_team = row["HomeTeam"]
        away_team = row["AwayTeam"]
        if result == 1:
            formguide[home_team] = formguide.get(home_team, "") + " 🟢"
            formguide[away_team] = formguide.get(away_team, "") + " 🔴"
        elif result == 2:
            formguide[home_team] = formguide.get(home_team, "") + " 🟡"
            formguide[away_team] = formguide.get(away_team, "") + " 🟡"
        elif result == 3:
            formguide[home_team] = formguide.get(home_team, "") + " 🔴"
            formguide[away_team] = formguide.get(away_team, "") + " 🟢"
    return formguide


def _build_pick_button_label(team_name: str, form_guide: dict[str, str],
                             selected: int, killer_selected: int) -> str:
    killer_flag = "🧨 " if selected == killer_selected else ""
    return f"{killer_flag}{team_name}{form_guide.get(team_name, '')}"


# ---------------------------------------------------------------------------
# Application factory
# ---------------------------------------------------------------------------

def create_app() -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("LMS_SECRET_KEY", "change-me-in-production")

    # ----- Flask-Login setup -----
    login_manager = LoginManager(app)
    login_manager.login_view = "login"

    class User(UserMixin):
        def __init__(self, row: dict):
            self.id = row["id"]
            self.username = row["username"]
            self.full_name = row.get("FullName", "")
            self.email = row["email"]
            self.priv_level = row.get("PrivLevel", 1)
            self.comp_status = row.get("CompStatus", "Playing")
            self.payment_status = row.get("PaymentStatus", "Pending")
            self.lives = row.get("lives", 3)
            self.league_id = row.get("league_id")

        def to_dict(self) -> dict:
            return {
                "id": self.id,
                "username": self.username,
                "FullName": self.full_name,
                "email": self.email,
                "PrivLevel": self.priv_level,
                "CompStatus": self.comp_status,
                "PaymentStatus": self.payment_status,
                "lives": self.lives,
                "league_id": self.league_id,
            }

    @login_manager.user_loader
    def load_user(user_id):
        row = dal.get_user_by_id(int(user_id))
        return User(row) if row else None

    @app.context_processor
    def inject_lms_template_context():
        if not current_user.is_authenticated:
            return {"lms_current_user": "", "lms_user_status": None}
        return {
            "lms_current_user": current_user.username,
            "lms_user_status": {
                "CompStatus": current_user.comp_status,
                "PaymentStatus": current_user.payment_status,
            },
        }

    def build_home_page_context() -> dict:
        active_gameweek = dal.get_active_gameweek()
        selection_deadline = active_gameweek["DateFrom"] if active_gameweek else None
        selection_window_open = bool(selection_deadline and datetime.now() < selection_deadline)

        current_selection = None
        fixtures = []
        public_selections = []
        public_selections_label = ""
        message_inform_select = ""

        if selection_window_open:
            public_selections_label = "This week's predictions will appear here after the deadline"
            current_selection_rows = dal.get_user_selection_for_this_week(current_user.username)
            if current_selection_rows:
                current_selection = current_selection_rows[0]
            else:
                previously_selected = set(dal.get_previously_selected_teams(current_user.username))
                form_guide = _build_form_guide(dal.get_results_history(50))
                for fixture in dal.get_this_weeks_fixtures():
                    killer_selected = int(fixture.get("KillerTeam") or 0)
                    fixture["kickoff_display"] = _format_fixture_kickoff(fixture.get("KickOffTime"))
                    fixture["killer_selected"] = killer_selected
                    fixture["home_available"] = fixture["HomeTeam"] not in previously_selected
                    fixture["away_available"] = fixture["AwayTeam"] not in previously_selected
                    fixture["home_button_label"] = _build_pick_button_label(
                        fixture["HomeTeam"], form_guide, 1, killer_selected
                    )
                    fixture["away_button_label"] = _build_pick_button_label(
                        fixture["AwayTeam"], form_guide, 3, killer_selected
                    )
                    fixtures.append(fixture)

                if fixtures:
                    message_inform_select = "Please select one match winner from the list of fixtures below"
        elif active_gameweek:
            message_inform_select = "Submission deadline for the current game week has passed"
            public_selections_label = "This week's predictions:"
            week_selections = dal.get_selections_for_gameweek(active_gameweek["GameWeek"])
            _add_live_match_status_to_selections(week_selections)
            for selection in week_selections:
                dynamite = ""
                if selection.get("KillerTeam") is not None:
                    if selection["PredictedTeam"] == selection["HomeTeam"] and selection["KillerTeam"] == 1:
                        dynamite = " 🧨"
                    if selection["PredictedTeam"] == selection["AwayTeam"] and selection["KillerTeam"] == 3:
                        dynamite = " 🧨"
                if selection.get("Result") is not None:
                    selection["predicted_result_display"] = (f"(FT: {selection['HomeTeamScore']} - {selection['AwayTeamScore']})")
                    if selection["Result"] == 1 and selection["PredictedTeam"] == selection["HomeTeam"]:
                        selection["predicted_result_display"] = "✅"
                    elif selection["Result"] == 3 and selection["PredictedTeam"] == selection["AwayTeam"]:
                        selection["predicted_result_display"] += " ✅"
                    else:
                        selection["predicted_result_display"] += " ❌"
                else:
                    selection["predicted_result_display"] = ""
                selection["kickoff_display"] = _format_public_kickoff(selection.get("KickOffTime"))
                selection["fixture_status_display"] = selection.get("LiveStatusText") or selection["kickoff_display"]
                selection["is_live_inprogress"] = bool(selection.get("LiveStatusText"))
                selection["live_prediction_indicator"] = selection.get("LivePredictionIndicator", "")
                selection["method_text"] = "Auto-Pick*: " if selection["EntryType"] == "AUTO" else "Selected: "
                selection["predicted_display"] = f'{selection["PredictedTeam"]}{dynamite} {selection["predicted_result_display"]}'
                public_selections.append(selection)

        return {
            "current_selection": current_selection,
            "fixtures": fixtures,
            "message_inform_select": message_inform_select,
            "public_selections": public_selections,
            "public_selections_label": public_selections_label,
            "selection_deadline_iso": (
                selection_deadline.isoformat(timespec="seconds")
                if hasattr(selection_deadline, "isoformat")
                else ""
            ),
            "selection_window_open": selection_window_open,
        }

    def build_standings_rows() -> list[dict]:
        standings = dal.get_current_standings(current_user.league_id)
        for row in standings:
            lives_lost = max(0, 3 - row["lives"])
            row["balls"] = ("⚽ " * row["lives"]) + ("❌ " * lives_lost)
            row["status_class"] = "active-player" if row["CompStatus"] == "Playing" else "elim-player"
        return standings

    # -------------------------------------------------------------------------
    # Page routes
    # -------------------------------------------------------------------------

    @app.route("/")
    def index():
        if current_user.is_authenticated:
            return redirect(url_for("home"))
        return redirect(url_for("login"))

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if current_user.is_authenticated:
            return redirect(url_for("home"))
        error = None
        submitted_username = ""
        if request.method == "POST":
            submitted_username = request.form.get("username", "")
            password = request.form.get("password", "")
            row = dal.get_user_by_username(submitted_username)
            if row and dal.verify_password(password, row["password"], row["salt"]):
                # Upgrade legacy SHA-256 passwords to Werkzeug PBKDF2 on login
                if dal._is_legacy_hash(row["password"]):
                    dal.upgrade_password_to_modern(row["id"], password)
                    row = dal.get_user_by_id(row["id"])
                login_user(User(row))
                return redirect(url_for("home"))
            error = "Invalid username or password."
        return render_template("login.html",
                               error=error,
                               submitted_username=submitted_username,
                               priv_level=0)

    @app.route("/logout")
    @login_required
    def logout():
        logout_user()
        return redirect(url_for("login"))

    @app.route("/register", methods=["GET", "POST"])
    def register():
        error = None
        league_id = request.args.get("league_id") or request.form.get("league_id", "")
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            full_name = request.form.get("full_name", "").strip()
            email = request.form.get("email", "").strip()
            password = request.form.get("password", "")
            confirm = request.form.get("password_confirm", "")
            lid = request.form.get("league_id", "").strip()

            if not username:
                error = "Please enter a username."
            elif not password:
                error = "Please enter a password."
            elif password != confirm:
                error = "Passwords do not match."
            elif not lid:
                error = "No league specified. Please register using an invite link."
            elif not email or "@" not in email:
                error = "Please enter a valid e-mail address."
            elif dal.username_exists(username):
                error = "That username is already taken."
            elif dal.email_exists(email):
                error = "That e-mail address is already registered."
            else:
                try:
                    user_id = dal.create_user(username, full_name, email, password, int(lid))
                    row = dal.get_user_by_id(user_id)
                    login_user(User(row))
                    return redirect(url_for("home"))
                except Exception as exc:
                    error = f"Registration failed: {exc}"

        return render_template("register.html", error=error, league_id=league_id, priv_level=0)

    @app.route("/home")
    @login_required
    def home():
        return render_template("home2_home.html",
                               username=current_user.username,
                               priv_level=current_user.priv_level,
                               **build_home_page_context())

    @app.route("/home2")
    @app.route("/home2/home")
    @login_required
    def home2():
        return render_template("home2_home.html",
                               username=current_user.username,
                               priv_level=current_user.priv_level,
                               **build_home_page_context())

    @app.route("/home2/rules")
    @login_required
    def home2_rules():
        return render_template("home2_rules.html",
                               username=current_user.username,
                               priv_level=current_user.priv_level)

    @app.route("/home2/standings")
    @login_required
    def home2_standings():
        return render_template("home2_standings.html",
                               username=current_user.username,
                               priv_level=current_user.priv_level,
                               standings=build_standings_rows())

    @app.route("/home2/dynamite")
    @login_required
    def home2_dynamite():
        return render_template("home2_dynamite.html",
                               username=current_user.username,
                               priv_level=current_user.priv_level)

    @app.route("/home2/payment")
    @login_required
    def home2_payment():
        return render_template("home2_payment.html",
                               username=current_user.username,
                               priv_level=current_user.priv_level)

    @app.route("/home2/about")
    @login_required
    def home2_about():
        return render_template("home2_about.html",
                               username=current_user.username,
                               priv_level=current_user.priv_level)

    @app.route("/admin")
    @login_required
    def admin():
        if current_user.priv_level < 3:
            return redirect(url_for("home"))
        return render_template("admin.html",
                               username=current_user.username,
                               priv_level=current_user.priv_level)

    @app.route("/edit-account", methods=["GET", "POST"])
    @login_required
    def edit_account():
        error = None
        success = None
        if request.method == "POST":
            new_email = request.form.get("email", "").strip()
            new_password = request.form.get("password", "")
            confirm = request.form.get("password_confirm", "")

            if not new_email or "@" not in new_email:
                error = "Please enter a valid e-mail address."
            elif new_email != current_user.email and dal.email_exists(new_email):
                error = "That e-mail address is already in use."
            elif new_password and new_password != confirm:
                error = "Passwords do not match."
            else:
                dal.update_user_email(current_user.id, new_email)
                if new_password:
                    dal.update_user_password(current_user.id, new_password)
                success = "Account updated successfully."

        return render_template("edit_account.html",
                               error=error,
                               success=success,
                               user=current_user)

    @app.route("/forgot-password", methods=["GET", "POST"])
    def forgot_password():
        message = None
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            if username:
                row = dal.get_user_by_username(username)
                if row:
                    token = secrets.token_hex(16)
                    dal.create_password_reset_token(username, token)
                    email_notifier.send_password_reset(row["email"], token)
                # Always show success to avoid user enumeration
                message = ("An e-mail has been sent to the address registered "
                           "to that account (if it exists).")
            else:
                message = "Please enter your username."
        return render_template("forgot_password.html", message=message)

    @app.route("/reset-password", methods=["GET", "POST"])
    def reset_password():
        token = request.args.get("token") or request.form.get("token", "")
        error = None
        success = None
        if request.method == "POST":
            password = request.form.get("password", "")
            confirm = request.form.get("password_confirm", "")
            if not password:
                error = "Please enter a new password."
            elif password != confirm:
                error = "Passwords do not match."
            else:
                ok = dal.reset_password_by_token(token, password)
                if ok:
                    success = "Password reset successfully. You may now log in."
                else:
                    error = "Invalid or expired reset link."
        return render_template("reset_password.html",
                               token=token, error=error, success=success, priv_level=0)

    @app.route("/memberlist")
    @login_required
    def memberlist():
        return render_template("memberlist.html")

    # -------------------------------------------------------------------------
    # REST / AJAX endpoints  (mirror original restServices/ paths)
    # -------------------------------------------------------------------------

    @app.route("/api/user-selection-options")
    @login_required
    def api_user_selection_options():
        """
        Returns fixture list, available teams, current user status, and form guide.
        Replaces: restServices/showUserSelectionOptions.php
        """
        username = current_user.username

        existing = dal.get_user_selection_for_this_week(username)
        if existing:
            return jsonify(existing)

        user_status = current_user.to_dict()
        previously_selected_teams = dal.get_previously_selected_teams(username)

        active_gameweek = dal.get_active_gameweek()
        if active_gameweek and datetime.now() >= active_gameweek["DateFrom"]:
            return jsonify({
                "previouslySelected": previously_selected_teams,
                "fixtures": [],
                "userstatus": user_status,
                "formguide": {},
                "selectionWindowOpen": False,
            })

        fixtures = dal.get_this_weeks_fixtures()
        history = dal.get_results_history(50)

        # Build form guide: team -> comma-separated WIN/DRW/LOS string
        formguide: dict[str, str] = {}
        for row in history:
            r = row.get("Result")
            ht, at = row["HomeTeam"], row["AwayTeam"]
            if r == 1:
                formguide[ht] = formguide.get(ht, "") + "WIN,"
                formguide[at] = formguide.get(at, "") + "LOS,"
            elif r == 2:
                formguide[ht] = formguide.get(ht, "") + "DRW,"
                formguide[at] = formguide.get(at, "") + "DRW,"
            elif r == 3:
                formguide[ht] = formguide.get(ht, "") + "LOS,"
                formguide[at] = formguide.get(at, "") + "WIN,"

        # Serialise datetime objects for JSON
        for f in fixtures:
            if hasattr(f.get("KickOffTime"), "isoformat"):
                f["KickOffTime"] = f["KickOffTime"].strftime("%Y-%m-%d %H:%M:%S")


        return jsonify({
            "previouslySelected": previously_selected_teams,
            "fixtures": fixtures,
            "userstatus": user_status,
            "formguide": formguide,
        })

    @app.route("/api/submit-prediction", methods=["POST"])
    @login_required
    def api_submit_prediction():
        """Replaces: restServices/submitPredictionSvc.php"""

        fixture_id = int(request.form.get("FixtureId", 0))
        prediction = int(request.form.get("prediction", 0))
        fixture_details = dal.get_fixture_details(fixture_id)

        if not fixture_details:
            return jsonify({"status": 0, "reason": "Fixture not found"})

        selected_team_name = fixture_details["HomeTeam"] if prediction == 1 else fixture_details["AwayTeam"]

        if current_user.payment_status != "Paid":
            return jsonify({"status": 0, "reason": "Payment Pending"})
        if current_user.comp_status == "Eliminated":
            return jsonify({"status": 0, "reason": "eliminated from comp"})
        previously_selected = dal.get_previously_selected_teams(current_user.username)
        if selected_team_name in previously_selected:
            return jsonify({"status": 0, "reason": "team already selected"})

        result = dal.submit_user_prediction(fixture_id, current_user.username,
                                            prediction, "MANUAL")
        if result["ok"]:
            email_notifier.send_prediction_confirmation(dal.get_prediction_details(result["prediction_id"]))
            return jsonify({"status": 1, "reason": result["prediction_id"]})
        return jsonify({"status": 0, "reason": result["error"]})

    @app.route("/api/cancel-prediction", methods=["POST"])
    @login_required
    def api_cancel_prediction():
        """Replaces: restServices/cancelPredictionSvc.php"""
        if current_user.payment_status == "Pending":
            return jsonify({"status": 0, "reason": "Payment Pending"})
        if current_user.comp_status == "Eliminated":
            return jsonify({"status": 0, "reason": "eliminated from comp"})

        pred_id = int(request.form.get("predictionId", 0))
        result = dal.cancel_prediction(current_user.username, pred_id)
        return jsonify(result)

    @app.route("/api/user-standings")
    @login_required
    def api_user_standings():
        """Replaces: restServices/userStandings.php"""
        standings = dal.get_current_standings(current_user.league_id)
        return jsonify(standings)

    @app.route("/api/user-prediction-history")
    @login_required
    def api_user_prediction_history():
        """Replaces: restServices/getUserPredictionHistory.php"""
        player = request.args.get("player", current_user.username)
        history = dal.get_user_prediction_history(player)
        for row in history:
            if hasattr(row.get("KickOffTime"), "isoformat"):
                row["KickOffTime"] = row["KickOffTime"].strftime("%Y-%m-%d %H:%M:%S")
        return jsonify(history)

    @app.route("/api/all-selections")
    @login_required
    def api_all_selections():
        """Replaces: restServices/getAllSelections.php  (admin only)"""
        if current_user.priv_level < 3:
            return jsonify({"status": 0, "reason": "Insufficient privilege"}), 403
        selections = dal.get_all_selections_for_this_week()
        for row in selections:
            if hasattr(row.get("KickOffTime"), "isoformat"):
                row["KickOffTime"] = row["KickOffTime"].strftime("%Y-%m-%d %H:%M:%S")
            if hasattr(row.get("DateTimeEntered"), "isoformat"):
                row["DateTimeEntered"] = row["DateTimeEntered"].strftime("%Y-%m-%d %H:%M:%S")
        return jsonify(selections)

    @app.route("/api/selections-post-deadline")
    @login_required
    def api_selections_post_deadline():
        """Replaces: restServices/getSelectionsPostDeadline.php"""
        selections = dal.get_selections_post_deadline()
        if selections and "TIME_PUBLIC" not in selections[0]:
            _add_live_match_status_to_selections(selections)
        for row in selections:
            for key in ("KickOffTime", "DateTimeEntered", "TIME_PUBLIC"):
                if key in row and hasattr(row[key], "isoformat"):
                    row[key] = row[key].strftime("%Y-%m-%d %H:%M:%S")
        return jsonify(selections)

    @app.route("/api/match-results-pending")
    @login_required
    def api_match_results_pending():
        """Replaces: restServices/showMatchResultsPending.php"""
        pending = dal.get_fixtures_with_null_result()
        for row in pending:
            if hasattr(row.get("KickOffTime"), "isoformat"):
                row["KickOffTime"] = row["KickOffTime"].strftime("%Y-%m-%d %H:%M:%S")
        return jsonify(pending)

    @app.route("/api/submit-match-score", methods=["POST"])
    @login_required
    def api_submit_match_score():
        """Replaces: restServices/submitMatchScore.php  (admin only)"""
        if current_user.priv_level < 3:
            return jsonify({"status": 0, "reason": "Insufficient privilege"}), 403

        fixture_id = int(request.form.get("FixtureId", 0))
        home_score = int(request.form.get("homeScore", 0))
        away_score = int(request.form.get("awayScore", 0))
        result = int(request.form.get("result", 0))

        ok = dal.submit_match_result(fixture_id, home_score, away_score, result)
        if ok:
            return jsonify({"status": 1, "reason": "Update successful"})
        return jsonify({"status": 0, "reason": "DB update failed"})

    @app.route("/api/users-not-paid")
    @login_required
    def api_users_not_paid():
        """Replaces: restServices/getUsersNotPaid.php  (admin only)"""
        if current_user.priv_level < 3:
            return jsonify({"status": 0, "reason": "Insufficient privilege"}), 403
        return jsonify(dal.get_playing_users_not_paid())

    @app.route("/api/users-not-submitted")
    @login_required
    def api_users_not_submitted():
        """Replaces: restServices/getUsersNotSubmitted.php  (admin only)"""
        if current_user.priv_level < 3:
            return jsonify({"status": 0, "reason": "Insufficient privilege"}), 403
        return jsonify(dal.get_lazy_users())

    @app.route("/api/admin-users")
    @login_required
    def api_admin_users():
        if current_user.priv_level < 3:
            return jsonify({"status": 0, "reason": "Insufficient privilege"}), 403

        league_id_raw = request.args.get("league_id", "").strip()
        comp_status = request.args.get("compStatus", "").strip()
        payment_status = request.args.get("paymentStatus", "").strip()

        league_id = None
        if league_id_raw:
            try:
                league_id = int(league_id_raw)
            except ValueError:
                return jsonify({"status": 0, "reason": "Invalid league_id"}), 400

        users = dal.get_admin_users(
            league_id=league_id,
            comp_status=comp_status or None,
            payment_status=payment_status or None,
        )
        return jsonify(users)

    @app.route("/api/update-user", methods=["POST"])
    @login_required
    def api_update_user():
        """Replaces: restServices/updateUser.php  (admin only)"""
        if current_user.priv_level < 3:
            return jsonify({"status": 0, "reason": "Insufficient privilege"}), 403

        user_id_raw = request.form.get("userId", "").strip()
        if user_id_raw:
            try:
                user_id = int(user_id_raw)
                priv_level = int(request.form.get("PrivLevel", "").strip())
                league_id_raw = request.form.get("league_id", "").strip()
                league_id = int(league_id_raw) if league_id_raw else None
            except ValueError:
                return jsonify({"status": 0, "reason": "Invalid user update payload"}), 400

            comp_status = request.form.get("CompStatus", "").strip()
            payment_status = request.form.get("PaymentStatus", "").strip()
            if not comp_status or not payment_status:
                return jsonify({"status": 0, "reason": "Missing required fields"}), 400

            ok = dal.update_admin_user(user_id, priv_level, comp_status, payment_status, league_id)
            if ok:
                return jsonify({"status": 1, "reason": "Update successful"})
            return jsonify({"status": 0, "reason": "User not found"}), 404

        user = request.form.get("userToUpdate", "")
        field = request.form.get("fieldToUpdate", "")
        new_value = request.form.get("newValue", "")

        if field == "PaymentStatus":
            dal.update_payment_status(user, new_value or "Paid")
            return jsonify({"status": 1, "reason": "Update successful"})
        elif field == "CompStatus":
            dal.update_comp_status(user, new_value)
            return jsonify({"status": 1, "reason": "Update successful"})

        return jsonify({"status": 0, "reason": "Unknown field"})

    @app.route("/api/next-gameweek")
    @login_required
    def api_next_gameweek():
        if current_user.priv_level < 3:
            return jsonify({"status": 0, "reason": "Insufficient privilege"}), 403

        gameweek = dal.get_next_gameweek()
        if not gameweek:
            return jsonify({})

        for key in ("DateFrom", "DateTo"):
            if hasattr(gameweek.get(key), "isoformat"):
                gameweek[key] = gameweek[key].strftime("%Y-%m-%dT%H:%M")
        return jsonify(gameweek)

    @app.route("/api/update_gameweek", methods=["POST"])
    @login_required
    def api_update_gameweek():
        if current_user.priv_level < 3:
            return jsonify({"status": 0, "reason": "Insufficient privilege"}), 403

        try:
            game_week = int(request.form.get("GameWeek", "0"))
            date_from = _parse_datetime_local(request.form.get("DateFrom", "").strip())
            date_to = _parse_datetime_local(request.form.get("DateTo", "").strip())
        except ValueError:
            return jsonify({"status": 0, "reason": "Invalid gameweek payload"}), 400

        if date_to <= date_from:
            return jsonify({"status": 0, "reason": "DateTo must be after DateFrom"}), 400

        if dal.update_gameweek(game_week, date_from, date_to):
            return jsonify({"status": 1, "reason": "Update successful"})
        return jsonify({"status": 0, "reason": "Gameweek not found"}), 404

    @app.route("/api/send-mail-reminder", methods=["POST"])
    @login_required
    def api_send_mail_reminder():
        """Replaces: restServices/sendMailReminder.php  (admin only)"""
        if current_user.priv_level < 3:
            return jsonify({"status": 0, "reason": "Admin access only"}), 403

        lazy_users = dal.get_lazy_users()
        ok = email_notifier.send_submit_reminder(lazy_users)
        return jsonify({"status": 1 if ok else 0,
                        "reason": "mail sent" if ok else "some mails failed"})

    @app.route("/api/run-auto-picks", methods=["POST"])
    @login_required
    def api_run_auto_picks():
        """
        Auto-assign a random available team to every user who has not yet
        submitted a prediction for the current game week.
        Replaces: restServices/runAutoPicks.php  (admin only)
        """
        if current_user.priv_level < 3:
            return jsonify({"status": 0, "reason": "Admin access only"}), 403

        active_gameweek = dal.get_active_gameweek()
        if not active_gameweek:
            return jsonify({"status": 0, "reason": "No active game week found"})

        lazy_users = dal.get_lazy_users(active_gameweek["GameWeek"])
        completed = []
        failures = []
        for user in lazy_users:
            username = user["username"]
            fixture = dal.select_random_fixture_for_user(username, active_gameweek)
            if not fixture:
                failures.append(f"{username}: no available team with a fixture in the active game week")
                continue
            predicted_result = (
                1 if fixture["HomeTeam"].strip().lower() == fixture["LongName"].strip().lower()
                else 3
            )
            result = dal.submit_user_prediction(
                fixture["FixtureId"], username, predicted_result, "AUTO",
                active_gameweek=active_gameweek, allow_after_deadline=True,
            )
            if result["ok"]:
                completed.append({
                    "UserName": username,
                    "FixtureID": fixture["FixtureId"],
                    "PredictedResult": predicted_result,
                    "EntryType": "AUTO",
                })
            else:
                failures.append(f"{username}: {result['error']}")

        if failures:
            reason = f"{len(completed)} auto-picks made. Failed: " + "; ".join(failures)
            return jsonify({"status": 0, "reason": reason, "completed": completed})
        if not completed:
            return jsonify({"status": 0, "reason": "No eligible users need an auto-pick"})
        return jsonify({"status": 1, "reason": f"{len(completed)} auto-picks made",
                        "completed": completed})

    @app.route("/api/run-post-round-check", methods=["POST"])
    @login_required
    def api_run_post_round_check():
        """Admin only: fetch results, evaluate predictions and award dynamite."""
        if current_user.priv_level < 3:
            return jsonify({"status": 0, "reason": "Admin access only"}), 403
        round_number = request.form.get("round", type=int)
        try:
            report = post_round.run_post_round_check(round_number)
        except post_round.PostRoundError as exc:
            return jsonify({"status": 0, "reason": str(exc)})
        return jsonify({"status": 1, "report": report})

    @app.route("/api/reset-competition", methods=["POST"])
    @login_required
    def api_reset_competition():
        """Admin only: archive predictions, reset all lives and payment statuses."""
        if current_user.priv_level < 3:
            return jsonify({"status": 0, "reason": "Admin access only"}), 403
        if request.form.get("confirmation") != "YES":
            return jsonify({"status": 0, "reason": "Type YES to confirm the reset"}), 400
        archived = dal.reset_competition()
        return jsonify({"status": 1, "reason": f"Competition reset: {archived} predictions archived. "
                                               "All players have 3 lives and payment status Pending."})

    @app.route("/api/dynamite-options")
    @login_required
    def api_dynamite_options():
        """Replaces: restServices/showUserDynamiteOptions.php"""
        options = dal.get_dynamite_for_user(current_user.id)
        if options:
            for row in options:
                if hasattr(row.get("updated_at"), "isoformat"):
                    row["updated_at"] = row["updated_at"].strftime("%Y-%m-%d %H:%M:%S")
            return jsonify(options)
        return jsonify({"status": 0, "reason": "No dynamite"})

    @app.route("/api/drop-dynamite", methods=["POST"])
    @login_required
    def api_drop_dynamite():
        """Replaces: restServices/submitDynamiteDrop.php"""
        user_last_update = request.form.get("user_last_update", "")
        drop_on_user = request.form.get("drop_on_user", "")
        dynamite_id = request.form.get("dynamite_id", 0, type=int)

        if not drop_on_user or not dynamite_id:
            return jsonify({"status": 0, "message": "Invalid request"})

        db_last_update = dal.get_dynamite_last_updated()
        if db_last_update and str(db_last_update) != user_last_update:
            return jsonify({"status": 1, "reason": "stale data"})

        result = dal.drop_dynamite_on_user(dynamite_id, current_user.id, drop_on_user)
        if not result["ok"]:
            messages = {
                "dynamite unavailable": "This dynamite has expired or has already been used.",
                "target unavailable": "That player is no longer in the competition.",
            }
            return jsonify({"status": 0, "reason": result["error"],
                            "message": messages[result["error"]]})

        return jsonify({
            "status": 1,
            "reason": {
                "player_hit": drop_on_user,
                "lives_remaining": result["lives"],
            },
        })

    @app.route("/api/dynamite-history")
    @login_required
    def api_dynamite_history():
        """Replaces: restServices/getDynamiteDropHistory.php"""
        history = dal.get_dynamite_drop_history(current_user.league_id)
        for row in history:
            if hasattr(row.get("updated_at"), "isoformat"):
                row["updated_at"] = row["updated_at"].strftime("%Y-%m-%d %H:%M:%S")
        return jsonify(history)

    @app.route("/api/request-password-reset", methods=["POST"])
    def api_request_password_reset():
        """Replaces: restServices/requestPasswordReset.php"""
        username = request.form.get("username", "").strip()
        if not username:
            return jsonify({"status": "fail", "reason": "username required"})

        row = dal.get_user_by_username(username)
        if row:
            token = secrets.token_hex(16)
            dal.create_password_reset_token(username, token)
            email_notifier.send_password_reset(row["email"], token)
        # Always return success to avoid user enumeration
        return jsonify({"status": "success", "reason": ""})

    @app.route("/api/do-password-reset", methods=["POST"])
    def api_do_password_reset():
        """Replaces: restServices/doPasswordReset.php"""
        token = request.form.get("token", "")
        password = request.form.get("password", "")
        confirm = request.form.get("passwordConfirm", "")

        if password != confirm:
            return jsonify({
                "status": "fail",
                "reason": "Password and confirmation do not match",
            })

        username = dal.get_username_by_reset_token(token)
        if not username:
            return jsonify({
                "status": "fail",
                "reason": "Invalid or expired token",
            })

        ok = dal.reset_password_by_token(token, password)
        if ok:
            return jsonify({"status": "success", "reason": username})
        return jsonify({"status": "fail", "reason": "Password reset failed"})

    return app


app = create_app()

if __name__ == "__main__":
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    app.run(debug=debug)
