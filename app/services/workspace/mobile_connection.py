"""The shared mobile key and the address for the ClawMobile app.

Every route that checks, shows or changes the key uses this module.
"""

import secrets
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

from app.config import settings
from app.services.workspace.system_settings import (
    get_setting_value_runtime,
    set_setting_value,
)

MOBILE_API_KEY_KEY = "mobile_gateway_api_key"
MOBILE_KEY_HEADER = "X-OpenClaw-API-Key"


def get_mobile_key(db: Optional[Session] = None) -> tuple[Optional[str], Optional[str]]:
    """Return the key in use and where it comes from."""
    stored = get_setting_value_runtime(MOBILE_API_KEY_KEY, db=db)
    if stored:
        return stored, MOBILE_API_KEY_KEY
    if settings.MOBILE_GATEWAY_API_KEY:
        return settings.MOBILE_GATEWAY_API_KEY, "MOBILE_GATEWAY_API_KEY"
    if settings.OPENCLAW_API_KEY:
        return settings.OPENCLAW_API_KEY, "OPENCLAW_API_KEY"
    return None, None


def mobile_key_matches(configured: Optional[str], presented: Optional[str]) -> bool:
    if not configured or not presented:
        return False
    return secrets.compare_digest(presented.encode(), configured.encode())


def set_mobile_key(db: Session, custom_key: Optional[str] = None) -> Dict[str, Any]:
    """Store a custom key, or a generated one; return the change without the key."""
    _, previous_source = get_mobile_key(db)
    set_setting_value(
        db,
        MOBILE_API_KEY_KEY,
        custom_key or secrets.token_hex(32),
        description="Operator-selected mobile gateway API key",
    )
    return {"from": previous_source, "to": "custom" if custom_key else "generated"}


def mask_mobile_key(key: Optional[str]) -> Optional[str]:
    """Show 12 characters of a long key and nothing of a short one."""
    if not key:
        return None
    if len(key) < 32:
        return "********"
    return f"{key[:8]}...{key[-4:]}"


def describe_mobile_key(db: Session) -> Dict[str, Any]:
    """What a signed-in user may see of the key."""
    key, source = get_mobile_key(db)
    return {
        "api_key_configured": bool(key),
        "api_key_preview": mask_mobile_key(key),
        "api_key_source": source,
    }


def mobile_base_url(request_base_url: Any) -> str:
    """The configured mobile address, or the one of the current request."""
    configured = (settings.MOBILE_BASE_URL or "").strip().rstrip("/")
    if configured.endswith("/mobile"):
        return configured
    if configured.endswith("/api/v1"):
        return f"{configured}/mobile"
    root = configured or str(request_base_url).rstrip("/")
    return f"{root}{settings.API_V1_STR}/mobile"
