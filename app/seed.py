"""Idempotent seed script, run by the `migrate` service after `alembic upgrade head`.

Safe to run many times: it only inserts rows that do not exist yet.
Module owners add their own seed functions below and call them from main().
"""

from datetime import datetime, timedelta, timezone
from string import ascii_uppercase

from sqlalchemy import select

from app.core.config import settings
from app.core.security import hash_password
from app.db.session import SessionLocal
from app.modules.auth.models import Role, User
from app.modules.orders.models import Event, Seat, Venue


def seed_users(db) -> None:
    admin_role = db.scalar(select(Role).where(Role.name == "admin"))
    if db.scalar(select(User).where(User.email == settings.admin_email)) is None:
        db.add(
            User(
                email=settings.admin_email,
                password_hash=hash_password(settings.admin_password),
                full_name="System Admin",
                role_id=admin_role.id,
            )
        )
        db.commit()
        print(f"seed: created admin {settings.admin_email}")


# ---------- orders module (Zhalaladin) ----------

ORGANIZER_EMAIL = "organizer@tickets.kz"
ORGANIZER_PASSWORD = "OrganizerPass123!"  # local development only (see CONTRACT.md 3.5)

# Each section: (name, rows, seats_per_row, price_kzt). 2*10 + 4*20 = 100 seats per event.
DEMO_SECTIONS = [("VIP", 2, 10, 25000), ("A", 4, 20, 12000)]
DEMO_EVENTS = [
    # (title, category, days from now, description)
    ("Almaty Jazz Night", "concert", 30, "Evening of live jazz at the arena."),
    ("Stand-up Comedy Evening", "standup", 45, "Local comedians, one night only."),
]


def seed_events(db) -> None:
    """Organizer + one venue in Almaty + two published events with seats. Safe to run many times."""
    organizer = db.scalar(select(User).where(User.email == ORGANIZER_EMAIL))
    if organizer is None:
        organizer_role = db.scalar(select(Role).where(Role.name == "organizer"))
        organizer = User(
            email=ORGANIZER_EMAIL,
            password_hash=hash_password(ORGANIZER_PASSWORD),
            full_name="Demo Organizer",
            role_id=organizer_role.id,
        )
        db.add(organizer)
        db.flush()  # get organizer.id without committing yet
        print(f"seed: created organizer {ORGANIZER_EMAIL}")

    venue = db.scalar(select(Venue).where(Venue.name == "Almaty Arena", Venue.city == "Almaty"))
    if venue is None:
        venue = Venue(
            name="Almaty Arena", city="Almaty", address="Momyshuly St 2/1", created_by=organizer.id
        )
        db.add(venue)
        db.flush()
        print("seed: created venue Almaty Arena")

    for title, category, days_ahead, description in DEMO_EVENTS:
        exists = db.scalar(select(Event).where(Event.title == title, Event.venue_id == venue.id))
        if exists is not None:
            continue
        event = Event(
            venue_id=venue.id,
            organizer_id=organizer.id,
            title=title,
            description=description,
            category=category,
            starts_at=datetime.now(timezone.utc) + timedelta(days=days_ahead),
            status="published",
        )
        db.add(event)
        db.flush()
        seats = [
            Seat(event_id=event.id, section=section, row_label=ascii_uppercase[r],
                 seat_number=n, price_kzt=price)
            for section, rows, per_row, price in DEMO_SECTIONS
            for r in range(rows)
            for n in range(1, per_row + 1)
        ]
        db.add_all(seats)
        print(f"seed: created event '{title}' with {len(seats)} seats")

    db.commit()  # everything above is saved together, or nothing is


def main() -> None:
    with SessionLocal() as db:
        seed_users(db)
        seed_events(db)   # Zhalaladin
    print("seed: done")


if __name__ == "__main__":
    main()
