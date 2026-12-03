"""Idempotent seed script, run by the `migrate` service after `alembic upgrade head`.

Safe to run many times: it only inserts rows that do not exist yet.
Module owners add their own seed functions below and call them from main().
"""

from sqlalchemy import select

from app.core.config import settings
from app.core.security import hash_password
from app.db.session import SessionLocal
from app.modules.auth.models import Role, User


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


def main() -> None:
    with SessionLocal() as db:
        seed_users(db)
        # seed_events(db)   # Zhalaladin
    print("seed: done")


if __name__ == "__main__":
    main()
