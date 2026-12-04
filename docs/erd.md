# Entity-Relationship Diagram (ERD)

Tables created by migrations `0001_users_roles` (auth) and `0002_orders` (events, seats, reservations, orders).
The tickets module (`0003_tickets`: `tickets`, `notifications`, `audit_log`) is documented by its owner.

```mermaid
erDiagram
    roles ||--o{ users : "has"
    users ||--o{ venues : "created_by"
    users ||--o{ events : "organizer_id"
    venues ||--o{ events : "hosts"
    events ||--|{ seats : "has (ON DELETE CASCADE)"
    seats ||--o{ reservations : "held by"
    users ||--o{ reservations : "makes"
    reservations ||--o| orders : "converted into"
    seats ||--o{ orders : "sold as"
    users ||--o{ orders : "buys"
    users ||--o{ idempotency_keys : "sends"

    roles {
        int id PK
        string name UK "buyer, organizer, admin"
    }
    users {
        int id PK
        string email UK
        string password_hash
        string full_name
        int role_id FK
        bool is_active
        timestamptz created_at
    }
    venues {
        int id PK
        string name "UNIQUE with city"
        string city "index"
        string address
        int created_by FK
        timestamptz created_at
    }
    events {
        int id PK
        int venue_id FK
        int organizer_id FK
        string title
        text description "nullable"
        string category "concert, sport, standup, theatre, other"
        timestamptz starts_at
        string status "draft, published, cancelled"
        timestamptz created_at
    }
    seats {
        int id PK
        int event_id FK
        string section
        string row_label "A..Z"
        int seat_number "greater than 0"
        int price_kzt "tenge, greater than 0"
        string status "available, reserved, sold"
    }
    reservations {
        int id PK
        int seat_id FK
        int user_id FK
        string status "active, converted, expired, cancelled"
        timestamptz expires_at "created_at + 10 min"
        timestamptz created_at
    }
    orders {
        int id PK
        int user_id FK
        int reservation_id FK, UK
        int seat_id FK
        int amount_kzt "greater than 0"
        string status "paid, refunded"
        timestamptz created_at
        timestamptz refunded_at "nullable"
    }
    idempotency_keys {
        int user_id PK, FK
        string key PK "1-64 chars"
        string endpoint "POST /api/v1/orders"
        string request_hash "sha256 of JSON body"
        int response_code
        jsonb response_body
        timestamptz created_at
    }
```

## Constraints and indexes (orders module)

| Table | Constraint / index | Type | Why |
|---|---|---|---|
| venues | `uq_venues_name_city (name, city)` | UNIQUE | No duplicate venue in one city → `409` |
| venues | `ix_venues_city` | index | `GET /venues?city=` |
| events | `ck_events_category`, `ck_events_status` | CHECK | Only allowed values can be stored |
| events | `ix_events_status_starts_at (status, starts_at)` | index | Public list: published events ordered by date |
| events | `ix_events_venue_id`, `ix_events_organizer_id` | index | Joins and "my events" |
| seats | `uq_seats_position (event_id, section, row_label, seat_number)` | UNIQUE | A physical seat exists once per event |
| seats | `ck_seats_seat_number_positive`, `ck_seats_price_positive`, `ck_seats_status` | CHECK | Valid numbers and statuses; money is an integer in tenge |
| seats | `ix_seats_event_id_status (event_id, status)` | index | Seat map and `available_seats` count |
| reservations | **`uq_reservations_seat_active (seat_id) WHERE status = 'active'`** | **partial UNIQUE** | At most one active hold per seat; old expired/cancelled holds are history and allowed |
| reservations | `ix_reservations_user_id` | index | "max 4 active per user" check |
| orders | `reservation_id` UNIQUE | UNIQUE | A reservation becomes an order at most once |
| orders | **`uq_orders_seat_paid (seat_id) WHERE status = 'paid'`** | **partial UNIQUE** | A seat is never sold twice; after a refund it can be sold again |
| orders | `ck_orders_amount_positive`, `ck_orders_status` | CHECK | Valid amount and status |
| orders | `ix_orders_user_id` | index | `GET /orders/me` |
| idempotency_keys | `pk_idempotency_keys (user_id, key)` | PRIMARY KEY | One stored response per user + key; `INSERT ... ON CONFLICT` relies on it |

Foreign keys to `users` use `ON DELETE RESTRICT` (a user with orders cannot be deleted).
`seats.event_id` uses `ON DELETE CASCADE` (seats belong to their event).
