"""Auth & RBAC tests (owner: Aldiyar)."""

from concurrent.futures import ThreadPoolExecutor

from app.core.security import create_access_token, decode_access_token, hash_password, verify_password
from tests.conftest import register_and_login


# ---------- unit tests (no HTTP) ----------

def test_password_hash_roundtrip():
    h = hash_password("Secret123")
    assert h != "Secret123"
    assert verify_password("Secret123", h)
    assert not verify_password("wrong", h)


def test_jwt_contains_user_and_role():
    payload = decode_access_token(create_access_token(42, "organizer"))
    assert payload["sub"] == "42"
    assert payload["role"] == "organizer"


# ---------- integration tests (HTTP + real Postgres) ----------

def test_register_and_login(client):
    r = client.post(
        "/api/v1/auth/register",
        json={"email": "Ali@Mail.kz", "password": "Passw0rd123", "full_name": "Ali"},
    )
    assert r.status_code == 201
    body = r.json()
    assert body["email"] == "ali@mail.kz"  # emails are normalised to lower case
    assert body["role"] == "buyer"
    assert "password" not in body and "password_hash" not in body

    r = client.post("/api/v1/auth/login", json={"email": "ali@mail.kz", "password": "Passw0rd123"})
    assert r.status_code == 200
    assert r.json()["token_type"] == "bearer"


def test_duplicate_email_conflict(client):
    register_and_login(client, "dup@mail.kz")
    r = client.post(
        "/api/v1/auth/register",
        json={"email": "dup@mail.kz", "password": "Passw0rd123", "full_name": "Dup"},
    )
    assert r.status_code == 409


def test_concurrent_registration_same_email_only_one_wins(client):
    """Race condition: 10 parallel registrations with one email -> exactly one 201."""
    payload = {"email": "race@mail.kz", "password": "Passw0rd123", "full_name": "Racer"}

    def attempt(_):
        return client.post("/api/v1/auth/register", json=payload).status_code

    with ThreadPoolExecutor(max_workers=10) as pool:
        codes = list(pool.map(attempt, range(10)))
    assert codes.count(201) == 1
    assert codes.count(409) == 9


def test_cannot_self_register_as_admin(client):
    r = client.post(
        "/api/v1/auth/register",
        json={"email": "evil@mail.kz", "password": "Passw0rd123", "full_name": "Evil", "role": "admin"},
    )
    assert r.status_code == 422


def test_input_validation(client):
    bad = [
        {"email": "not-an-email", "password": "Passw0rd123", "full_name": "A B"},
        {"email": "a@mail.kz", "password": "short1", "full_name": "A B"},
        {"email": "a@mail.kz", "password": "onlyletters", "full_name": "A B"},
        {"email": "a@mail.kz", "password": "Passw0rd123", "full_name": " "},
    ]
    for body in bad:
        assert client.post("/api/v1/auth/register", json=body).status_code == 422, body


def test_wrong_password_and_unknown_user_same_error(client):
    register_and_login(client, "u@mail.kz")
    r1 = client.post("/api/v1/auth/login", json={"email": "u@mail.kz", "password": "WrongPass1"})
    r2 = client.post("/api/v1/auth/login", json={"email": "nobody@mail.kz", "password": "WrongPass1"})
    assert r1.status_code == r2.status_code == 401
    assert r1.json() == r2.json()


def test_me_requires_token(client):
    assert client.get("/api/v1/auth/me").status_code == 401
    bad = {"Authorization": "Bearer not.a.jwt"}
    assert client.get("/api/v1/auth/me", headers=bad).status_code == 401


def test_me_and_update(client):
    headers = register_and_login(client, "me@mail.kz", role="organizer")
    r = client.get("/api/v1/auth/me", headers=headers)
    assert r.status_code == 200 and r.json()["role"] == "organizer"
    r = client.patch("/api/v1/auth/me", headers=headers, json={"full_name": "New Name"})
    assert r.status_code == 200 and r.json()["full_name"] == "New Name"


def test_buyer_cannot_access_admin_endpoints(client):
    headers = register_and_login(client, "buyer@mail.kz")
    assert client.get("/api/v1/admin/users", headers=headers).status_code == 403


def test_admin_lists_and_filters_users(client, admin_headers):
    register_and_login(client, "b1@mail.kz")
    register_and_login(client, "o1@mail.kz", role="organizer")
    r = client.get("/api/v1/admin/users", headers=admin_headers, params={"role": "organizer"})
    assert r.status_code == 200
    assert [u["email"] for u in r.json()] == ["o1@mail.kz"]


def test_admin_changes_role(client, admin_headers):
    register_and_login(client, "promote@mail.kz")
    users = client.get("/api/v1/admin/users", headers=admin_headers, params={"role": "buyer"}).json()
    uid = users[0]["id"]
    r = client.patch(f"/api/v1/admin/users/{uid}/role", headers=admin_headers, json={"role": "organizer"})
    assert r.status_code == 200 and r.json()["role"] == "organizer"


def test_deactivated_user_cannot_login_or_use_token(client, admin_headers):
    headers = register_and_login(client, "bye@mail.kz")
    uid = client.get("/api/v1/auth/me", headers=headers).json()["id"]
    r = client.patch(f"/api/v1/admin/users/{uid}/status", headers=admin_headers, json={"is_active": False})
    assert r.status_code == 200
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 401
    r = client.post("/api/v1/auth/login", json={"email": "bye@mail.kz", "password": "Passw0rd123"})
    assert r.status_code == 403


def test_admin_cannot_demote_self(client, admin_headers):
    me = client.get("/api/v1/auth/me", headers=admin_headers).json()
    r = client.patch(f"/api/v1/admin/users/{me['id']}/role", headers=admin_headers, json={"role": "buyer"})
    assert r.status_code == 400


def test_health_reports_instance(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["database"] is True
    assert "X-Served-By" in r.headers
