import socket

from fastapi import Depends, FastAPI, Request, Response, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.modules.auth.router import admin_router as admin_users_router
from app.modules.auth.router import router as auth_router
from app.modules.orders.router import router as orders_router  # Zhalaladin

INSTANCE_ID = socket.gethostname()

app = FastAPI(
    title="Event Ticketing Backend",
    version="1.0.0",
    description=(
        "CSS4004 Distributed Systems final project. A distributed backend for selling "
        "event tickets: seats are sold exactly once under concurrent load."
    ),
)


@app.middleware("http")
async def add_instance_header(request: Request, call_next):
    # Shows which backend replica served the request (proves nginx load balancing).
    response = await call_next(request)
    response.headers["X-Served-By"] = INSTANCE_ID
    return response


@app.get("/health", tags=["health"])
def health(response: Response, db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
        db_ok = True
    except Exception:
        db_ok = False
    if not db_ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return {"status": "ok" if db_ok else "degraded", "instance": INSTANCE_ID, "database": db_ok}


# --- Module routers. Each owner registers their router here. ---
app.include_router(auth_router)          # Aldiyar
app.include_router(admin_users_router)   # Aldiyar
app.include_router(orders_router)        # Zhalaladin
# app.include_router(tickets_router)     # Aiday
