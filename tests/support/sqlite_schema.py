"""The empty SQLite schema as one image.

Here rather than in tests/conftest.py: a test module that does ``from conftest import ...`` gets
tests/integration/conftest.py instead when one process collects both directories.
"""

from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.db.base import Base

_image: bytes | None = None


def schema_image() -> bytes:
    """The empty schema, built once per process: create_all took 130+ ms per test (triggers and
    views included), and this suite opens several thousand databases."""
    global _image
    if _image is None:
        engine = create_engine("sqlite://", poolclass=StaticPool)
        try:
            with engine.begin() as connection:
                Base.metadata.create_all(connection)
            with engine.connect() as connection:
                _image = connection.connection.driver_connection.serialize()
        finally:
            engine.dispose()
    return _image
