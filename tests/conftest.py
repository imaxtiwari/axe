"""Shared pytest fixtures for AXE tests."""

import base64
import json
import os
import time
from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jose import jwt as _jwt
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from axe.config import Settings, get_settings
from axe.db.base import Base
from axe.security.encryption import EncryptedJSON, generate_fernet_key


@pytest.fixture(scope="session")
def test_db_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Return a temporary SQLite DB path."""
    return tmp_path_factory.mktemp("axe_test_db") / "test.db"


@pytest.fixture(scope="session")
def db_url(test_db_path: Path) -> str:
    return f"sqlite+aiosqlite:///{test_db_path}"


@pytest.fixture(scope="session")
def encryption_key() -> str:
    """Generate a per-test-run Fernet key for EncryptedJSON columns."""
    return generate_fernet_key()


@pytest_asyncio.fixture(scope="session")
async def engine(db_url: str, encryption_key: str):
    """Create an async engine with WAL + FK pragmas and encrypted columns configured."""
    # Ensure the encryption fallback used by EncryptedJSON columns is set in CI
    # environments that do not have a real ENCRYPTION_KEY env var.
    os.environ.setdefault("ENCRYPTION_KEY", encryption_key)
    if hasattr(get_settings, "cache_clear"):
        get_settings.cache_clear()
    EncryptedJSON.configure(encryption_key)
    engine = create_async_engine(db_url, future=True)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("PRAGMA journal_mode=WAL;"))
        await conn.execute(text("PRAGMA foreign_keys=ON;"))

    yield engine

    await engine.dispose()


@pytest_asyncio.fixture
async def connection(engine) -> AsyncGenerator[AsyncConnection, None]:
    """Provide a transactional database connection for a single test.

    Uses a savepoint so code under test can commit without escaping the
    test-scoped transaction; the outermost savepoint is rolled back at the
    end of each test to keep tests isolated.
    """
    async with engine.connect() as connection:
        transaction = await connection.begin_nested()
        yield connection
        await transaction.rollback()


@pytest_asyncio.fixture
async def db_session(connection: AsyncConnection) -> AsyncGenerator[AsyncSession, None]:
    """Provide a transactional session that rolls back after each test."""
    session_maker = async_sessionmaker(
        connection,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
        autocommit=False,
    )
    session = session_maker()
    yield session
    await session.close()


@pytest_asyncio.fixture
async def db_session_factory(connection: AsyncConnection) -> async_sessionmaker[AsyncSession]:
    """Return a sessionmaker bound to the test connection/transaction."""
    return async_sessionmaker(
        connection,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
        autocommit=False,
    )


# --- Verified HTTP identity (Clerk JWT + DB membership) ---------------------
# HTTP tests authenticate with synthetic signed tokens; identity headers are
# never trusted. See tests/test_step04_identity.py for the model.


@pytest.fixture(scope="module")
def signing_key() -> tuple[str, dict[str, Any]]:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = private.public_key().public_numbers()

    def encode(value: int) -> str:
        return (
            base64.urlsafe_b64encode(value.to_bytes((value.bit_length() + 7) // 8, "big"))
            .decode()
            .rstrip("=")
        )

    public = {
        "kty": "RSA",
        "kid": "synthetic",
        "alg": "RS256",
        "use": "sig",
        "n": encode(numbers.n),
        "e": encode(numbers.e),
    }
    pem = private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    return pem, public


@pytest.fixture
def auth_settings(signing_key: tuple[str, dict[str, Any]]) -> Settings:
    return Settings(
        app_env="test",
        clerk_issuer="https://issuer.example.invalid",
        clerk_authorized_parties=["https://signin.example.invalid"],
        clerk_jwks_json=json.dumps({"keys": [signing_key[1]]}),
    )


@pytest.fixture
def auth_headers(
    signing_key: tuple[str, dict[str, Any]],
) -> Callable[[str], dict[str, str]]:
    """Return a factory minting Bearer headers for a member email."""

    def _headers(email: str) -> dict[str, str]:
        now = int(time.time())
        claims = {
            "iss": "https://issuer.example.invalid",
            "sub": "user_synthetic",
            "sid": "sess_synthetic",
            "iat": now - 1,
            "nbf": now - 1,
            "exp": now + 60,
            "azp": "https://signin.example.invalid",
            "email": email,
            "email_verified": True,
        }
        token = _jwt.encode(claims, signing_key[0], algorithm="RS256", headers={"kid": "synthetic"})
        return {"Authorization": f"Bearer {token}"}

    return _headers
