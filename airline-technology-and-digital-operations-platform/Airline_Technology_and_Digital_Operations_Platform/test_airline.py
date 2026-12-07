"""Run with:  python -m pytest -q"""
import os
import tempfile
from datetime import timedelta

import pytest

from app import create_app, iso, utcnow

KEY = {"X-API-Key": "test-key"}


@pytest.fixture()
def client():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app = create_app({"DATABASE": path, "OPS_API_KEY": "test-key"})
    yield app.test_client()
    os.remove(path)


def post(c, path, payload, headers=KEY):
    return c.post(path, json=payload, headers=headers)


def make_plane(c, reg="N1TEST", seats=12):
    return post(c, "/api/aircraft", {"registration": reg, "model": "A320",
                                     "seats": seats}).get_json()["id"]


def make_flight(c, plane, no="TS100", hours=5, duration=2):
    dep = utcnow() + timedelta(hours=hours)
    res = post(c, "/api/flights", {"flight_no": no, "origin": "JFK", "destination": "LAX",
               "aircraft_id": plane, "departure": iso(dep),
               "arrival": iso(dep + timedelta(hours=duration))})
    assert res.status_code == 201, res.get_json()
    return res.get_json()["id"]


def make_crew(c, pilots=2, cabin=1):
    ids = []
    for i in range(pilots):
        ids.append(post(c, "/api/crew", {"name": f"Pilot {chr(65 + i)}", "role": "pilot"}).get_json()["id"])
    for i in range(cabin):
        ids.append(post(c, "/api/crew", {"name": f"Cabin {chr(65 + i)}", "role": "cabin"}).get_json()["id"])
    return ids


def book(c, flight, last="Smith", seat=None):
    payload = {"flight_id": flight, "first_name": "Ann", "last_name": last,
               "email": "ann@example.com"}
    if seat:
        payload["seat"] = seat
    return post(c, "/api/bookings", payload, headers={})


def test_ops_endpoints_need_key(client):
    assert client.get("/api/aircraft").status_code == 401
    assert client.get("/api/dashboard").status_code == 401
    assert client.post("/api/aircraft", json={}, headers={"X-API-Key": "bad"}).status_code == 401
    assert client.get("/api/flights").status_code == 200   # public


def test_flight_validation_and_aircraft_overlap(client):
    plane = make_plane(client)
    make_flight(client, plane, "TS100", hours=5, duration=2)
    clash = post(client, "/api/flights", {
        "flight_no": "TS101", "origin": "LAX", "destination": "JFK", "aircraft_id": plane,
        "departure": iso(utcnow() + timedelta(hours=7, minutes=10)),
        "arrival": iso(utcnow() + timedelta(hours=10))})
    assert clash.status_code == 409          # inside the 45 min turnaround
    same_airport = post(client, "/api/flights", {
        "flight_no": "TS102", "origin": "JFK", "destination": "JFK", "aircraft_id": plane,
        "departure": iso(utcnow() + timedelta(hours=30)),
        "arrival": iso(utcnow() + timedelta(hours=32))})
    assert same_airport.status_code == 400


def test_booking_seats_and_capacity(client):
    plane = make_plane(client, seats=6)
    fid = make_flight(client, plane)
    seats = [book(client, fid, last=f"Pax{chr(65 + i)}").get_json()["seat"] for i in range(6)]
    assert seats == ["1A", "1B", "1C", "1D", "1E", "1F"]
    assert book(client, fid).status_code == 409                       # full
    assert book(client, fid, seat="9A").status_code in (400, 409)      # no such seat


def test_requested_seat_conflict_and_rebook_after_cancel(client):
    fid = make_flight(client, make_plane(client, seats=30))
    first = book(client, fid, seat="3C")
    assert first.status_code == 201
    assert book(client, fid, seat="3C").status_code == 409
    pnr = first.get_json()["pnr"]
    assert client.delete(f"/api/bookings/{pnr}?last_name=Smith").status_code == 200
    assert book(client, fid, seat="3C").status_code == 201


def test_lookup_needs_last_name(client):
    fid = make_flight(client, make_plane(client))
    pnr = book(client, fid).get_json()["pnr"]
    assert client.get(f"/api/bookings/{pnr}?last_name=Wrong").status_code == 404
    assert client.get(f"/api/bookings/{pnr}").status_code == 404
    assert client.get(f"/api/bookings/{pnr}?last_name=smith").status_code == 200


def test_checkin_window_and_boarding_pass(client):
    plane = make_plane(client)
    open_flight = make_flight(client, plane, "TS200", hours=5)
    pnr = book(client, open_flight).get_json()["pnr"]
    assert client.get(f"/api/bookings/{pnr}/boarding-pass?last_name=Smith").status_code == 409
    done = post(client, f"/api/bookings/{pnr}/checkin", {"last_name": "Smith"}, headers={})
    assert done.status_code == 200
    bp = client.get(f"/api/bookings/{pnr}/boarding-pass?last_name=Smith").get_json()
    assert bp["passenger"] == "SMITH/ANN" and bp["seat"] == "1A"

    early = make_flight(client, make_plane(client, "N2TEST"), "TS201", hours=72)
    pnr2 = book(client, early).get_json()["pnr"]
    assert post(client, f"/api/bookings/{pnr2}/checkin", {"last_name": "Smith"},
                headers={}).status_code == 409                       # too early

    late = make_flight(client, make_plane(client, "N3TEST"), "TS202", hours=0)
    pnr3 = book(client, late).get_json()["pnr"]
    assert post(client, f"/api/bookings/{pnr3}/checkin", {"last_name": "Smith"},
                headers={}).status_code == 409                       # closed (<45 min)


def test_dispatch_rules_and_status_flow(client):
    fid = make_flight(client, make_plane(client))
    status = lambda payload: client.patch(f"/api/flights/{fid}/status", json=payload, headers=KEY)

    blocked = status({"status": "boarding", "gate": "A1"})
    assert blocked.status_code == 409 and blocked.get_json()["problems"]   # no crew yet

    for crew_id in make_crew(client):
        assert post(client, f"/api/flights/{fid}/crew", {"crew_id": crew_id}).status_code == 201
    assert status({"status": "boarding"}).status_code == 409                # no gate
    assert status({"status": "delayed", "delay_minutes": 20}).status_code == 200
    assert status({"status": "boarding", "gate": "a1"}).get_json()["gate"] == "A1"
    assert status({"status": "arrived"}).status_code == 409                 # skipped departed
    assert status({"status": "departed"}).status_code == 200
    assert status({"status": "arrived"}).status_code == 200
    assert status({"status": "cancelled"}).status_code == 409               # terminal


def test_crew_overlap_blocked(client):
    plane = make_plane(client)
    f1 = make_flight(client, plane, "TS300", hours=5, duration=3)
    f2 = make_flight(client, make_plane(client, "N9TEST"), "TS301", hours=6, duration=3)
    pilot = make_crew(client, pilots=1, cabin=0)[0]
    assert post(client, f"/api/flights/{f1}/crew", {"crew_id": pilot}).status_code == 201
    assert post(client, f"/api/flights/{f2}/crew", {"crew_id": pilot}).status_code == 409


def test_cancelling_flight_cancels_bookings(client):
    fid = make_flight(client, make_plane(client))
    pnr = book(client, fid).get_json()["pnr"]
    client.patch(f"/api/flights/{fid}/status", json={"status": "cancelled"}, headers=KEY)
    assert client.get(f"/api/bookings/{pnr}?last_name=Smith").get_json()["status"] == "flight_cancelled"
    assert book(client, fid).status_code == 409


def test_maintenance_blocked_by_upcoming_flights(client):
    plane = make_plane(client)
    fid = make_flight(client, plane)
    res = client.patch(f"/api/aircraft/{plane}/status", json={"status": "maintenance"}, headers=KEY)
    assert res.status_code == 409 and res.get_json()["flights"]
    client.patch(f"/api/flights/{fid}/status", json={"status": "cancelled"}, headers=KEY)
    assert client.patch(f"/api/aircraft/{plane}/status", json={"status": "maintenance"},
                        headers=KEY).status_code == 200
    dep = utcnow() + timedelta(hours=50)
    assert post(client, "/api/flights", {"flight_no": "TS400", "origin": "JFK",
        "destination": "BOS", "aircraft_id": plane, "departure": iso(dep),
        "arrival": iso(dep + timedelta(hours=1))}).status_code == 409


def test_dashboard_kpis(client):
    plane = make_plane(client, seats=10)
    fid = make_flight(client, plane)
    for i in range(5):
        book(client, fid, last=f"Pax{chr(65 + i)}")
    for crew_id in make_crew(client):
        post(client, f"/api/flights/{fid}/crew", {"crew_id": crew_id})
    for status, extra in (("boarding", {"gate": "B2"}), ("departed", {}), ("arrived", {})):
        client.patch(f"/api/flights/{fid}/status", json={"status": status, **extra}, headers=KEY)
    d = client.get("/api/dashboard", headers=KEY).get_json()
    assert d["on_time_performance_pct"] == 100.0
    assert d["average_load_factor_pct"] == 50.0
    assert d["fleet"]["active"] == 1 and d["passengers_booked"] == 5
