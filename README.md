# LifeLink 360 - Backend + Firmware (virtual phase)

```
Wokwi ESP32-S3  --HTTP POST /api/patient-data-->  Flask backend  --SSE /api/stream-->  status page / your website
 (pots + NTC + simulated GPS)                     rules + hospital selection + SQLite
```

## 1. Run the backend (Windows, VS Code terminal)

```
cd backend
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
python app.py
```
Open http://localhost:5000 - the live status page. It stays empty until a reading arrives.

## 2. Send data without Wokwi (quick check)

```
python tools/sim_client.py --scenario normal
python tools/sim_client.py --scenario cardiac
python tools/sim_client.py --scenario critical
python tools/sim_client.py --scenario respiratory --drop-after 15 --drop-for 10
```
Two ambulances at once (use two terminals): add `--ambulance AMB002` to the second command. The status page shows a button for each ambulance.
The last one drops the "network" for 10 seconds and then replays the buffered readings.
Watch the status page: the severity, the recommended hospital, and the event list update live.

## 3. Run the firmware in Wokwi

1. In your existing PulseCorridor PlatformIO project, replace `src/main.cpp` and `diagram.json` with the files in `firmware/`.
2. Build (`pio run`), then start the Wokwi simulation.
3. Choose the server route in `main.cpp` (`SERVER_URL`):
   - `http://host.wokwi.internal:5000/api/patient-data` needs Wokwi's private gateway (check your plan).
   - Otherwise run `ngrok http 5000` and use `https://<your-name>.ngrok-free.dev/api/patient-data`.
4. The Serial Monitor should show `HTTP 200 {"stored":true,...}` every second.

Which control does what (GPIO in brackets): pot1 = heart rate (4), pot2 = SpO2 (5), pot3 = systolic BP (6), pot4 = diastolic BP (7), NTC = temperature (8). The diagram now starts at normal values.

| Scenario | Set (Wokwi sliders) | Status page should show |
|---|---|---|
| Normal | leave the defaults | Stable, General |
| Elevated, cardiac | pot1 (heart rate) about 750, or pot3 (systolic) about 750, or pot4 (diastolic) about 950 | Elevated, Cardiac |
| Elevated, respiratory | pot2 (SpO2) about 560 | Elevated, Respiratory |
| Critical (one severe vital) | pot2 about 400, or pot1 about 1000, or pot3 about 950 | Critical |
| Fever | NTC temperature slider to 39 C | Elevated |
| Network drop | stop the server for 10 s, then start it again | buffered readings are re-sent |

Two things to know while testing:
- The recommended hospital changes only after the current one has been held for 10 s (`min_hold_ms` in `config.json`), so wait about 10 s after moving a slider. For demos you can lower it to 3000.
- Once the driver has pressed Confirm, a better hospital appears as a "Better option" tag instead of replacing the confirmed one.

## 4. Rules (same in firmware and backend)

- Severity points: HR outside 50-120 (+2), SpO2 below 92 (+3), systolic outside 90-160 (+2), diastolic outside 50-110 (+2), temp above 38.6 (+2). 0-1 Stable, 2-4 Elevated, 5+ Critical, so any one abnormal vital is at least Elevated.
- Single-vital override: SpO2 below 90, HR above 150 or below 40, or systolic above 180 or below 85 makes the level Critical on its own. These cut-offs are demo values; have a clinician review them before any real use.
- Condition: SpO2 below 92 = Respiratory; else abnormal HR, systolic BP or diastolic above 110 = Cardiac; else General.
- Hospital score = (specialty matches ? 30 : 0) - ETA minutes. The choice changes only if another hospital wins by 5 points and the current one has been held for 10 s. After the driver confirms a hospital, a better option is only shown as a suggestion.
- Tune these in `rules.py` and `config.json`.

## 4b. Traffic junctions (virtual)

Three sample junctions sit on the route (`junctions` in `config.json`, timings in `traffic`). Every GPS reading moves them through these stages:

| Stage | Trigger | Signal |
|---|---|---|
| Normal | no ambulance within 500 m | normal cycle |
| Advance notice | ambulance within 500 m | unchanged |
| Preemption | ambulance within 200 m | amber 3 s, then all-red 2 s |
| Priority green | clearance finished | green for the ambulance, held until every ambulance has passed |
| Returning | last ambulance 40 m past its closest point | cycle is pulled back at most 3 s per 10 s cycle |
| Normal | out-of-sync time reaches 0 | normal cycle |

Safety rules: an ambulance that stops sending GPS is released after 10 s, a junction never holds priority longer than 60 s, and with two ambulances the junction serves the one arriving first and recovers only after the last has passed. The same logic (`junctions.py`) is what the ESP32 junction node will run later.

Try it with two ambulances 3 s apart (two terminals; at 40 m/s the route takes about 70 s):
```
python tools/sim_client.py --scenario normal --ambulance AMB001 --speed-mps 40 --seconds 80
python tools/sim_client.py --scenario critical --ambulance AMB002 --speed-mps 40 --seconds 77
```
The Wokwi ESP32 follows the same route at about 40 km/h (about 4 minutes), so it triggers the same stages.

## 5. API

| Method and path | Purpose |
|---|---|
| POST /api/patient-data | ESP32 sends a reading. Returns severity, condition, recommended hospital |
| GET /api/state | Current state for all ambulances, hospitals, route, recent events |
| GET /api/junctions | State of every traffic junction (stage, signal, queue of ambulances, recovery) |
| GET /api/stream | Live updates (Server-Sent Events) for the website |
| POST /api/confirm | Driver confirms a hospital: `{"ambulance_id","hospital_id"}` |
| POST /api/ack | Hospital acknowledges the incoming patient |
| POST /api/hospitals/<id> | `{"accepting": false}` marks a hospital unavailable |
| GET /api/trips/<trip_id>/readings | Stored readings from SQLite (`lifelink.db`) |

Message format from the ESP32: `ambulance_id, trip_id, seq, ts (epoch seconds), heart_rate, spo2, systolic_bp, diastolic_bp, temperature, lat, lng, speed_kmh, status, buffered`. Duplicates (same trip_id + seq) are ignored.

## 6. Tests

```
pip install pytest
python -m pytest tests
```

## 7. Before any real use

- Hospitals and the route are SAMPLE placeholders. Replace them.
- CORS is open and the ESP32 uses `setInsecure()` for the https demo. Set `LIFELINK_API_KEY` (server) and `API_KEY` (firmware), use HTTPS with a real certificate, and restrict CORS.
- Do not store real patient data until you have consent, access control, and legal review.

## 8. Next steps

1. Connect your website (`pulsecorridor-prototype.html`) to `/api/stream` instead of its internal fake vitals.
2. Replace its SVG route with a real map (Leaflet + OpenStreetMap) and an ambulance image; add sign-in.
3. Add the junction/traffic logic to the backend (or keep it in the website for now), with a list of active ambulances per junction.
4. Add hospital capacity (beds, incoming patients) to the hospital score, and a per-hospital view that lists only its own incoming ambulances.
5. Move to real sensors one at a time.
