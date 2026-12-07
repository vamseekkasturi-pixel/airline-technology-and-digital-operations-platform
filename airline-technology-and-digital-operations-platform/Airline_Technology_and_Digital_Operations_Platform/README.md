# Airline Technology and Digital Operations Platform

A simple base project that brings the main digital systems of an airline into
one platform: fleet, crew, flight operations, passenger booking and check-in,
and an operations dashboard. Built with Flask + SQLite, with a REST API and a
web dashboard.

## Modules
| Module | What it does |
|--------|--------------|
| Fleet | Aircraft register with seat capacity; maintenance status blocks scheduling |
| Crew | Pilots and cabin crew; duty-overlap check when assigning |
| Flight operations | Scheduling, gates, delays, cancellations, status workflow |
| Dispatch rules | A flight cannot start boarding without an active aircraft, 2 pilots, 1 cabin crew and a gate |
| Passenger services | Flight search, booking with automatic seat allocation, check-in window, boarding pass, cancellation |
| Operations dashboard | On-time performance, load factor, fleet availability, flights by status |

## Business rules built in
- No aircraft double-booking (45-minute turnaround between flights); same for crew
- Status flow: `scheduled -> delayed -> boarding -> departed -> arrived` (cancel allowed before departure); no skipping
- Cancelling a flight automatically marks all its bookings `flight_cancelled`
- An aircraft with upcoming flights cannot be moved to maintenance
- Seats are unique per flight (enforced by a database index, so no double-booking even under concurrent requests)
- Check-in opens 24 h and closes 45 min before (delayed) departure
- On-time = arrived with delay of 15 minutes or less
- Passenger lookups need PNR **and** last name, so PNRs cannot be guessed
- Staff endpoints need `X-API-Key`; passenger endpoints are public

## Run
```
pip install -r requirements.txt
python seed.py          # optional demo data (fleet, crew, flights, bookings)
python app.py           # http://localhost:5000
python -m pytest -q     # tests
```
Staff key defaults to `ops-demo-key`. Set your own: `export OPS_API_KEY=<long random value>`.
In the web page, type the key at the top right to unlock the operations dashboard and flight controls.

## API
Times are UTC ISO strings, for example `2026-12-10T14:30`.

**Public**
| Method | Route | Purpose |
|--------|-------|---------|
| GET | /api/flights | search (origin, destination, date, status, flight_no) |
| GET | /api/flights/<id> | flight detail with seats left |
| POST | /api/bookings | `{flight_id, first_name, last_name, email, seat?}` returns PNR + seat |
| GET | /api/bookings/<pnr>?last_name= | view booking |
| POST | /api/bookings/<pnr>/checkin | `{last_name}` |
| GET | /api/bookings/<pnr>/boarding-pass?last_name= | after check-in |
| DELETE | /api/bookings/<pnr>?last_name= | cancel booking |

**Operations (header `X-API-Key`)**
| Method | Route | Purpose |
|--------|-------|---------|
| POST / GET | /api/aircraft | add / list fleet |
| PATCH | /api/aircraft/<id>/status | `active` or `maintenance` |
| POST / GET | /api/crew | add / list crew |
| POST | /api/flights | schedule a flight |
| POST | /api/flights/<id>/crew | `{crew_id}` assign crew |
| PATCH | /api/flights/<id>/status | `{status, delay_minutes?, gate?}` |
| GET | /api/flights/<id>/manifest | passengers, check-in count, crew |
| GET | /api/dashboard | KPIs |

Example:
```
curl -X POST localhost:5000/api/bookings -H "Content-Type: application/json" \
  -d '{"flight_id":3,"first_name":"Ava","last_name":"Chen","email":"ava@example.com"}'
```

## Deploy
```
docker build -t airline-platform .
docker run -p 8000:8000 -e OPS_API_KEY=change-me -v airline_data:/data airline-platform
```

## Ideas to extend
- Real user accounts and roles (dispatcher, gate agent, crew scheduler)
- Pricing and fare classes, payments, e-ticket emails
- Maintenance planning by flight hours; crew duty-time limits
- Live flight tracking feed, weather and delay prediction
- PostgreSQL, background jobs, and a mobile app on the same API
