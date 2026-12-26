# Architecture
```mermaid
flowchart LR
  Client -->|HTTP| API
  Rider -->|ping 5s| API
  API --> PG[(Postgres)]
  API --> R[(Redis: GEO, queue, pubsub)]
  R --> W[Dispatch worker + sweeper]
  W --> PG
  R -->|pubsub| SSE[SSE gateway]
  SSE --> Client
```
One deployable; the worker runs as background tasks, never inside a request.

## Data model
- users(id, role, capacity, load, lat, lng)
- orders(id, customer, restaurant, rider, status, paid, total, idem_key)
- offers(id, order, rider, status, expires_at)
- order_events(order, kind, at): history and delay reasons
- webhook_events(id): replay protection
- Redis: riders:geo, riders:seen, rider:{id}:orders, dispatch:queue

## No double assignment
1. The order row is locked while offering or accepting.
2. Partial unique indexes allow one pending and one accepted offer per order.
3. `load` is reserved by a conditional UPDATE when the offer is made; a CHECK enforces `load <= capacity`.
4. Accept requires the offer to be pending and unexpired by the database clock, so late accepts get 409.

## Location scaling
Pings touch only Redis (O(log N)). 10k riders at 5s = 2k writes/s. Next step: shard GEO keys by city or zone.

## Trade-offs
- Postgres is the source of truth; a lost queue job is recovered by the 1s sweeper.
- Capacity counts pending offers, so a slot is held for up to 30s.
- ETA is straight-line distance at 20 km/h, not road routing.
- Redis pubsub drops messages for disconnected clients; SSE sends a full snapshot on reconnect.
- No migration tool; the schema is created at startup.
