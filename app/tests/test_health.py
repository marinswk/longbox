from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from app.db import get_session
from app.main import create_app
from app.version import __version__


def _client() -> TestClient:
    return TestClient(create_app())


def test_health():
    # /health is mounted on the bare app and doesn't need DB tables, so
    # lifespan-less invocation is fine here.
    with _client() as client:
        r = client.get("/health")
        assert r.status_code == 200
        assert r.json() == {"status": "ok", "version": __version__}


def test_index_renders_landing_for_empty_library():
    """The other tests share one database, so this one brings its own
    empty session."""
    async def _empty():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        async with AsyncSession(engine) as session:
            yield session
        await engine.dispose()

    app = create_app()
    app.dependency_overrides[get_session] = _empty
    with TestClient(app) as client:
        r = client.get("/")
        assert r.status_code == 200
        assert "Longbox" in r.text
        assert "Your longbox is empty" in r.text


def test_index_loaded_state_shows_counts_and_recent():
    """Once a comic exists, the home page swaps the onboarding strip for
    the live counts + recent additions panel."""
    with _client() as client:
        r = client.post(
            "/add/save",
            data={"title": "Home Page Test #1", "isbn_13": "9789999999991",
                  "publisher": "P", "series": "S"},
        )
        assert r.status_code == 200

        r = client.get("/")
        assert r.status_code == 200
        # Loaded state markers.
        assert "Recently added" in r.text
        assert "Home Page Test #1" in r.text
        # The empty-state copy is gone.
        assert "Your longbox is empty" not in r.text
