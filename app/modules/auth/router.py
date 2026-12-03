from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.deps import get_current_user, require_roles
from app.core.security import create_access_token
from app.db.session import get_db
from app.modules.auth import service
from app.modules.auth.models import Role, User
from app.modules.auth.schemas import (
    AnyRole,
    ChangeRoleIn,
    ChangeStatusIn,
    LoginIn,
    RegisterIn,
    TokenOut,
    UpdateMeIn,
    UserOut,
)

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])
admin_router = APIRouter(
    prefix="/api/v1/admin/users",
    tags=["admin-users"],
    dependencies=[Depends(require_roles("admin"))],
)


@router.post("/register", response_model=UserOut, status_code=status.HTTP_201_CREATED)
def register(body: RegisterIn, db: Session = Depends(get_db)):
    user = service.register_user(db, body.email, body.password, body.full_name, body.role)
    return UserOut.from_user(user)


@router.post("/login", response_model=TokenOut)
def login(body: LoginIn, db: Session = Depends(get_db)):
    user = service.authenticate(db, body.email, body.password)
    token = create_access_token(user.id, user.role.name)
    return TokenOut(access_token=token, expires_in=settings.jwt_expire_minutes * 60)


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(get_current_user)):
    return UserOut.from_user(user)


@router.patch("/me", response_model=UserOut)
def update_me(body: UpdateMeIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    user = db.merge(user)
    user.full_name = body.full_name
    db.commit()
    db.refresh(user)
    return UserOut.from_user(user)


@admin_router.get("", response_model=list[UserOut])
def list_users(
    role: AnyRole | None = None,
    is_active: bool | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    stmt = select(User).join(Role).order_by(User.id).limit(limit).offset(offset)
    if role is not None:
        stmt = stmt.where(Role.name == role)
    if is_active is not None:
        stmt = stmt.where(User.is_active == is_active)
    return [UserOut.from_user(u) for u in db.scalars(stmt).unique()]


@admin_router.patch("/{user_id}/role", response_model=UserOut)
def change_role(
    user_id: int,
    body: ChangeRoleIn,
    admin: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if user_id == admin.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Admins cannot change their own role")
    user = service.get_user_or_404(db, user_id)
    user.role_id = service.get_role(db, body.role).id
    db.commit()
    db.refresh(user)
    return UserOut.from_user(user)


@admin_router.patch("/{user_id}/status", response_model=UserOut)
def change_status(
    user_id: int,
    body: ChangeStatusIn,
    admin: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if user_id == admin.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Admins cannot deactivate themselves")
    user = service.get_user_or_404(db, user_id)
    user.is_active = body.is_active
    db.commit()
    db.refresh(user)
    return UserOut.from_user(user)
