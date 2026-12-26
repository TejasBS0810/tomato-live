# Tomato Live
Order dispatch and live tracking backend. FastAPI, Postgres, Redis. API docs at `/docs`.

## Setup
    docker compose up --build
Or: `pip install -r requirements.txt`, set the variables in `.env.example` (export them), then
`uvicorn app.main:app`.

## Test logins
Run `DEMO_PASSWORD=... python scripts/seed.py <url>`; the admin comes from `ADMIN_EMAIL` / `ADMIN_PASSWORD`.
TODO: list the live demo logins here.

## Flow
create order -> pay (`/api/payments/mock/{id}`) -> restaurant ACCEPTED, READY -> rider pings, lists offers,
accepts -> PICKED_UP -> DELIVERED.

Create order body: `{"restaurant_id", "items":[{"name","price","qty"}], "delivery_location":{"lat","lng"}}`
(location defaults to the customer's). Status body: `{"status":"ACCEPTED"}`. Totals are integers.

## Tracking
`GET /api/orders/{id}/track` is SSE. Send a Bearer header or `?token=`. Each `order` event carries
status, rider_location and eta_seconds.

## Tests
    BASE_URL=http://localhost:8000 OFFER_TTL=4 pytest -q      # server needs EVAL_HOOKS=true OFFER_TTL=4
    python scripts/simulate.py http://localhost:8000

## Feature status
M1-M6 done. M7: tool-calling LLM with template fallback; rule-based delay reasons at `/api/ops/delays`.
G1, G2 done. Rate limiting on login, order creation and support. Not done: batching by route, surge.

## AI usage log
Claude generated the first version of the code, tests and docs. TODO: add what you reviewed and changed.
