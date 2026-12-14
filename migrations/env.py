# migrations/env.py
import logging
import os
from logging.config import fileConfig

from alembic import context
from flask import current_app

# Alembic Config object providing access to values within alembic.ini
config = context.config

# Configure Python logging from alembic.ini without disabling existing Flask/Werkzeug loggers
if config.config_file_name is not None and os.path.exists(config.config_file_name):
    fileConfig(config.config_file_name, disable_existing_loggers=False)

logger = logging.getLogger("alembic.env")


def get_engine():
    try:
        # Compatible with Flask-SQLAlchemy < 3
        return current_app.extensions["migrate"].db.get_engine()
    except (TypeError, AttributeError):
        # Compatible with Flask-SQLAlchemy >= 3
        return current_app.extensions["migrate"].db.engine


def get_engine_url():
    try:
        return get_engine().url.render_as_string(hide_password=False).replace(
            "%", "%%"
        )
    except AttributeError:
        return str(get_engine().url).replace("%", "%%")


config.set_main_option("sqlalchemy.url", get_engine_url())
target_db = current_app.extensions["migrate"].db


def get_metadata():
    if hasattr(target_db, "metadatas"):
        return target_db.metadatas[None]
    return target_db.metadata


def run_migrations_offline():
    """Run migrations in 'offline' mode with SQLite batch support."""
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=get_metadata(),
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
        compare_type=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online():
    """Run migrations in 'online' mode with SQLite batch support and empty-diff guard."""

    def process_revision_directives(context, revision, directives):
        if config.cmd_opts is not None:
            is_autogenerate = getattr(config.cmd_opts, "autogenerate", False)
        else:
            rev_ctx = getattr(context.opts.get("fn"), "__self__", None)
            is_autogenerate = bool(
                rev_ctx
                and getattr(rev_ctx, "command_args", {}).get("autogenerate", False)
            )

        if is_autogenerate and directives:
            script = directives[0]
            if script.upgrade_ops.is_empty():
                directives[:] = []
                logger.info("No schema changes detected.")

    conf_args = dict(current_app.extensions["migrate"].configure_args)
    if conf_args.get("process_revision_directives") is None:
        conf_args["process_revision_directives"] = process_revision_directives

    conf_args["render_as_batch"] = True
    conf_args["compare_type"] = True

    connectable = get_engine()

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=get_metadata(),
            **conf_args
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()