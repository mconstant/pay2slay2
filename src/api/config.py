from __future__ import annotations

import os

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from src.lib.auth import session_secret, verify_admin_session
from src.lib.config import get_config
from src.lib.promo import get_active_promo, promo_to_dict
from src.services.yunite_service import YuniteService

router = APIRouter()


@router.get("/config/product")
def get_product_config() -> JSONResponse:
    cfg = get_config()
    product = cfg.product
    integrations = cfg.integrations
    # Override dry_run_banner based on actual dry_run setting
    feature_flags = dict(product.feature_flags)
    feature_flags["dry_run_banner"] = integrations.dry_run
    # Active promo
    promo = get_active_promo()
    promo_data = promo_to_dict(promo) if promo else None
    return JSONResponse(
        {
            "app_name": product.app_name,
            "org_name": product.org_name,
            "banner_url": product.banner_url,
            "media_kit_url": product.media_kit_url,
            "default_locale": product.default_locale,
            "discord_invite_url": product.discord_invite_url,
            "feature_flags": feature_flags,
            "promo": promo_data,
        }
    )


@router.get("/debug/yunite")
def debug_yunite(
    request: Request,
    discord_user_id: str = Query(..., description="Discord user ID to lookup"),
) -> JSONResponse:
    """Debug endpoint to test Yunite API responses. Only available in demo or dry-run mode."""
    app_cfg = getattr(getattr(request, "app", None), "state", None)
    cfg = getattr(app_cfg, "config", None) or get_config()
    integ = cfg.integrations
    demo_mode = os.getenv("DEMO_MODE", "").lower() in ("1", "true", "yes")
    if not (integ.dry_run or demo_mode):
        raise HTTPException(
            status_code=403,
            detail="Debug endpoint is only available in demo or dry-run mode",
        )
    if not integ.dry_run:
        token = request.cookies.get("p2s_admin")
        if not token or not verify_admin_session(token, session_secret()):
            raise HTTPException(status_code=401, detail="Unauthorized")
    yunite = YuniteService(
        api_key=integ.yunite_api_key,
        guild_id=integ.yunite_guild_id,
        base_url=integ.yunite_base_url,
        dry_run=integ.dry_run,
    )
    result = yunite.get_member_debug(discord_user_id)
    result["config"] = {
        "guild_id": integ.yunite_guild_id,
        "base_url": integ.yunite_base_url,
        "dry_run": integ.dry_run,
    }
    return JSONResponse(result)
