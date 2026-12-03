"""Request / response models for the orders module. Every request body has Field(...) limits."""

from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Category = Literal["concert", "sport", "standup", "theatre", "other"]
EventStatus = Literal["draft", "published", "cancelled"]
SeatStatus = Literal["available", "reserved", "sold"]

MAX_ROWS_PER_SECTION = 26  # rows are labelled A..Z
MAX_SEATS_PER_ROW = 50
MAX_PRICE_KZT = 10_000_000


def _strip(v: str) -> str:
    v = v.strip()
    if not v:
        raise ValueError("must not be blank")
    return v


# ---------- venues ----------

class VenueIn(BaseModel):
    name: str = Field(min_length=1, max_length=150)
    city: str = Field(min_length=1, max_length=80)
    address: str = Field(min_length=1, max_length=255)

    @field_validator("name", "city", "address")
    @classmethod
    def not_blank(cls, v: str) -> str:
        return _strip(v)


class VenueOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    city: str
    address: str
    created_by: int
    created_at: datetime


# ---------- events ----------

class SectionIn(BaseModel):
    name: str = Field(min_length=1, max_length=20)
    rows: int = Field(ge=1, le=MAX_ROWS_PER_SECTION)
    seats_per_row: int = Field(ge=1, le=MAX_SEATS_PER_ROW)
    price_kzt: int = Field(gt=0, le=MAX_PRICE_KZT)

    @field_validator("name")
    @classmethod
    def not_blank(cls, v: str) -> str:
        return _strip(v)


class EventIn(BaseModel):
    venue_id: int = Field(gt=0)
    title: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=5000)
    category: Category
    starts_at: datetime
    sections: list[SectionIn] = Field(min_length=1, max_length=20)

    @field_validator("title")
    @classmethod
    def not_blank(cls, v: str) -> str:
        return _strip(v)

    @field_validator("starts_at")
    @classmethod
    def must_be_future(cls, v: datetime) -> datetime:
        if v.tzinfo is None:  # a time without zone is treated as UTC (project rule: always UTC)
            v = v.replace(tzinfo=timezone.utc)
        if v <= datetime.now(timezone.utc):
            raise ValueError("starts_at must be in the future")
        return v

    @model_validator(mode="after")
    def unique_section_names(self) -> "EventIn":
        names = [s.name for s in self.sections]
        if len(names) != len(set(names)):
            raise ValueError("section names must be unique")
        return self


class EventStatusIn(BaseModel):
    status: EventStatus


class EventOut(BaseModel):
    id: int
    venue_id: int
    organizer_id: int
    title: str
    description: str | None
    category: str
    starts_at: datetime
    status: str
    created_at: datetime
    total_seats: int = 0
    available_seats: int = 0
    min_price_kzt: int | None = None

    @classmethod
    def build(cls, event, total: int = 0, available: int = 0, min_price: int | None = None) -> "EventOut":
        return cls(
            id=event.id,
            venue_id=event.venue_id,
            organizer_id=event.organizer_id,
            title=event.title,
            description=event.description,
            category=event.category,
            starts_at=event.starts_at,
            status=event.status,
            created_at=event.created_at,
            total_seats=total or 0,
            available_seats=available or 0,
            min_price_kzt=min_price,
        )


class SeatOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    section: str
    row_label: str
    seat_number: int
    price_kzt: int
    status: str


# ---------- reservations & orders ----------

class ReservationIn(BaseModel):
    seat_id: int = Field(gt=0)


class ReservationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    seat_id: int
    status: str
    expires_at: datetime


class OrderIn(BaseModel):
    reservation_id: int = Field(gt=0)


class OrderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    reservation_id: int
    seat_id: int
    amount_kzt: int
    status: str
    created_at: datetime
    refunded_at: datetime | None
