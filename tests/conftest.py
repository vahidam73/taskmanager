import os
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from app.config import Settings


@pytest.fixture
def database(tmp_path, monkeypatch):
    test_url = os.getenv("TEST_DATABASE_URL")
    if test_url:
        schema = "test_" + uuid4().hex
        admin = create_engine(test_url)
        with admin.begin() as connection:
            connection.exec_driver_sql(f"CREATE SCHEMA {schema}")
        url = make_url(test_url).update_query_dict({"options": f"-csearch_path={schema}"})
        connection_url = url.render_as_string(hide_password=False)
    else:
        connection_url = f"sqlite:///{(tmp_path / 'test.db').as_posix()}"
    monkeypatch.setenv("DATABASE_URL", connection_url)
    engine = create_engine(connection_url)
    try:
        command.upgrade(Config("alembic.ini"), "head")
        yield engine
    finally:
        engine.dispose()
        if test_url:
            with admin.begin() as connection:
                connection.exec_driver_sql(f"DROP SCHEMA {schema} CASCADE")
            admin.dispose()


@pytest.fixture
def settings(database, tmp_path):
    return Settings(_env_file=None, update_mode="webhook",
                    database_url=database.url.render_as_string(hide_password=False),
                    bale_token="123:test", webhook_secret="s" * 40, storage_dir=tmp_path / "files")
