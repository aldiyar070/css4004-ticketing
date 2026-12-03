"""Test setup shared by all modules.

Integration tests run against a REAL PostgreSQL database (`tickets_test`), not SQLite,
because locking / isolation behaviour must be the same as in production.

Isolation: every test starts with empty tables (TRUNCATE ... RESTART IDENTITY CASCADE)
and the three roles re-seeded, so tests never depend on each other.
"""

import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+psycopg://tickets:tickets_dev_password@localhost:5433/tickets_test",
)
# Make the app itself use the test database too (engine is created at import time).
os.environ["DATABASE_URL"] = TEST_DATABASE_URL

from app.db.models import Base  # noqa: E402
from app.db.session import get_db  # noqa: E402
from app.main import app  # noqa: E402

engine = create_engine(TEST_DATABASE_URL, pool_pre_ping=True)
TestingSessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@pytest.fixture(scope="session", autouse=True)
def create_schema():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield
    Base.metadata.drop_all(engine)


@pytest.fixture(autouse=True)
def clean_tables():
    tables = ", ".join(f'"{t.name}"' for t in Base.metadata.sorted_tables)
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
        conn.execute(text("INSERT INTO roles (id, name) VALUES (1,'buyer'),(2,'organizer'),(3,'admin')"))
    yield


@pytest.fixture
def db():
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def client():
    def override_get_db():
        session = TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


# ---------- helpers every module can use ----------

def register_and_login(client, email: str, role: str = "buyer", password: str = "Passw0rd123") -> dict:
    """Creates a user and returns Authorization headers for it."""
    r = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password, "full_name": "Test User", "role": role},
    )
    assert r.status_code == 201, r.text
    r = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def make_admin(db, email: str = "admin@test.kz", password: str = "Adm1nPass123") -> None:
    """Admins cannot self-register, so tests insert one directly."""
    from app.core.security import hash_password
    from app.modules.auth.models import User

    db.add(User(email=email, password_hash=hash_password(password), full_name="Admin", role_id=3))
    db.commit()


@pytest.fixture
def admin_headers(client, db):
    make_admin(db)
    r = client.post("/api/v1/auth/login", json={"email": "admin@test.kz", "password": "Adm1nPass123"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}
