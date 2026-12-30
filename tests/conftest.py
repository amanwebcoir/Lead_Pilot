import os
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet


_test_data = tempfile.TemporaryDirectory(prefix="leadpilot-tests-")
_database_file = Path(_test_data.name) / "test.sqlite"

os.environ["PYTHON_DOTENV_DISABLED"] = "1"
os.environ.pop("LEADPILOT_SESSION_SECRET", None)
os.environ.pop("LEADPILOT_TESTING_AUTH_BYPASS", None)
os.environ["DATABASE_URL"] = f"sqlite:///{_database_file.as_posix()}"
os.environ["LEADPILOT_ENCRYPTION_KEY"] = Fernet.generate_key().decode("ascii")

# Configure pytest-asyncio
pytest_plugins = ("pytest_asyncio",)


def pytest_configure():
    from backend.core.db import initialize_database

    initialize_database()


def pytest_sessionfinish(session, exitstatus):
    db_module = __import__("sys").modules.get("backend.core.db")
    if db_module is not None:
        db_module.engine.dispose()
    _test_data._finalizer.detach()

