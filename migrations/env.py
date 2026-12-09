from alembic import context

from app.db import Base, engine

bind = context.config.attributes.get("engine", engine)
with bind.connect() as connection:
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()
