import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from app.config import settings
from app.db import Base, Session, engine
from app.main import app
from scripts.seed_merchants import seed


@pytest.fixture(scope="session", autouse=True)
def postgres():
    test = create_engine(settings.url(testing=True))
    assert test.url.database == "catalogbridge_test"
    config = Config("alembic.ini")
    config.attributes["engine"] = test
    command.upgrade(config, "head")
    command.check(config)
    Session.configure(bind=test)
    yield
    Session.configure(bind=engine)
    test.dispose()


@pytest.fixture(autouse=True)
def reset(postgres):
    with Session.begin() as db:
        assert db.get_bind().url.database == "catalogbridge_test"
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(table.delete())
        seed(db)
        seed(db)
    yield


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c
