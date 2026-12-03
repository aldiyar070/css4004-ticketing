"""Model registry.

Every module's models must be imported here so that Alembic autogenerate
and the test suite (Base.metadata.create_all) can see all tables.
Each owner adds ONE line for their module.
"""

from app.db.base import Base  # noqa: F401
from app.modules.auth import models as auth_models  # noqa: F401  (Aldiyar)

from app.modules.orders import models as orders_models  # noqa: F401  (Zhalaladin)
# from app.modules.tickets import models as tickets_models  # (Aiday)
