from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.security import hash_password, verify_password
from app.modules.auth.models import Role, User


def get_role(db: Session, name: str) -> Role:
    role = db.scalar(select(Role).where(Role.name == name))
    if role is None:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, f"Role '{name}' is not seeded")
    return role


def register_user(db: Session, email: str, password: str, full_name: str, role_name: str) -> User:
    email = email.lower()
    user = User(
        email=email,
        password_hash=hash_password(password),
        full_name=full_name,
        role_id=get_role(db, role_name).id,
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        # The UNIQUE constraint on users.email is the source of truth: two concurrent
        # registrations with the same email cannot both succeed, even across replicas.
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Email already registered")
    db.refresh(user)
    return user


def authenticate(db: Session, email: str, password: str) -> User:
    user = db.scalar(select(User).where(User.email == email.lower()))
    # Same error for "no such user" and "wrong password" so emails cannot be enumerated.
    if user is None or not verify_password(password, user.password_hash):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid email or password")
    if not user.is_active:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Account is deactivated")
    return user


def get_user_or_404(db: Session, user_id: int) -> User:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    return user
