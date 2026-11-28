from app.routes.admin_blueprints import register_admin_blueprints
from flask import Blueprint
from app.services.rate_limiter import enforce_general_limit, general_admin_limiter
from app.services.admin_utils import (
    admin_required as _admin_required,
    developer_or_admin_required as _dev_admin_required,
    create_auto_version as _create_auto_version,
    AttrProxy as _AttrProxy,
    render_admin as _render_admin,
    list_view as _list_view,
    _export_csv as _export_csv_util,
)


admin_bp = Blueprint('admin', __name__)


@admin_bp.before_request
def _general_admin_limit():
    """Apply the broad per-user/IP ceiling to admin routes (F10)."""
    return enforce_general_limit(general_admin_limiter, 'admin')


# Re-export utilities for use in this file
admin_required = _admin_required
developer_or_admin_required = _dev_admin_required
create_auto_version = _create_auto_version
AttrProxy = _AttrProxy
render_admin = _render_admin
list_view = _list_view
export_csv = _export_csv_util
# ── Blueprint Registration ──
# Import and register all admin blueprints

# Register all blueprints with the admin blueprint
register_admin_blueprints(admin_bp)
