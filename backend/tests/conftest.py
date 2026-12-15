import os
import sys
import types
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("SECRET_KEY", "test-only-secret-key-with-at-least-32-bytes")
os.environ.setdefault("DATABASE_URL", "postgresql://test:test@127.0.0.1:5432/test_db")
os.environ.setdefault("AUTH0_DOMAIN", "example.auth0.com")
os.environ.setdefault("AUTH0_AUDIENCE", "test-client-id")

# Unit tests for pure business logic must not open a real PostgreSQL connection.
database_stub = types.ModuleType("database")
database_stub.get_db = lambda: None
sys.modules.setdefault("database", database_stub)
