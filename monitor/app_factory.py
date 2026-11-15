"""Flask app construction and template filters for the monitor."""

from __future__ import annotations

from _thread import allocate_lock


def intcomma(value):
    """Format integer with thousands separator; show — for None/missing."""
    if value is None:
        return "—"
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError, AttributeError):
        return "—"


def as_list(value):
    """Template helper: normalize a scalar-or-list traj field to a list."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def selection_decision_paragraphs(value):
    """Prepare selection-decision text for paragraph rendering in templates."""
    from runtime_utils import split_selection_decision_into_paragraphs

    return split_selection_decision_into_paragraphs(value)


def create_app() -> Flask:
    """Create and configure the monitor Flask app."""
    from flask import Flask
    from routes import register_routes
    from state import load_run_completion_cache

    flask_app = Flask(__name__)
    flask_app.add_template_filter(intcomma, "intcomma")
    flask_app.add_template_filter(as_list, "as_list")
    flask_app.add_template_filter(
        selection_decision_paragraphs, "selection_decision_paragraphs"
    )
    register_routes(flask_app)
    # Compile the large task-detail template during app startup instead of
    # blocking the first task navigation request.
    flask_app.jinja_env.get_template("task_detail.html")
    load_run_completion_cache()
    return flask_app


_app = None
_app_lock = allocate_lock()


def get_app() -> Flask:
    """Return the singleton Flask app, creating it on first real use."""
    global _app
    if _app is None:
        with _app_lock:
            if _app is None:
                _app = create_app()
    return _app


class LazyMonitorApp:
    """Small proxy so WSGI users can still import `main.app` cheaply."""

    def _get_current_object(self):
        return get_app()

    def __call__(self, *args, **kwargs):
        if not args and not kwargs:
            return self._get_current_object()
        return self._get_current_object()(*args, **kwargs)

    def __getattr__(self, name: str):
        return getattr(self._get_current_object(), name)

    def __repr__(self) -> str:
        if _app is None:
            return "<LazyMonitorApp uninitialized>"
        return repr(_app)


app = LazyMonitorApp()
