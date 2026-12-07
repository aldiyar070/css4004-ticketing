"""Request / response models for the tickets module (owner: Aiday). Every request body has Field(...) limits."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


# ---------- tickets ----------

class TicketOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    order_id: int
    code: str
    status: str
    issued_at: datetime
    used_at: datetime | None


class VerifyIn(BaseModel):
    # The code is a uuid4 string (36 characters) read from the QR code at the door.
    code: str = Field(min_length=1, max_length=36)

    @field_validator("code")
    @classmethod
    def strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("must not be blank")
        return v


# ---------- notifications ----------

class NotificationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    type: str
    message: str
    is_read: bool
    created_at: datetime


# ---------- admin ----------

class EventStats(BaseModel):
    event_id: int
    title: str
    status: str
    seats_total: int
    seats_sold: int
    seats_reserved: int
    revenue_kzt: int  # sum of PAID orders only (refunded orders do not count)


class StatsOut(BaseModel):
    cached: bool  # true = answer came from Redis (may be up to 30 s old)
    generated_at: datetime  # when the numbers were computed from PostgreSQL
    events: list[EventStats]


class AuditLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    actor_id: int | None  # NULL = the system (background worker)
    action: str
    entity: str
    entity_id: int
    details: dict
    created_at: datetime
