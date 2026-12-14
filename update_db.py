# update_db.py
"""Database schema migration, atomic backup, diff detection, and CLI management engine for Meswada."""

import argparse
import os
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime

from alembic.autogenerate import compare_metadata
from alembic.config import Config as AlembicConfig
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from flask import current_app, has_app_context
from flask_migrate import (
    downgrade as flask_migrate_downgrade,
    migrate as flask_migrate_migrate,
    stamp as flask_migrate_stamp,
    upgrade as flask_migrate_upgrade,
)
from sqlalchemy import inspect as sa_inspect

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
MIGRATIONS_DIR = os.path.join(BASE_DIR, "migrations")
VERSIONS_DIR = os.path.join(MIGRATIONS_DIR, "versions")
ALEMBIC_INI_PATH = os.path.join(MIGRATIONS_DIR, "alembic.ini")
BACKUPS_DIR = os.path.join(BASE_DIR, "backups")

INITIAL_BASELINE_REVISION = "0001_initial_schema"
APP_TABLES = {"sites", "categories", "posts", "settings"}
DEFAULT_MAX_BACKUPS = 10


def _create_cli_app():
    """Instantiate Flask app with auto_upgrade disabled to avoid recursive migration calls."""
    from app import create_app

    return create_app(auto_upgrade=False)


def _get_db_extension(app):
    """Return the bound SQLAlchemy instance from the Flask-Migrate extension."""
    if "migrate" in app.extensions:
        return app.extensions["migrate"].db
    from app.models import db

    return db


def _get_target_metadata(db_ext):
    """Resolve SQLAlchemy metadata compatibly across Flask-SQLAlchemy versions."""
    if hasattr(db_ext, "metadatas"):
        return db_ext.metadatas[None]
    return db_ext.metadata


def _resolve_sqlite_db_path(app):
    """Resolve the absolute filesystem path to the SQLite database file."""
    uri = app.config.get("SQLALCHEMY_DATABASE_URI", "")
    if uri.startswith("sqlite:///"):
        raw_path = uri[len("sqlite:///") :]
        if os.path.isabs(raw_path):
            return raw_path
        return os.path.abspath(os.path.join(BASE_DIR, raw_path))
    return os.path.join(BASE_DIR, "database.db")


def _get_alembic_config():
    """Load Alembic configuration pointing to the project's migrations directory."""
    if not os.path.isdir(MIGRATIONS_DIR) or not os.path.isfile(ALEMBIC_INI_PATH):
        raise FileNotFoundError(
            f"Migrations directory or alembic.ini not found at '{MIGRATIONS_DIR}'."
        )
    cfg = AlembicConfig(ALEMBIC_INI_PATH)
    cfg.set_main_option("script_location", MIGRATIONS_DIR)
    return cfg


def _get_script_directory():
    """Return the Alembic ScriptDirectory instance for revision graph inspection."""
    return ScriptDirectory.from_config(_get_alembic_config())


def _prune_old_backups(max_backups=DEFAULT_MAX_BACKUPS):
    """Retain only the newest max_backups database backup files in backups/."""
    if max_backups is None or max_backups < 1 or not os.path.isdir(BACKUPS_DIR):
        return []

    backup_files = []
    for entry in os.listdir(BACKUPS_DIR):
        if entry.startswith("database_") and entry.endswith(".db"):
            full_path = os.path.join(BACKUPS_DIR, entry)
            if os.path.isfile(full_path):
                backup_files.append(full_path)

    backup_files.sort(key=lambda p: (os.path.getmtime(p), p))
    removed = []
    while len(backup_files) > max_backups:
        oldest = backup_files.pop(0)
        try:
            os.remove(oldest)
            removed.append(oldest)
        except OSError as err:
            print(f"[WARN] Could not remove old backup '{oldest}': {err}")
    return removed


def create_backup(db_path, action="manual", max_backups=DEFAULT_MAX_BACKUPS):
    """Create an atomic timestamped SQLite backup of db_path using sqlite3.Connection.backup."""
    if not os.path.isfile(db_path):
        print(f"[WARN] Database file not found at '{db_path}'; skipping backup.")
        return None

    os.makedirs(BACKUPS_DIR, exist_ok=True)
    safe_action = re.sub(r"[^a-zA-Z0-9_-]", "_", action or "backup").strip("_") or "backup"
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base_name = f"database_{timestamp}_{safe_action}.db"
    backup_path = os.path.join(BACKUPS_DIR, base_name)

    counter = 1
    while os.path.exists(backup_path):
        backup_path = os.path.join(
            BACKUPS_DIR, f"database_{timestamp}_{counter}_{safe_action}.db"
        )
        counter += 1

    with closing(sqlite3.connect(db_path)) as src_conn:
        with closing(sqlite3.connect(backup_path)) as dst_conn:
            src_conn.backup(dst_conn)

    rel_backup = os.path.relpath(backup_path, BASE_DIR)
    print(f"[BACKUP] Atomic database backup saved: {rel_backup}")
    _prune_old_backups(max_backups=max_backups)
    return backup_path


def _ensure_legacy_settings_table(db_path):
    """Ensure the settings table exists in older pre-Alembic databases before baseline stamping."""
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key VARCHAR(100) NOT NULL PRIMARY KEY,
                value TEXT
            )
            """
        )
        conn.commit()


def _format_diff_items(diffs):
    """Convert Alembic compare_metadata diff tuples into readable summary strings."""
    formatted = []
    for item in diffs:
        if isinstance(item, list):
            formatted.extend(_format_diff_items(item))
            continue
        if not isinstance(item, tuple) or not item:
            formatted.append(str(item))
            continue

        op = item[0]
        if op in ("add_table", "remove_table") and len(item) >= 2:
            formatted.append(f"{op}: {item[1].name}")
        elif op in ("add_column", "remove_column") and len(item) >= 4:
            formatted.append(f"{op}: {item[2]}.{item[3].name}")
        elif op.startswith("modify_") and len(item) >= 4:
            formatted.append(f"{op}: {item[2]}.{item[3]}")
        elif op in ("add_index", "remove_index", "add_constraint", "remove_constraint", "add_fk", "remove_fk") and len(item) >= 2:
            target_name = getattr(item[1], "name", None) or str(item[1])
            formatted.append(f"{op}: {target_name}")
        else:
            formatted.append(str(item))
    return formatted


def inspect_schema_state(app):
    """Inspect current database tables, stamped Alembic revisions, head revisions, and pending scripts."""
    db_ext = _get_db_extension(app)
    db_path = _resolve_sqlite_db_path(app)
    script_dir = _get_script_directory()
    head_revs = tuple(script_dir.get_heads())

    file_exists = os.path.isfile(db_path) and os.path.getsize(db_path) > 0
    if not file_exists:
        pending = [rev.revision for rev in reversed(list(script_dir.walk_revisions("base", "heads")))]
        return {
            "db_path": db_path,
            "file_exists": False,
            "existing_tables": set(),
            "app_tables_present": set(),
            "current_revs": (),
            "head_revs": head_revs,
            "is_legacy_unstamped": False,
            "is_at_head": len(head_revs) == 0,
            "pending_revisions": pending,
        }

    with db_ext.engine.connect() as conn:
        inspector = sa_inspect(conn)
        existing_tables = set(inspector.get_table_names())
        mig_ctx = MigrationContext.configure(conn)
        current_revs = tuple(mig_ctx.get_current_heads())

    db_ext.engine.dispose()

    app_tables_present = existing_tables & APP_TABLES
    is_legacy_unstamped = bool(app_tables_present) and len(current_revs) == 0
    is_at_head = set(current_revs) == set(head_revs) and not is_legacy_unstamped

    pending = []
    if not is_at_head and head_revs:
        if is_legacy_unstamped:
            for rev in reversed(list(script_dir.walk_revisions(INITIAL_BASELINE_REVISION, "heads"))):
                if rev.revision != INITIAL_BASELINE_REVISION:
                    pending.append(rev.revision)
        elif not current_revs:
            pending = [rev.revision for rev in reversed(list(script_dir.walk_revisions("base", "heads")))]
        else:
            lower = current_revs[0] if len(current_revs) == 1 else current_revs
            for rev in reversed(list(script_dir.walk_revisions(lower, "heads"))):
                if rev.revision not in current_revs:
                    pending.append(rev.revision)

    return {
        "db_path": db_path,
        "file_exists": True,
        "existing_tables": existing_tables,
        "app_tables_present": app_tables_present,
        "current_revs": current_revs,
        "head_revs": head_revs,
        "is_legacy_unstamped": is_legacy_unstamped,
        "is_at_head": is_at_head,
        "pending_revisions": pending,
    }


def detect_schema_diffs(app):
    """Compare SQLAlchemy models metadata (app/models.py) against the live SQLite schema."""
    db_ext = _get_db_extension(app)
    db_path = _resolve_sqlite_db_path(app)

    if not os.path.isfile(db_path) or os.path.getsize(db_path) == 0:
        return []

    target_metadata = _get_target_metadata(db_ext)
    with db_ext.engine.connect() as conn:
        mc = MigrationContext.configure(
            conn,
            opts={
                "target_metadata": target_metadata,
                "compare_type": True,
                "render_as_batch": True,
            },
        )
        raw_diffs = compare_metadata(mc, target_metadata)

    db_ext.engine.dispose()
    return _format_diff_items(raw_diffs)


def _resolve_target_revisions(script_dir, revision):
    """Resolve an exact target revision string to a set of revision IDs when deterministic."""
    if revision in ("head", "heads"):
        return set(script_dir.get_heads())
    if revision == "base":
        return set()
    if revision.startswith("+") or revision.startswith("-"):
        return None
    rev_obj = script_dir.get_revision(revision)
    if rev_obj is not None:
        return {rev_obj.revision}
    return None


def perform_upgrade(app, revision="head", quiet_when_current=False):
    """Safely upgrade database schema to the target revision with legacy stamping and atomic backup."""
    script_dir = _get_script_directory()
    state = inspect_schema_state(app)
    db_path = state["db_path"]
    db_ext = _get_db_extension(app)

    if not state["head_revs"]:
        print("[WARN] No migration revisions found in 'migrations/versions/'.")
        return False

    target_revs = _resolve_target_revisions(script_dir, revision)

    # State 4: Database is already stamped and matches target/head revision
    if (
        state["file_exists"]
        and not state["is_legacy_unstamped"]
        and state["current_revs"]
        and target_revs is not None
        and set(state["current_revs"]) == target_revs
    ):
        if not quiet_when_current:
            revs_label = ", ".join(state["current_revs"])
            print(f"[OK] Database schema is up to date (revision: {revs_label}).")
        return False

    # State 1: Fresh database without existing application tables
    if not state["file_exists"] or (not state["app_tables_present"] and not state["current_revs"]):
        print(f"[INFO] Initializing new SQLite database schema to '{revision}'...")
        flask_migrate_upgrade(directory=MIGRATIONS_DIR, revision=revision)
        db_ext.engine.dispose()
        updated_state = inspect_schema_state(app)
        revs_label = ", ".join(updated_state["current_revs"]) or revision
        print(f"[OK] Database initialized successfully at revision: {revs_label}.")
        return True

    # State 2: Pre-Alembic legacy database containing app tables without alembic_version stamp
    if state["is_legacy_unstamped"]:
        print(
            "[INFO] Detected existing pre-Alembic database tables without version stamp. "
            "Preparing safe baseline adoption..."
        )
        create_backup(db_path, action="legacy_stamp")
        if "settings" not in state["existing_tables"]:
            print("[INFO] Creating missing legacy 'settings' table prior to baseline stamp...")
            _ensure_legacy_settings_table(db_path)

        flask_migrate_stamp(directory=MIGRATIONS_DIR, revision=INITIAL_BASELINE_REVISION)
        print(f"[OK] Database stamped with baseline revision '{INITIAL_BASELINE_REVISION}'.")

        if target_revs != {INITIAL_BASELINE_REVISION}:
            print(f"[INFO] Applying newer migrations up to '{revision}'...")
            flask_migrate_upgrade(directory=MIGRATIONS_DIR, revision=revision)
        else:
            flask_migrate_upgrade(directory=MIGRATIONS_DIR, revision=revision)

        db_ext.engine.dispose()
        updated_state = inspect_schema_state(app)
        revs_label = ", ".join(updated_state["current_revs"]) or INITIAL_BASELINE_REVISION
        print(f"[OK] Legacy database synchronized safely at revision: {revs_label}.")
        return True

    # State 3: Stamped database behind target revision
    current_label = ", ".join(state["current_revs"]) or "<none>"
    print(f"[INFO] Upgrading database from '{current_label}' to '{revision}'...")
    create_backup(db_path, action="upgrade")
    flask_migrate_upgrade(directory=MIGRATIONS_DIR, revision=revision)
    db_ext.engine.dispose()

    updated_state = inspect_schema_state(app)
    new_label = ", ".join(updated_state["current_revs"]) or revision
    print(f"[OK] Database upgraded successfully to revision: {new_label}.")
    return True


def auto_upgrade_database(app):
    """Startup hook executed inside create_app() to ensure schema is safely aligned with head."""
    is_reloader_child = os.environ.get("WERKZEUG_RUN_MAIN") == "true"
    perform_upgrade(app, revision="head", quiet_when_current=is_reloader_child)


def upgrade_database(revision="head"):
    """Backward-compatible helper to upgrade the database to head or a specific revision."""
    if has_app_context():
        return perform_upgrade(current_app._get_current_object(), revision=revision)

    app = _create_cli_app()
    with app.app_context():
        return perform_upgrade(app, revision=revision)


def cmd_upgrade(app, revision="head"):
    """CLI handler for 'upgrade'."""
    perform_upgrade(app, revision=revision, quiet_when_current=False)
    return 0


def cmd_downgrade(app, revision="-1"):
    """CLI handler for 'downgrade' with mandatory pre-downgrade atomic backup."""
    state = inspect_schema_state(app)
    db_ext = _get_db_extension(app)

    if not state["file_exists"]:
        print(f"[ERROR] Database file does not exist at '{state['db_path']}'.")
        return 1

    if state["is_legacy_unstamped"]:
        print(
            "[ERROR] Database contains pre-Alembic tables without a version stamp. "
            "Run 'python update_db.py upgrade' first to stamp the baseline safely."
        )
        return 1

    if not state["current_revs"]:
        print("[INFO] Database is already at 'base' revision; nothing to downgrade.")
        return 0

    current_label = ", ".join(state["current_revs"])
    print(f"[INFO] Preparing to downgrade database from '{current_label}' (target: '{revision}')...")
    create_backup(state["db_path"], action="downgrade")

    flask_migrate_downgrade(directory=MIGRATIONS_DIR, revision=revision)
    db_ext.engine.dispose()

    updated_state = inspect_schema_state(app)
    new_label = ", ".join(updated_state["current_revs"]) or "<base>"
    print(f"[OK] Database downgraded successfully. Current revision: {new_label}.")
    return 0


def cmd_migrate(app, message=None, apply_immediately=False):
    """CLI handler for 'migrate': ensures DB is at head, checks diffs, and autogenerates a revision."""
    state = inspect_schema_state(app)
    if not state["is_at_head"]:
        print("[INFO] Aligning database with current 'head' before checking model changes...")
        perform_upgrade(app, revision="head", quiet_when_current=False)

    diffs = detect_schema_diffs(app)
    if not diffs:
        print(
            "[OK] No schema differences detected between app/models.py and database.db. "
            "No migration file generated."
        )
        return 0

    print(f"[INFO] Detected {len(diffs)} schema change(s) in app/models.py:")
    for diff in diffs:
        print(f"  - {diff}")

    migration_msg = (message or "").strip() or "auto_schema_update"
    before_files = set(os.listdir(VERSIONS_DIR)) if os.path.isdir(VERSIONS_DIR) else set()

    print(f"[INFO] Generating new Alembic migration ('{migration_msg}')...")
    flask_migrate_migrate(directory=MIGRATIONS_DIR, message=migration_msg)

    after_files = set(os.listdir(VERSIONS_DIR)) if os.path.isdir(VERSIONS_DIR) else set()
    created_files = sorted(f for f in (after_files - before_files) if f.endswith(".py"))

    if not created_files:
        print("[INFO] Alembic reported no actionable revision operations.")
        return 0

    for filename in created_files:
        print(f"[OK] Created migration script: migrations/versions/{filename}")

    if apply_immediately:
        print("[INFO] Applying newly generated migration (--apply)...")
        perform_upgrade(app, revision="head", quiet_when_current=False)

    return 0


def cmd_status(app, strict=False):
    """CLI handler for 'status' / 'check': prints schema, revision, and model diff diagnostics."""
    state = inspect_schema_state(app)
    rel_db = os.path.relpath(state["db_path"], BASE_DIR)
    current_label = ", ".join(state["current_revs"]) if state["current_revs"] else "<unstamped>"
    if not state["file_exists"]:
        current_label = "<missing>"
    head_label = ", ".join(state["head_revs"]) if state["head_revs"] else "<none>"

    print("=" * 68)
    print("MESWADA DATABASE SCHEMA STATUS")
    print("=" * 68)
    print(f"Database File       : {rel_db} ({'exists' if state['file_exists'] else 'not created yet'})")
    print(f"Current Revision    : {current_label}")
    print(f"Latest Head Revision: {head_label}")

    if state["is_legacy_unstamped"]:
        print(
            f"Alignment State     : LEGACY UNSTAMPED (requires baseline stamp '{INITIAL_BASELINE_REVISION}')"
        )
    elif not state["file_exists"]:
        print("Alignment State     : UNINITIALIZED (requires 'upgrade' to build tables)")
    elif state["is_at_head"]:
        print("Alignment State     : UP TO DATE (at head)")
    else:
        pending_str = ", ".join(state["pending_revisions"]) or "pending changes"
        print(f"Alignment State     : PENDING UPGRADE ({pending_str})")

    diffs = []
    if state["file_exists"] and (state["is_at_head"] or state["is_legacy_unstamped"]):
        diffs = detect_schema_diffs(app)
        if diffs:
            print(f"Unmigrated Diffs    : {len(diffs)} difference(s) detected vs app/models.py")
            for diff in diffs:
                print(f"  - {diff}")
        else:
            print("Unmigrated Diffs    : None (app/models.py matches database schema)")
    else:
        print("Unmigrated Diffs    : Deferred until database is upgraded to head")
    print("=" * 68)

    if strict:
        if not state["file_exists"] or not state["is_at_head"]:
            return 1
        if diffs:
            return 2
    return 0


def cmd_history(app):
    """CLI handler for 'history': lists ordered migration revisions in migrations/versions/."""
    script_dir = _get_script_directory()
    state = inspect_schema_state(app)
    current_set = set(state["current_revs"])
    head_set = set(state["head_revs"])

    revisions = list(reversed(list(script_dir.walk_revisions("base", "heads"))))
    print("=" * 68)
    print("MESWADA MIGRATION REVISION HISTORY")
    print("=" * 68)
    if not revisions:
        print("No migration revisions found in 'migrations/versions/'.")
        print("=" * 68)
        return 0

    for rev in revisions:
        markers = []
        if rev.revision in head_set:
            markers.append("HEAD")
        if rev.revision in current_set:
            markers.append("CURRENT")
        marker_text = f" [{', '.join(markers)}]" if markers else ""
        down_label = rev.down_revision if rev.down_revision else "<base>"
        doc_label = (rev.doc or "").strip() or "no description"
        print(f"- {rev.revision} (from: {down_label}){marker_text}: {doc_label}")

    print("=" * 68)
    return 0


def cmd_backup(app, keep=DEFAULT_MAX_BACKUPS):
    """CLI handler for 'backup': creates an immediate manual atomic SQLite backup."""
    db_path = _resolve_sqlite_db_path(app)
    if not os.path.isfile(db_path):
        print(f"[ERROR] Cannot create backup: database file not found at '{db_path}'.")
        return 1
    backup_path = create_backup(db_path, action="manual", max_backups=keep)
    return 0 if backup_path else 1


def build_arg_parser():
    """Construct the argparse CLI parser supporting subcommands and default upgrade execution."""
    parser = argparse.ArgumentParser(
        prog="python update_db.py",
        description="Meswada SQLite schema migration, backup, rollback, and diff detection utility.",
    )
    subparsers = parser.add_subparsers(dest="command")

    p_upgrade = subparsers.add_parser(
        "upgrade",
        help="Upgrade database schema to 'head' (or a target revision) with automatic backup.",
    )
    p_upgrade.add_argument(
        "revision",
        nargs="?",
        default="head",
        help="Target Alembic revision (default: head).",
    )

    p_downgrade = subparsers.add_parser(
        "downgrade",
        help="Safely roll back database schema (default: -1) after creating an atomic backup.",
    )
    p_downgrade.add_argument(
        "revision",
        nargs="?",
        default="-1",
        help="Target revision or relative step such as -1 or base (default: -1).",
    )

    p_migrate = subparsers.add_parser(
        "migrate",
        help="Autogenerate a new migration script in migrations/versions/ if app/models.py changed.",
    )
    p_migrate.add_argument(
        "-m",
        "--message",
        default="auto_schema_update",
        help="Short migration description message.",
    )
    p_migrate.add_argument(
        "--apply",
        action="store_true",
        help="Immediately apply the generated migration to database.db.",
    )

    p_status = subparsers.add_parser(
        "status",
        aliases=["check"],
        help="Display current database revision, pending migrations, and unmigrated model diffs.",
    )
    p_status.add_argument(
        "--strict",
        action="store_true",
        help="Return non-zero exit code if pending migrations (1) or unmigrated model diffs (2) exist.",
    )

    subparsers.add_parser(
        "history",
        help="List the chronological chain of migration scripts in migrations/versions/.",
    )

    p_backup = subparsers.add_parser(
        "backup",
        help="Create an immediate timestamped SQLite backup inside backups/.",
    )
    p_backup.add_argument(
        "--keep",
        type=int,
        default=DEFAULT_MAX_BACKUPS,
        help=f"Maximum number of recent backups to retain (default: {DEFAULT_MAX_BACKUPS}).",
    )

    return parser


def main(argv=None):
    """CLI entry point; defaults to 'upgrade head' when invoked with no arguments."""
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    command = args.command or "upgrade"

    try:
        app = _create_cli_app()
        with app.app_context():
            if command == "upgrade":
                revision = getattr(args, "revision", "head")
                return cmd_upgrade(app, revision=revision)
            if command == "downgrade":
                return cmd_downgrade(app, revision=args.revision)
            if command == "migrate":
                return cmd_migrate(
                    app,
                    message=args.message,
                    apply_immediately=args.apply,
                )
            if command in ("status", "check"):
                return cmd_status(app, strict=args.strict)
            if command == "history":
                return cmd_history(app)
            if command == "backup":
                return cmd_backup(app, keep=args.keep)

            parser.print_help()
            return 1
    except Exception as err:
        print(f"[ERROR] Database migration operation failed: {err}")
        return 1


if __name__ == "__main__":
    sys.exit(main())