# app/__init__.py
from flask import Flask
from flask_migrate import Migrate
from download_assets import ensure_offline_assets
from .lang import LANG
from .models import db
from .routes import main_blueprint
import os

migrate = Migrate()


def create_app(auto_upgrade=True):
    # Verify local offline fonts and Editor.js bundles before initializing the app
    ensure_offline_assets()

    app = Flask(__name__)
    app.secret_key = 'my_super_secret_key_for_editor'
    app.config['UPLOAD_FOLDER'] = 'app/static/uploads'

    # إعدادات مسار قاعدة البيانات لتعمل مع SQLAlchemy
    basedir = os.path.abspath(os.path.dirname(os.path.dirname(__file__)))
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///' + os.path.join(basedir, 'database.db')
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

    os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

    # تهيئة قاعدة البيانات وربط Flask-Migrate مع دعم وضع الدفعات لقاعدة SQLite
    db.init_app(app)
    migrations_dir = os.path.join(basedir, 'migrations')
    migrate.init_app(app, db, directory=migrations_dir, render_as_batch=True)

    with app.app_context():
        # Run non-destructive Alembic schema verification/upgrade on normal startup
        if auto_upgrade and os.environ.get('MESWADA_SKIP_AUTO_UPGRADE') != '1':
            from update_db import auto_upgrade_database
            auto_upgrade_database(app)

    # Inject central language dictionary into all Jinja2 templates
    @app.context_processor
    def inject_lang():
        return {'lang': LANG}

    app.register_blueprint(main_blueprint)
    return app