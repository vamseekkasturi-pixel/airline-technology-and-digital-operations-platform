"""
Airline Technology and Digital Operations Platform
--------------------------------------------------
A simple base project: one platform that covers the digital side of running
an airline.

  Fleet           aircraft register, maintenance status
  Crew            pilots and cabin crew, assignment with duty-overlap checks
  Flight ops      scheduling, gates, delays, cancellations, status workflow,
                  dispatch rules (crew + gate needed before boarding)
  Passenger side  search flights, book (auto seat allocation), check-in,
                  boarding pass, cancel booking
  Operations      dashboard KPIs: on-time performance, load factor, fleet
                  availability, upcoming departures

Public endpoints (flight search, booking, check-in) need no key.
Operations endpoints need the header  X-API-Key: <OPS_API_KEY>.

All times are UTC, ISO format (YYYY-MM-DDTHH:MM).

Run:  python app.py    ->  http://localhost:5000
"""

import hmac
import os
import random
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import Flask, g, jsonify, render_template, request

SCHEMA = """
CREATE TABLE IF NOT EXISTS aircraft (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    registration TEXT NOT NULL UNIQUE,
    model        TEXT NOT NULL,
    seats        INTEGER NOT NULL CHECK (seats BETWEEN 6 AND 900),
    status       TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','maintenance'))
);
CREATE TABLE IF NOT EXISTS crew (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('pilot','cabin')),
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS flights (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    flight_no     TEXT NOT NULL,
    origin        TEXT NOT NULL,
    destination   TEXT NOT NULL,
    departure     TEXT NOT NULL,
    arrival       TEXT NOT NULL,
    aircraft_id   INTEGER NOT NULL REFERENCES aircraft(id),
    status        TEXT NOT NULL DEFAULT 'scheduled'
                  CHECK (status IN ('scheduled','delayed','boarding','departed','arrived','cancelled')),
    delay_minutes INTEGER NOT NULL DEFAULT 0,
    gate          TEXT,
    UNIQUE (flight_no, departure)
);
CREATE TABLE IF NOT EXISTS flight_crew (
    flight_id INTEGER NOT NULL REFERENCES flights(id),
    crew_id   INTEGER NOT NULL REFERENCES crew(id),
    PRIMARY KEY (flight_id, crew_id)
);
CREATE TABLE IF NOT EXISTS bookings (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    pnr        TEXT NOT NULL UNIQUE,
    flight_id  INTEGER NOT NULL REFERENCES flights(id),
    first_name TEXT NOT NULL,
    last_name  TEXT NOT NULL,
    email      TEXT NOT NULL,
    seat       TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'booked'
               CHECK (status IN ('booked','checked_in','cancelled','flight_cancelled')),
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_active_seat
    ON bookings(flight_id, seat) WHERE status IN ('booked','checked_in');
"""

FLIGHT_SELECT = """
SELECT f.*, a.registration, a.model, a.seats AS capacity,
       (SELECT COUNT(*) FROM bookings b
         WHERE b.flight_id = f.id AND b.status IN ('booked','checked_in')) AS booked
FROM flights f JOIN aircraft a ON a.id = f.aircraft_id
"""

ALLOWED_TRANSITIONS = {
    "scheduled": {"delayed", "boarding", "cancelled"},
    "delayed": {"delayed", "boarding", "cancelled"},
    "boarding": {"departed", "delayed", "cancelled"},
    "departed": {"arrived"},
    "arrived": set(),
    "cancelled": set(),
}
BOOKABLE = ("scheduled", "delayed")
ACTIVE_BOOKING = ("booked", "checked_in")
TURNAROUND = timedelta(minutes=45)       # min gap between flights for aircraft/crew
CHECKIN_OPENS = timedelta(hours=24)
CHECKIN_CLOSES = timedelta(minutes=45)
ON_TIME_LIMIT = 15                        # minutes
SEAT_LETTERS = "ABCDEF"
PNR_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

FLIGHT_NO_RE = re.compile(r"^[A-Z0-9]{2}\d{1,4}$")
AIRPORT_RE = re.compile(r"^[A-Z]{3}$")
REG_RE = re.compile(r"^[A-Z0-9\-]{3,10}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z\s'\-\.]{0,59}$")
SEAT_RE = re.compile(r"^(\d{1,3})([A-F])$")


# ----------------------------------------------------------------- time
def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def parse_dt(value):
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.replace(microsecond=0)


def iso(dt):
    return dt.isoformat(timespec="minutes")


def create_app(config=None):
    app = Flask(__name__)
    app.config.update(
        DATABASE=os.environ.get("DATABASE_PATH", "airline.db"),
        OPS_API_KEY=os.environ.get("OPS_API_KEY", "ops-demo-key"),
        MAX_CONTENT_LENGTH=256 * 1024,
    )
    if config:
        app.config.update(config)

    # ------------------------------------------------------------ database
    def get_db():
        if "db" not in g:
            g.db = sqlite3.connect(app.config["DATABASE"])
            g.db.row_factory = sqlite3.Row
            g.db.execute("PRAGMA foreign_keys = ON")
        return g.db

    @app.teardown_appcontext
    def close_db(_exc):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    with app.app_context():
        get_db().executescript(SCHEMA)
        get_db().commit()

    # ------------------------------------------------------------- helpers
    def error(message, status=400, **extra):
        return jsonify({"error": message, **extra}), status

    def body():
        data = request.get_json(silent=True)
        return data if isinstance(data, dict) else {}

    def ops_required(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            key = request.headers.get("X-API-Key", "")
            if not hmac.compare_digest(key.encode(), app.config["OPS_API_KEY"].encode()):
                return error("Operations API key required", 401)
            return fn(*args, **kwargs)
        return wrapper

    def flight_out(row):
        d = dict(row)
        dep, arr = parse_dt(d["departure"]), parse_dt(d["arrival"])
        shift = timedelta(minutes=d["delay_minutes"])
        d["est_departure"], d["est_arrival"] = iso(dep + shift), iso(arr + shift)
        d["available_seats"] = d["capacity"] - d["booked"]
        return d

    def get_flight(flight_id):
        return get_db().execute(FLIGHT_SELECT + " WHERE f.id = ?", (flight_id,)).fetchone()

    def overlaps(rows, dep, arr, ignore_id=None):
        """Return flights from `rows` that clash with [dep, arr] incl. turnaround."""
        clashes = []
        for r in rows:
            if r["id"] == ignore_id:
                continue
            r_dep, r_arr = parse_dt(r["departure"]), parse_dt(r["arrival"])
            if dep < r_arr + TURNAROUND and r_dep < arr + TURNAROUND:
                clashes.append(r["flight_no"])
        return clashes

    def booking_out(row):
        return {"pnr": row["pnr"], "flight_id": row["flight_id"],
                "passenger": f'{row["first_name"]} {row["last_name"]}',
                "email": row["email"], "seat": row["seat"], "status": row["status"]}

    # ---------------------------------------------------------------- pages
    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/health")
    def health():
        get_db().execute("SELECT 1")
        return jsonify({"status": "ok"})

    @app.after_request
    def headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    # ===================================================== FLEET (ops only)
    @app.post("/api/aircraft")
    @ops_required
    def add_aircraft():
        d = body()
        reg = str(d.get("registration", "")).strip().upper()
        model = str(d.get("model", "")).strip()
        seats = d.get("seats")
        if not REG_RE.match(reg) or not model:
            return error("registration (3-10 chars) and model are required")
        if isinstance(seats, bool) or not isinstance(seats, int) or not 6 <= seats <= 900:
            return error("seats must be an integer between 6 and 900")
        try:
            cur = get_db().execute(
                "INSERT INTO aircraft (registration, model, seats) VALUES (?,?,?)",
                (reg, model, seats))
            get_db().commit()
        except sqlite3.IntegrityError:
            return error("Registration already exists", 409)
        return jsonify({"id": cur.lastrowid, "registration": reg, "model": model,
                        "seats": seats, "status": "active"}), 201

    @app.get("/api/aircraft")
    @ops_required
    def list_aircraft():
        rows = get_db().execute("SELECT * FROM aircraft ORDER BY registration").fetchall()
        return jsonify([dict(r) for r in rows])

    @app.patch("/api/aircraft/<int:aircraft_id>/status")
    @ops_required
    def set_aircraft_status(aircraft_id):
        status = body().get("status")
        if status not in ("active", "maintenance"):
            return error("status must be 'active' or 'maintenance'")
        db = get_db()
        if db.execute("SELECT 1 FROM aircraft WHERE id=?", (aircraft_id,)).fetchone() is None:
            return error("Aircraft not found", 404)
        if status == "maintenance":
            upcoming = db.execute(
                "SELECT id, flight_no, departure FROM flights WHERE aircraft_id=? "
                "AND status IN ('scheduled','delayed','boarding') AND departure >= ?",
                (aircraft_id, iso(utcnow()))).fetchall()
            if upcoming:
                return error("Aircraft has upcoming flights; reassign or cancel them first",
                             409, flights=[dict(r) for r in upcoming])
        db.execute("UPDATE aircraft SET status=? WHERE id=?", (status, aircraft_id))
        db.commit()
        return jsonify({"id": aircraft_id, "status": status})

    # ===================================================== CREW (ops only)
    @app.post("/api/crew")
    @ops_required
    def add_crew():
        d = body()
        name, role = str(d.get("name", "")).strip(), d.get("role")
        if not NAME_RE.match(name) or role not in ("pilot", "cabin"):
            return error("name and role ('pilot' or 'cabin') are required")
        cur = get_db().execute("INSERT INTO crew (name, role) VALUES (?,?)", (name, role))
        get_db().commit()
        return jsonify({"id": cur.lastrowid, "name": name, "role": role}), 201

    @app.get("/api/crew")
    @ops_required
    def list_crew():
        rows = get_db().execute("SELECT * FROM crew ORDER BY role, name").fetchall()
        return jsonify([dict(r) for r in rows])

    # ============================================================== FLIGHTS
    @app.post("/api/flights")
    @ops_required
    def create_flight():
        d = body()
        flight_no = str(d.get("flight_no", "")).strip().upper()
        origin = str(d.get("origin", "")).strip().upper()
        dest = str(d.get("destination", "")).strip().upper()
        dep, arr = parse_dt(d.get("departure")), parse_dt(d.get("arrival"))
        if not FLIGHT_NO_RE.match(flight_no):
            return error("flight_no must look like 'AB123'")
        if not AIRPORT_RE.match(origin) or not AIRPORT_RE.match(dest) or origin == dest:
            return error("origin and destination must be different 3-letter airport codes")
        if dep is None or arr is None or arr <= dep:
            return error("departure and arrival must be ISO times, arrival after departure")
        db = get_db()
        aircraft = db.execute("SELECT * FROM aircraft WHERE id=?",
                              (d.get("aircraft_id"),)).fetchone()
        if aircraft is None:
            return error("Unknown aircraft_id", 404)
        if aircraft["status"] != "active":
            return error("Aircraft is in maintenance", 409)
        same_plane = db.execute(
            "SELECT * FROM flights WHERE aircraft_id=? AND status != 'cancelled'",
            (aircraft["id"],)).fetchall()
        clash = overlaps(same_plane, dep, arr)
        if clash:
            return error("Aircraft already assigned to an overlapping flight", 409, flights=clash)
        try:
            cur = db.execute(
                "INSERT INTO flights (flight_no, origin, destination, departure, arrival, "
                "aircraft_id) VALUES (?,?,?,?,?,?)",
                (flight_no, origin, dest, iso(dep), iso(arr), aircraft["id"]))
            db.commit()
        except sqlite3.IntegrityError:
            return error("That flight number already exists at this departure time", 409)
        return jsonify(flight_out(get_flight(cur.lastrowid))), 201

    @app.get("/api/flights")
    def search_flights():
        query, params = FLIGHT_SELECT + " WHERE 1=1", []
        for arg, col in (("origin", "f.origin"), ("destination", "f.destination"),
                         ("status", "f.status"), ("flight_no", "f.flight_no")):
            if request.args.get(arg):
                query += f" AND {col} = ?"
                params.append(request.args[arg].upper() if arg != "status"
                              else request.args[arg])
        if request.args.get("date"):
            query += " AND substr(f.departure, 1, 10) = ?"
            params.append(request.args["date"])
        rows = get_db().execute(query + " ORDER BY f.departure LIMIT 200", params).fetchall()
        return jsonify([flight_out(r) for r in rows])

    @app.get("/api/flights/<int:flight_id>")
    def flight_detail(flight_id):
        row = get_flight(flight_id)
        return jsonify(flight_out(row)) if row else error("Flight not found", 404)

    @app.post("/api/flights/<int:flight_id>/crew")
    @ops_required
    def assign_crew(flight_id):
        db = get_db()
        flight = get_flight(flight_id)
        if flight is None:
            return error("Flight not found", 404)
        if flight["status"] not in ("scheduled", "delayed"):
            return error("Crew can only be changed before boarding", 409)
        member = db.execute("SELECT * FROM crew WHERE id=? AND active=1",
                            (body().get("crew_id"),)).fetchone()
        if member is None:
            return error("Unknown or inactive crew_id", 404)
        if db.execute("SELECT 1 FROM flight_crew WHERE flight_id=? AND crew_id=?",
                      (flight_id, member["id"])).fetchone():
            return error("Crew member already assigned to this flight", 409)
        theirs = db.execute(
            "SELECT f.* FROM flights f JOIN flight_crew fc ON fc.flight_id=f.id "
            "WHERE fc.crew_id=? AND f.status != 'cancelled'", (member["id"],)).fetchall()
        clash = overlaps(theirs, parse_dt(flight["departure"]), parse_dt(flight["arrival"]))
        if clash:
            return error("Crew member has an overlapping duty", 409, flights=clash)
        db.execute("INSERT INTO flight_crew (flight_id, crew_id) VALUES (?,?)",
                   (flight_id, member["id"]))
        db.commit()
        return jsonify({"flight_id": flight_id, "crew_id": member["id"],
                        "name": member["name"], "role": member["role"]}), 201

    def dispatch_problems(flight, gate):
        db = get_db()
        problems = []
        aircraft = db.execute("SELECT status FROM aircraft WHERE id=?",
                              (flight["aircraft_id"],)).fetchone()
        if aircraft["status"] != "active":
            problems.append("aircraft is not active")
        roles = [r["role"] for r in db.execute(
            "SELECT c.role FROM crew c JOIN flight_crew fc ON fc.crew_id=c.id "
            "WHERE fc.flight_id=?", (flight["id"],))]
        if roles.count("pilot") < 2:
            problems.append("at least 2 pilots must be assigned")
        if roles.count("cabin") < 1:
            problems.append("at least 1 cabin crew member must be assigned")
        if not gate:
            problems.append("a gate must be assigned")
        return problems

    @app.patch("/api/flights/<int:flight_id>/status")
    @ops_required
    def update_status(flight_id):
        d = body()
        flight = get_flight(flight_id)
        if flight is None:
            return error("Flight not found", 404)
        new = d.get("status")
        if new not in ALLOWED_TRANSITIONS:
            return error("Unknown status")
        if new not in ALLOWED_TRANSITIONS[flight["status"]]:
            return error(f'Cannot change status from {flight["status"]} to {new}', 409)
        gate = str(d.get("gate") or flight["gate"] or "").strip().upper() or None
        if gate and not re.match(r"^[A-Z0-9]{1,4}$", gate):
            return error("gate must be 1-4 letters/digits")
        delay = flight["delay_minutes"]
        if new == "delayed":
            delay = d.get("delay_minutes")
            if isinstance(delay, bool) or not isinstance(delay, int) or not 1 <= delay <= 1440:
                return error("delay_minutes must be an integer from 1 to 1440")
        if new == "boarding":
            problems = dispatch_problems(flight, gate)
            if problems:
                return error("Dispatch checks failed", 409, problems=problems)
        db = get_db()
        db.execute("UPDATE flights SET status=?, delay_minutes=?, gate=? WHERE id=?",
                   (new, delay, gate, flight_id))
        if new == "cancelled":
            db.execute("UPDATE bookings SET status='flight_cancelled' "
                       "WHERE flight_id=? AND status IN ('booked','checked_in')",
                       (flight_id,))
        db.commit()
        return jsonify(flight_out(get_flight(flight_id)))

    @app.get("/api/flights/<int:flight_id>/manifest")
    @ops_required
    def manifest(flight_id):
        flight = get_flight(flight_id)
        if flight is None:
            return error("Flight not found", 404)
        db = get_db()
        pax = db.execute("SELECT * FROM bookings WHERE flight_id=? AND status IN "
                         "('booked','checked_in') ORDER BY seat", (flight_id,)).fetchall()
        crew = db.execute("SELECT c.id, c.name, c.role FROM crew c JOIN flight_crew fc "
                          "ON fc.crew_id=c.id WHERE fc.flight_id=?", (flight_id,)).fetchall()
        return jsonify({
            "flight": flight_out(flight),
            "passengers": [booking_out(p) for p in pax],
            "checked_in": sum(1 for p in pax if p["status"] == "checked_in"),
            "crew": [dict(c) for c in crew]})

    # ========================================================== PASSENGERS
    def next_free_seat(flight):
        taken = {r["seat"] for r in get_db().execute(
            "SELECT seat FROM bookings WHERE flight_id=? AND status IN "
            "('booked','checked_in')", (flight["id"],))}
        for index in range(flight["capacity"]):
            seat = f"{index // 6 + 1}{SEAT_LETTERS[index % 6]}"
            if seat not in taken:
                return seat
        return None

    def seat_exists(flight, seat):
        m = SEAT_RE.match(seat)
        if not m:
            return False
        index = (int(m.group(1)) - 1) * 6 + SEAT_LETTERS.index(m.group(2))
        return 0 <= index < flight["capacity"]

    @app.post("/api/bookings")
    def create_booking():
        d = body()
        first, last = str(d.get("first_name", "")).strip(), str(d.get("last_name", "")).strip()
        email = str(d.get("email", "")).strip()
        if not NAME_RE.match(first) or not NAME_RE.match(last):
            return error("Valid first_name and last_name are required")
        if not EMAIL_RE.match(email):
            return error("A valid email is required")
        flight = get_flight(d.get("flight_id"))
        if flight is None:
            return error("Flight not found", 404)
        if flight["status"] not in BOOKABLE:
            return error(f'Flight is {flight["status"]}; booking is closed', 409)
        requested = str(d.get("seat", "")).strip().upper()
        if requested and not seat_exists(flight, requested):
            return error("That seat does not exist on this aircraft")
        db = get_db()
        for _ in range(5):
            seat = requested or next_free_seat(flight)
            if seat is None:
                return error("Flight is full", 409)
            pnr = "".join(random.choices(PNR_ALPHABET, k=6))
            try:
                db.execute(
                    "INSERT INTO bookings (pnr, flight_id, first_name, last_name, email, "
                    "seat, created_at) VALUES (?,?,?,?,?,?,?)",
                    (pnr, flight["id"], first, last, email, seat, iso(utcnow())))
                db.commit()
                break
            except sqlite3.IntegrityError:
                if requested and db.execute(
                        "SELECT 1 FROM bookings WHERE flight_id=? AND seat=? AND status "
                        "IN ('booked','checked_in')", (flight["id"], seat)).fetchone():
                    return error("Seat already taken", 409)
        else:
            return error("Could not complete booking, please retry", 503)
        return jsonify({"pnr": pnr, "seat": seat, "flight_no": flight["flight_no"],
                        "departure": flight["departure"]}), 201

    def find_booking(pnr):
        """Passenger lookups need PNR + last name (stops PNR guessing)."""
        last = request.args.get("last_name") or body().get("last_name") or ""
        row = get_db().execute("SELECT * FROM bookings WHERE pnr=?",
                               (pnr.upper(),)).fetchone()
        if row is None or row["last_name"].lower() != last.strip().lower():
            return None
        return row

    @app.get("/api/bookings/<pnr>")
    def view_booking(pnr):
        row = find_booking(pnr)
        if row is None:
            return error("Booking not found (check PNR and last_name)", 404)
        flight = flight_out(get_flight(row["flight_id"]))
        return jsonify({**booking_out(row), "flight": {
            k: flight[k] for k in ("flight_no", "origin", "destination", "est_departure",
                                   "est_arrival", "status", "gate")}})

    @app.post("/api/bookings/<pnr>/checkin")
    def check_in(pnr):
        row = find_booking(pnr)
        if row is None:
            return error("Booking not found (check PNR and last_name)", 404)
        if row["status"] != "booked":
            return error(f'Booking is {row["status"]}; cannot check in', 409)
        flight = get_flight(row["flight_id"])
        if flight["status"] not in BOOKABLE:
            return error(f'Check-in closed: flight is {flight["status"]}', 409)
        dep = parse_dt(flight["departure"]) + timedelta(minutes=flight["delay_minutes"])
        now = utcnow()
        if now < dep - CHECKIN_OPENS:
            return error("Check-in opens 24 hours before departure", 409)
        if now > dep - CHECKIN_CLOSES:
            return error("Check-in closed 45 minutes before departure", 409)
        get_db().execute("UPDATE bookings SET status='checked_in' WHERE id=?", (row["id"],))
        get_db().commit()
        return jsonify({"pnr": row["pnr"], "status": "checked_in", "seat": row["seat"]})

    @app.get("/api/bookings/<pnr>/boarding-pass")
    def boarding_pass(pnr):
        row = find_booking(pnr)
        if row is None:
            return error("Booking not found (check PNR and last_name)", 404)
        if row["status"] != "checked_in":
            return error("Check in first to get a boarding pass", 409)
        f = flight_out(get_flight(row["flight_id"]))
        boarding = parse_dt(f["est_departure"]) - timedelta(minutes=40)
        return jsonify({"passenger": f'{row["last_name"].upper()}/{row["first_name"].upper()}',
                        "pnr": row["pnr"], "flight": f["flight_no"],
                        "from": f["origin"], "to": f["destination"], "seat": row["seat"],
                        "gate": f["gate"] or "TBA", "boarding_time": iso(boarding),
                        "departure": f["est_departure"]})

    @app.delete("/api/bookings/<pnr>")
    def cancel_booking(pnr):
        row = find_booking(pnr)
        if row is None:
            return error("Booking not found (check PNR and last_name)", 404)
        if row["status"] not in ACTIVE_BOOKING:
            return error(f'Booking is already {row["status"]}', 409)
        if get_flight(row["flight_id"])["status"] not in BOOKABLE:
            return error("Flight is no longer open for changes", 409)
        get_db().execute("UPDATE bookings SET status='cancelled' WHERE id=?", (row["id"],))
        get_db().commit()
        return jsonify({"pnr": row["pnr"], "status": "cancelled"})

    # ============================================================ DASHBOARD
    @app.get("/api/dashboard")
    @ops_required
    def dashboard():
        db = get_db()
        by_status = {r["status"]: r["n"] for r in db.execute(
            "SELECT status, COUNT(*) n FROM flights GROUP BY status")}
        arrived = db.execute(
            "SELECT COUNT(*) n, SUM(delay_minutes <= ?) ok FROM flights "
            "WHERE status='arrived'", (ON_TIME_LIMIT,)).fetchone()
        otp = round(100 * arrived["ok"] / arrived["n"], 1) if arrived["n"] else None
        loads = [r["booked"] / r["capacity"] for r in db.execute(FLIGHT_SELECT +
                 " WHERE f.status != 'cancelled'")]
        fleet = {r["status"]: r["n"] for r in db.execute(
            "SELECT status, COUNT(*) n FROM aircraft GROUP BY status")}
        upcoming = db.execute(
            FLIGHT_SELECT + " WHERE f.status IN ('scheduled','delayed','boarding') "
            "ORDER BY f.departure LIMIT 5").fetchall()
        return jsonify({
            "flights_by_status": by_status,
            "on_time_performance_pct": otp,
            "average_load_factor_pct": round(100 * sum(loads) / len(loads), 1) if loads else None,
            "fleet": {"active": fleet.get("active", 0),
                      "maintenance": fleet.get("maintenance", 0)},
            "passengers_booked": db.execute(
                "SELECT COUNT(*) FROM bookings WHERE status IN ('booked','checked_in')"
            ).fetchone()[0],
            "upcoming_departures": [flight_out(r) for r in upcoming]})

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
