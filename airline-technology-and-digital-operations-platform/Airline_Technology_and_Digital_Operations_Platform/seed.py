"""Load demo data through the real API:  python seed.py   (then python app.py)"""
import os
import random
from datetime import timedelta

from app import create_app, iso, utcnow

app = create_app()
client = app.test_client()
H = {"X-API-Key": app.config["OPS_API_KEY"]}


def post(path, payload):
    res = client.post(path, json=payload, headers=H)
    assert res.status_code in (200, 201), (path, res.get_json())
    return res.get_json()


def patch(path, payload):
    res = client.patch(path, json=payload, headers=H)
    assert res.status_code == 200, (path, res.get_json())
    return res.get_json()


if client.get("/api/aircraft", headers=H).get_json():
    raise SystemExit("Database already has data - delete airline.db to reseed.")

fleet = [("N101AX", "Airbus A320", 180), ("N102AX", "Airbus A321", 220),
         ("N201BX", "Boeing 737-800", 189), ("N301CX", "Embraer E190", 100)]
plane = {reg: post("/api/aircraft", {"registration": reg, "model": m, "seats": s})["id"]
         for reg, m, s in fleet}

pilots = [post("/api/crew", {"name": n, "role": "pilot"})["id"] for n in
          ["Capt. Maria Lopez", "Capt. James Okoye", "FO Priya Nair", "FO Daniel Weiss"]]
cabin = [post("/api/crew", {"name": n, "role": "cabin"})["id"] for n in
         ["Aisha Khan", "Tom Brandt", "Lena Fischer"]]

now = utcnow().replace(minute=0, second=0)
plan = [  # flight, origin, dest, aircraft, hours from now, duration (h)
    ("AX101", "JFK", "LHR", "N101AX", -30, 7), ("AX102", "LHR", "JFK", "N102AX", -28, 8),
    ("AX201", "JFK", "SFO", "N201BX", 6, 6), ("AX202", "SFO", "JFK", "N201BX", 20, 5),
    ("AX305", "JFK", "BOS", "N301CX", 4, 1), ("AX410", "LHR", "DXB", "N101AX", 10, 7),
    ("AX411", "DXB", "LHR", "N102AX", 30, 7),
]
flights = {}
for no, o, d, reg, start, hours in plan:
    dep = now + timedelta(hours=start)
    flights[no] = post("/api/flights", {"flight_no": no, "origin": o, "destination": d,
        "aircraft_id": plane[reg], "departure": iso(dep),
        "arrival": iso(dep + timedelta(hours=hours))})["id"]


def crew_up(fid, p, c):
    for crew_id in (*p, *c):
        post(f"/api/flights/{fid}/crew", {"crew_id": crew_id})


# Two flights that already operated (one on time, one late) for the KPIs
crew_up(flights["AX101"], pilots[:2], cabin[:1])
patch(f"/api/flights/{flights['AX101']}/status", {"status": "boarding", "gate": "B12"})
patch(f"/api/flights/{flights['AX101']}/status", {"status": "departed"})
patch(f"/api/flights/{flights['AX101']}/status", {"status": "arrived"})
crew_up(flights["AX102"], pilots[2:], cabin[1:2])
patch(f"/api/flights/{flights['AX102']}/status", {"status": "delayed", "delay_minutes": 50})
patch(f"/api/flights/{flights['AX102']}/status", {"status": "boarding", "gate": "C4"})
patch(f"/api/flights/{flights['AX102']}/status", {"status": "departed"})
patch(f"/api/flights/{flights['AX102']}/status", {"status": "arrived"})

# Upcoming flights: crew, a delay, bookings
crew_up(flights["AX305"], pilots[:2], cabin[:1])
crew_up(flights["AX201"], pilots[2:], cabin[1:2])
patch(f"/api/flights/{flights['AX201']}/status", {"status": "delayed", "delay_minutes": 25})

first = ["Ava", "Liam", "Noah", "Mia", "Ethan", "Zoe", "Omar", "Ines", "Raj", "Chloe"]
last = ["Smith", "Garcia", "Chen", "Patel", "Novak", "Silva", "Kim", "Brown", "Ali", "Rossi"]
for no, fid in flights.items():
    if no in ("AX101", "AX102"):
        continue
    for _ in range(random.randint(25, 60) if no != "AX305" else 70):
        f, l = random.choice(first), random.choice(last)
        client.post("/api/bookings", json={"flight_id": fid, "first_name": f,
                    "last_name": l, "email": f"{f}.{l}@example.com".lower()})

print("Demo data loaded. Ops key:", app.config["OPS_API_KEY"])
