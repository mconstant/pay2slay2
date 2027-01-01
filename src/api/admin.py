import json
import os
import time as _time
from collections.abc import Generator
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from prometheus_client import Counter
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.lib.admin_audit import AdminAuditPayload, record_admin_audit
from src.lib.auth import (
    issue_admin_session,
    session_secret,
    verify_admin_password,
    verify_admin_session,
    verify_session,
)
from src.lib.crypto import decrypt_value, encrypt_value, validate_banano_seed
from src.lib.observability import get_logger
from src.models.models import (
    AbuseFlag,
    AdminAudit,
    AdminUser,
    Payout,
    RewardAccrual,
    SecureConfig,
    User,
    VerificationRecord,
)
from src.services.banano_client import BananoClient, seed_to_address
from src.services.fortnite_service import FortniteService, seed_kill_baseline
from src.services.yunite_service import YuniteService

router = APIRouter(prefix="/admin")
log = get_logger("api.admin")


def _get_allowed_discord_usernames() -> set[str]:
    """Get comma-separated Discord usernames from env, return as lowercase set."""
    raw = os.getenv("ADMIN_DISCORD_USERNAMES", "")
    return {u.strip().lower() for u in raw.split(",") if u.strip()}


# Admin metrics
ADMIN_REVERIFY_TOTAL = Counter("admin_reverify_total", "Admin reverify requests", ["result"])
ADMIN_PAYOUT_RETRY_TOTAL = Counter(
    "admin_payout_retry_total", "Admin payout retry attempts", ["result"]
)


def _get_db(request: Request) -> Generator[Session, None, None]:
    session_factory = request.app.state.session_factory
    session = session_factory()
    try:
        yield session
    finally:
        session.close()


def _require_admin(request: Request) -> None:
    token = request.cookies.get("p2s_admin")
    email = verify_admin_session(token, session_secret()) if token else None
    if not email:
        raise HTTPException(status_code=401, detail="Unauthorized")


@router.post("/login")
def admin_login(
    request: Request,
    email: str = Body(None, embed=True),
    password: str | None = Body(None, embed=True),
    db: Session = Depends(_get_db),  # noqa: B008
) -> JSONResponse:
    # Check if user is logged in via Discord and has an allowed username
    token = request.cookies.get("p2s_session")
    uid = verify_session(token, session_secret()) if token else None

    allowed_usernames = _get_allowed_discord_usernames()

    if uid and allowed_usernames:
        # Check if this Discord user is in the allowed list
        user = db.query(User).filter(User.discord_user_id == uid).one_or_none()
        if user and user.discord_username:
            if user.discord_username.lower() in allowed_usernames:
                # Grant admin access based on Discord username
                admin_email = f"{user.discord_username}@discord"
                token = issue_admin_session(admin_email, session_secret())
                resp = JSONResponse(
                    {"email": admin_email, "discord_username": user.discord_username}
                )
                resp.set_cookie("p2s_admin", token, httponly=True, samesite="lax")
                record_admin_audit(
                    db,
                    AdminAuditPayload(
                        action="admin_login",
                        actor_email=admin_email,
                        target_type="admin_user",
                        target_id=user.discord_username,
                        summary="login via Discord username",
                    ),
                )
                db.commit()
                log.info("admin_login_discord", discord_username=user.discord_username)
                return resp

    # Fallback to email-based login (for AdminUser table)
    if not email:
        raise HTTPException(status_code=401, detail="Unauthorized")
    admin = (
        db.query(AdminUser)
        .filter(AdminUser.email == email, AdminUser.is_active.is_(True))
        .one_or_none()
    )

    if not admin:
        raise HTTPException(status_code=401, detail="Unauthorized")
    dry_run = bool(
        getattr(
            getattr(getattr(request.app.state, "config", None), "integrations", None),
            "dry_run",
            False,
        )
    )
    if admin.password_hash:
        if not password or not verify_admin_password(password, admin.password_hash):
            raise HTTPException(status_code=401, detail="Unauthorized")
    elif not dry_run:
        raise HTTPException(status_code=401, detail="Unauthorized")
    token = issue_admin_session(email, session_secret())
    resp = JSONResponse({"email": email})
    resp.set_cookie("p2s_admin", token, httponly=True, samesite="lax")
    record_admin_audit(
        db,
        AdminAuditPayload(
            action="admin_login",
            actor_email=email,
            target_type="admin_user",
            target_id=email,
            summary="login",
        ),
    )
    db.commit()
    log.info("admin_login", email=email)
    return resp


@router.post("/reverify")
def admin_reverify(
    request: Request,
    discord_id: str = Body(..., embed=True),
    _: None = Depends(_require_admin),
    db: Session = Depends(_get_db),  # noqa: B008
) -> JSONResponse:
    user = db.query(User).filter(User.discord_user_id == discord_id).one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    # Build Yunite service from app config
    app_state = getattr(getattr(request, "app", None), "state", None)
    cfg_obj = getattr(app_state, "config", None)
    integrations = getattr(cfg_obj, "integrations", None)
    if integrations is None:
        raise HTTPException(status_code=500, detail="Config not loaded")
    yunite = YuniteService(
        api_key=integrations.yunite_api_key,
        guild_id=integrations.yunite_guild_id,
        base_url=integrations.yunite_base_url,
        dry_run=integrations.dry_run,
    )
    old_epic_id = user.epic_account_id
    epic_id = yunite.get_epic_id_for_discord(discord_id)
    user.epic_account_id = epic_id
    # Seed kill baseline so only kills after linking earn payouts
    if epic_id and epic_id != old_epic_id:
        fortnite = FortniteService(
            api_key=integrations.fortnite_api_key,
            base_url=integrations.fortnite_base_url,
            per_minute_limit=int(integrations.rate_limits.get("fortnite_per_min", 60)),
            dry_run=integrations.dry_run,
        )
        user.last_settled_kill_count = seed_kill_baseline(fortnite, epic_id)
    # Do not change guild membership here; separate Discord check would be needed
    vr = VerificationRecord(
        user_id=user.id,
        discord_user_id=user.discord_user_id,
        discord_guild_member=user.discord_guild_member,
        epic_account_id=epic_id,
        source="admin_reverify",
        status="ok",
        detail=None,
    )
    db.add(vr)
    db.commit()
    record_admin_audit(
        db,
        AdminAuditPayload(
            action="admin_reverify",
            actor_email=None,
            target_type="user",
            target_id=discord_id,
            summary="reverify",
        ),
    )
    db.commit()
    log.info("admin_reverify", discord_id=discord_id, epic_account_id=epic_id)
    ADMIN_REVERIFY_TOTAL.labels(result="accepted").inc()
    return JSONResponse(
        {"status": "accepted", "discord_id": discord_id, "epic_account_id": epic_id}
    )


@router.post("/payouts/retry")
def admin_payouts_retry(
    request: Request,
    payout_id: int = Body(..., embed=True),
    _: None = Depends(_require_admin),
    db: Session = Depends(_get_db),  # noqa: B008
) -> JSONResponse:
    payout = db.query(Payout).filter(Payout.id == payout_id).one_or_none()
    if not payout:
        raise HTTPException(status_code=404, detail="Payout not found")
    # Idempotency: if already has tx_hash and status sent, return success quickly
    if payout.tx_hash and payout.status == "sent":
        ADMIN_PAYOUT_RETRY_TOTAL.labels(result="already_sent").inc()
        log.info("admin_payout_retry_already_sent", payout_id=payout_id, tx_hash=payout.tx_hash)
        return JSONResponse(
            {"status": "already_sent", "payout_id": payout_id, "tx_hash": payout.tx_hash}
        )
    # Attempt resend using configured node
    app_state = getattr(getattr(request, "app", None), "state", None)
    cfg_obj = getattr(app_state, "config", None)
    integrations = getattr(cfg_obj, "integrations", None)
    if integrations is None:
        raise HTTPException(status_code=500, detail="Config not loaded")
    # Load operator seed for bananopie signing.
    # `.first()` with order_by(id desc) survives any duplicate-row drift
    # (e.g. from an out-of-sync alembic_version that allowed two inserts
    # before the UNIQUE index was added). Cleanup endpoint exists at
    # /admin/config/operator-seed/dedupe.
    seed_row = (
        db.query(SecureConfig)
        .filter(SecureConfig.key == "operator_seed")
        .order_by(SecureConfig.id.desc())
        .first()
    )
    seed = decrypt_value(seed_row.encrypted_value) if seed_row else None
    if not seed:
        return JSONResponse(
            {
                "status": "error",
                "detail": "operator_seed not found in SecureConfig — cannot sign transactions",
            },
            status_code=500,
        )
    banano = BananoClient(node_url=integrations.node_rpc, dry_run=integrations.dry_run, seed=seed)
    amount_ban = payout.amount_ban
    amount_raw = banano.ban_to_raw(amount_ban)
    payout.error_detail = None  # reset before retry
    try:
        tx = banano.send(
            source_wallet="operator",
            to_address=payout.address,
            amount_raw=amount_raw,
            amount_ban=amount_ban,
        )
    except Exception as send_exc:
        tx = None
        payout.error_detail = f"send exception: {send_exc!s}"[:500]
    if tx:
        payout.tx_hash = tx
        payout.status = "sent"
        payout.error_detail = None
        ADMIN_PAYOUT_RETRY_TOTAL.labels(result="sent").inc()
        log.info("admin_payout_retry_sent", payout_id=payout_id, tx_hash=tx)
    else:
        payout.status = "failed"
        payout.error_detail = payout.error_detail or "retry: send returned no tx hash"
        ADMIN_PAYOUT_RETRY_TOTAL.labels(result="failed").inc()
        log.warning("admin_payout_retry_failed", payout_id=payout_id, error=payout.error_detail)
    record_admin_audit(
        db,
        AdminAuditPayload(
            action="admin_payout_retry",
            actor_email=None,
            target_type="payout",
            target_id=str(payout_id),
            summary=payout.status,
            detail=payout.error_detail,
        ),
    )
    db.commit()
    return JSONResponse(
        {
            "status": payout.status,
            "payout_id": payout_id,
            "tx_hash": payout.tx_hash,
            "error_detail": payout.error_detail,
        }
    )


@router.get("/audit")
def admin_audit_query(  # noqa: PLR0913 - explicit filter params acceptable here
    request: Request,
    action: str | None = None,
    actor_email: str | None = None,
    target_type: str | None = None,
    limit: int = 50,
    offset: int = 0,
    _: None = Depends(_require_admin),
    db: Session = Depends(_get_db),  # noqa: B008
) -> JSONResponse:
    """Query admin audit events with optional filters."""
    limit = min(max(limit, 1), 200)
    stmt = select(AdminAudit).order_by(AdminAudit.created_at.desc()).offset(offset).limit(limit)
    if action:
        stmt = stmt.filter(AdminAudit.action == action)
    if actor_email:
        stmt = stmt.filter(AdminAudit.actor_email == actor_email)
    if target_type:
        stmt = stmt.filter(AdminAudit.target_type == target_type)
    rows = db.execute(stmt).scalars().all()
    return JSONResponse(
        {
            "count": len(rows),
            "limit": limit,
            "offset": offset,
            "events": [
                {
                    "id": r.id,
                    "created_at": r.created_at.isoformat()
                    if getattr(r, "created_at", None)
                    else None,
                    "action": r.action,
                    "actor_email": r.actor_email,
                    "target_type": r.target_type,
                    "target_id": r.target_id,
                    "summary": r.summary,
                }
                for r in rows
            ],
        }
    )


@router.get("/stats")
def admin_stats(
    request: Request,
    _: None = Depends(_require_admin),
    db: Session = Depends(_get_db),  # noqa: B008
) -> JSONResponse:
    """Aggregate system statistics for dashboards (fast COUNT/SUM queries)."""
    user_count = db.query(func.count(User.id)).scalar() or 0
    verifications_ok = (
        db.query(func.count(VerificationRecord.id))
        .filter(VerificationRecord.status == "ok")
        .scalar()
        or 0
    )
    payouts_sent_sum = (
        db.query(func.coalesce(func.sum(Payout.amount_ban), 0))
        .filter(Payout.status == "sent")
        .scalar()
        or 0
    )
    payouts_pending_sum = (
        db.query(func.coalesce(func.sum(Payout.amount_ban), 0))
        .filter(Payout.status == "pending")
        .scalar()
        or 0
    )
    accruals_sum = db.query(func.coalesce(func.sum(RewardAccrual.amount_ban), 0)).scalar() or 0
    accruals_pending = (
        db.query(func.coalesce(func.sum(RewardAccrual.amount_ban), 0))
        .filter(RewardAccrual.settled.is_(False))
        .scalar()
        or 0
    )
    abuse_flags = db.query(func.count(AbuseFlag.id)).scalar() or 0

    # Get operator balance from Banano node
    app_state = getattr(request.app, "state", None)
    cfg_obj = getattr(app_state, "config", None)
    integrations = getattr(cfg_obj, "integrations", None)
    payout_cfg = getattr(cfg_obj, "payout", None)

    operator_balance: float | None = None
    operator_pending: float | None = None
    operator_account = os.getenv("P2S_OPERATOR_ACCOUNT", "")

    # If no env var, try to derive from stored seed (dedupe-safe)
    if not operator_account:
        seed_config = (
            db.query(SecureConfig)
            .filter(SecureConfig.key == "operator_seed")
            .order_by(SecureConfig.id.desc())
            .first()
        )
        if seed_config:
            decrypted = decrypt_value(seed_config.encrypted_value)
            if decrypted:
                operator_account = seed_to_address(decrypted) or ""

    if integrations and operator_account:
        try:
            banano = BananoClient(
                node_url=integrations.node_rpc,
                dry_run=integrations.dry_run,
            )
            operator_balance, operator_pending = banano.account_balance(operator_account)
        except Exception as e:
            log.warning("Failed to fetch operator balance", error=str(e))

    # Get payout config values (runtime overrides take precedence)
    ban_per_kill = payout_cfg.payout_amount_ban_per_kill if payout_cfg else 0
    daily_cap = payout_cfg.daily_payout_cap if payout_cfg else 0
    weekly_cap = payout_cfg.weekly_payout_cap if payout_cfg else 0
    from src.jobs.__main__ import SCHEDULER_CONFIG_PATH as _SCP

    if _SCP.exists():
        try:
            _ovr = json.loads(_SCP.read_text()).get("payout", {})
            if "ban_per_kill" in _ovr:
                ban_per_kill = float(_ovr["ban_per_kill"])
            if "daily_kill_cap" in _ovr:
                daily_cap = int(_ovr["daily_kill_cap"])
            if "weekly_kill_cap" in _ovr:
                weekly_cap = int(_ovr["weekly_kill_cap"])
        except Exception:
            pass
    scheduler_minutes = payout_cfg.scheduler_minutes if payout_cfg else 0

    return JSONResponse(
        {
            "users_total": user_count,
            "verifications_ok": verifications_ok,
            "payouts_sent_ban": float(payouts_sent_sum),
            "payouts_pending_ban": float(payouts_pending_sum),
            "accruals_total_ban": float(accruals_sum),
            "accruals_pending_ban": float(accruals_pending),
            "abuse_flags": abuse_flags,
            # Operator wallet
            "operator_account": operator_account,
            "operator_balance_ban": operator_balance,
            "operator_pending_ban": operator_pending,
            # Payout config
            "ban_per_kill": float(ban_per_kill),
            "daily_kill_cap": daily_cap,
            "weekly_kill_cap": weekly_cap,
            "scheduler_minutes": scheduler_minutes,
            "dry_run": integrations.dry_run if integrations else True,
        }
    )


@router.get("/health/extended")
def admin_health_extended(request: Request, _: None = Depends(_require_admin)) -> JSONResponse:
    """Extended health with DB latency probe and uptime."""
    started_at = getattr(request.app.state, "started_at", None)
    now = datetime.now(UTC)
    uptime_sec = (now - started_at).total_seconds() if started_at else None
    session_factory = getattr(request.app.state, "session_factory", None)
    db_ok = False
    latency_ms: float | None = None
    if session_factory:
        try:  # pragma: no cover - simple probe
            import time as _t

            t0 = _t.perf_counter()
            s = session_factory()
            try:
                s.execute("SELECT 1")
                db_ok = True
            finally:
                s.close()
            latency_ms = (_t.perf_counter() - t0) * 1000.0
        except Exception:
            db_ok = False
    return JSONResponse(
        {
            "status": "ok" if db_ok else "degraded",
            "db_ok": db_ok,
            "db_latency_ms": latency_ms,
            "uptime_sec": uptime_sec,
            "config_error": getattr(request.app.state, "config_error", None),
            "db_init_error": getattr(request.app.state, "db_init_error", None),
        }
    )


@router.post("/config/operator-seed")
def admin_set_operator_seed(
    request: Request,
    seed: str = Body(..., embed=True),
    _: None = Depends(_require_admin),
    db: Session = Depends(_get_db),  # noqa: B008
) -> JSONResponse:
    """Securely store the operator wallet seed (encrypted at rest).

    The seed is validated (64 hex chars) and encrypted before storage.
    """
    # Get admin email from cookie for audit
    token = request.cookies.get("p2s_admin")
    admin_email = verify_admin_session(token, session_secret()) if token else "unknown"

    # Validate seed format
    seed = seed.strip()
    if not validate_banano_seed(seed):
        raise HTTPException(
            status_code=400,
            detail="Invalid seed format. Must be 64 hexadecimal characters.",
        )

    # Encrypt and store
    encrypted = encrypt_value(seed)

    # Dedupe on read so duplicate rows from past drift don't crash this path.
    # Update the newest row + delete older siblings in a single transaction.
    rows = (
        db.query(SecureConfig)
        .filter(SecureConfig.key == "operator_seed")
        .order_by(SecureConfig.id.desc())
        .all()
    )
    if rows:
        rows[0].encrypted_value = encrypted
        rows[0].set_by = admin_email
        for stale in rows[1:]:
            db.delete(stale)
        if len(rows) > 1:
            log.warning(
                "operator_seed_dedupe_on_write",
                kept_id=rows[0].id,
                deleted=len(rows) - 1,
            )
    else:
        sc = SecureConfig(
            key="operator_seed",
            encrypted_value=encrypted,
            set_by=admin_email,
            description="Banano operator wallet seed",
        )
        db.add(sc)

    # Audit log
    record_admin_audit(
        db,
        AdminAuditPayload(
            action="set_operator_seed",
            actor_email=admin_email,
            target_type="secure_config",
            target_id="operator_seed",
            summary="Operator seed updated",
        ),
    )

    db.commit()
    log.info("operator_seed_set", admin=admin_email)

    return JSONResponse({"success": True, "message": "Operator seed saved securely"})


@router.get("/config/operator-seed/status")
def admin_get_operator_seed_status(
    _: None = Depends(_require_admin),
    db: Session = Depends(_get_db),  # noqa: B008
) -> JSONResponse:
    """Check if operator seed is configured and derive the address."""
    existing = (
        db.query(SecureConfig)
        .filter(SecureConfig.key == "operator_seed")
        .order_by(SecureConfig.id.desc())
        .first()
    )
    if existing:
        # Verify it's decryptable and derive address
        decrypted = decrypt_value(existing.encrypted_value)
        derived_address = None
        if decrypted:
            derived_address = seed_to_address(decrypted)
        return JSONResponse(
            {
                "configured": decrypted is not None,
                "address": derived_address,
                "set_by": existing.set_by,
                "updated_at": existing.updated_at.isoformat() if existing.updated_at else None,
            }
        )
    return JSONResponse({"configured": False, "address": None, "set_by": None, "updated_at": None})


@router.post("/donations/rebuild")
def admin_rebuild_donations(  # noqa: PLR0915 - end-to-end pipeline kept inline
    request: Request,
    force: bool = Body(False, embed=True),
    dry_run: bool = Body(False, embed=True),
    _: None = Depends(_require_admin),
    db: Session = Depends(_get_db),  # noqa: B008
) -> JSONResponse:
    """Rebuild donation_ledger by reading the operator's chain history.

    Pulls every `receive` block from Banano RPC `account_history`, groups
    by sender, and inserts one `DonationLedger` row per receive block with
    `source="rebuild"`. Real `sender_address` and timestamps are preserved.

    Modes:
      * dry_run=true (default false): scan only, report counts + total.
      * force=false (default): refuse if any `rebuild`-source rows exist.
      * force=true: wipe existing `rebuild`-source rows + replay clean.

    Returns the top-15 donor table + new milestone tier. The next accrual
    cycle picks up the boosted multiplier automatically via
    get_current_milestone() in src/jobs/accrual.py.
    """
    import os
    from collections import defaultdict
    from decimal import Decimal as _Dec

    import httpx

    from src.lib.crypto import decrypt_value
    from src.models.models import DonationLedger, SecureConfig
    from src.services.banano_client import seed_to_address
    from src.services.domain.donation_service import (
        get_current_milestone,
        get_next_milestone,
        get_total_donated,
    )

    token = request.cookies.get("p2s_admin")
    admin_email = verify_admin_session(token, session_secret()) if token else "unknown"

    # Resolve operator address: env var first, then derive from stored seed.
    operator_account = os.getenv("P2S_OPERATOR_ACCOUNT", "") or None
    if not operator_account:
        seed_row = (
            db.query(SecureConfig)
            .filter(SecureConfig.key == "operator_seed")
            .order_by(SecureConfig.id.desc())
            .first()
        )
        if seed_row:
            decrypted = decrypt_value(seed_row.encrypted_value)
            if decrypted:
                operator_account = seed_to_address(decrypted)
    if not operator_account:
        return JSONResponse(
            {"status": "error", "detail": "operator_account not resolvable"},
            status_code=400,
        )

    # Existing rebuild rows guard
    existing_rebuild_count = (
        db.query(DonationLedger).filter(DonationLedger.source == "rebuild").count()
    )
    if existing_rebuild_count > 0 and not force and not dry_run:
        return JSONResponse(
            {
                "status": "already_rebuilt",
                "existing_count": existing_rebuild_count,
                "detail": "Call again with force=true to wipe + replay.",
            },
            status_code=409,
        )

    # Pull full history from configured Banano RPC.
    app_state = getattr(request.app, "state", None)
    cfg_obj = getattr(app_state, "config", None)
    integrations = getattr(cfg_obj, "integrations", None)
    rpc_url = (
        getattr(integrations, "node_rpc", None)
        or os.getenv("BANANO_NODE_RPC")
        or "https://kaliumapi.appditto.com/api"
    )
    try:
        r = httpx.post(
            rpc_url,
            json={"action": "account_history", "account": operator_account, "count": 10000},
            timeout=30.0,
        )
        history = r.json().get("history", []) or []
    except Exception as exc:
        return JSONResponse(
            {"status": "error", "detail": f"RPC fetch failed: {exc!s}"},
            status_code=502,
        )

    receives = [h for h in history if h.get("type") == "receive"]
    sends = [h for h in history if h.get("type") == "send"]
    total_recv_ban = sum(float(h.get("amount_decimal", 0) or 0) for h in receives)
    total_send_ban = sum(float(h.get("amount_decimal", 0) or 0) for h in sends)

    # Aggregate by sender for the leaderboard response.
    by_sender: dict[str, list[float]] = defaultdict(lambda: [0.0, 0])
    for h in receives:
        addr = h.get("account", "")
        amt = float(h.get("amount_decimal", 0) or 0)
        by_sender[addr][0] += amt
        by_sender[addr][1] += 1
    top_donors = [
        {
            "sender_address": addr,
            "amount_ban": round(amt, 4),
            "block_count": int(cnt),
        }
        for addr, (amt, cnt) in sorted(by_sender.items(), key=lambda kv: -kv[1][0])[:15]
    ]

    if dry_run:
        return JSONResponse(
            {
                "status": "dry_run",
                "operator_account": operator_account,
                "blocks_scanned": len(history),
                "receive_blocks": len(receives),
                "send_blocks": len(sends),
                "total_received_ban": round(total_recv_ban, 4),
                "total_sent_ban": round(total_send_ban, 4),
                "distinct_senders": len(by_sender),
                "top_donors": top_donors,
            }
        )

    # Wipe + replay
    if existing_rebuild_count > 0 and force:
        db.query(DonationLedger).filter(DonationLedger.source == "rebuild").delete()
        db.flush()
    inserted = 0
    for h in receives:
        amt_dec = _Dec(str(h.get("amount_decimal", "0") or "0"))
        if amt_dec <= 0:
            continue
        entry = DonationLedger(
            amount_ban=amt_dec,
            blocks_received=1,
            source="rebuild",
            note=f"hash:{h.get('hash', '?')[:16]} h:{h.get('height', '?')}",
            sender_address=h.get("account") or None,
        )
        db.add(entry)
        inserted += 1
    record_admin_audit(
        db,
        AdminAuditPayload(
            action="rebuild_donations",
            actor_email=admin_email,
            target_type="donation_ledger",
            target_id="all",
            summary=f"Rebuilt {inserted} rows; total {total_recv_ban:.2f} BAN",
            detail=f"operator={operator_account[:30]}... force={force}",
        ),
    )
    db.commit()

    total = get_total_donated(db)
    cur = get_current_milestone(total)
    nxt = get_next_milestone(total)
    log.info(
        "admin_rebuild_donations",
        admin=admin_email,
        operator=operator_account,
        inserted=inserted,
        total_ban=str(total),
        milestone=cur.name,
    )
    return JSONResponse(
        {
            "status": "rebuilt",
            "operator_account": operator_account,
            "inserted": inserted,
            "total_donated_ban": float(total),
            "distinct_senders": len(by_sender),
            "top_donors": top_donors,
            "current_milestone": {
                "name": cur.name,
                "emoji": cur.emoji,
                "threshold_ban": cur.threshold,
                "payout_multiplier": cur.payout_multiplier,
                "description": cur.description,
            },
            "next_milestone": (
                {
                    "name": nxt.name,
                    "emoji": nxt.emoji,
                    "threshold_ban": nxt.threshold,
                    "payout_multiplier": nxt.payout_multiplier,
                    "ban_remaining": nxt.threshold - float(total),
                }
                if nxt
                else None
            ),
        }
    )


@router.post("/db/dedupe")
def admin_dedupe_db(
    _: None = Depends(_require_admin),
    db: Session = Depends(_get_db),  # noqa: B008
) -> JSONResponse:
    """Cleanup helper: collapse duplicate rows on tables whose UNIQUE
    indexes drifted because of the 2026-06-27 alembic migration replay.

    Affected (per the duplicate-column warnings in lease-logs):
      * payouts.(user_id, idempotency_key)     — keep newest 'sent', else newest
      * reward_accruals.(user_id, epoch_minute) — keep newest

    Safe to call any time — no-op when there are no dupes.
    """
    from sqlalchemy import func

    from src.models.models import Payout, RewardAccrual

    summary: dict[str, int] = {"payouts_removed": 0, "accruals_removed": 0}

    # Payouts: find (user_id, idempotency_key) groups with count > 1
    payout_dupes = (
        db.query(
            Payout.user_id,
            Payout.idempotency_key,
            func.count(Payout.id).label("n"),
        )
        .filter(Payout.idempotency_key.isnot(None))
        .group_by(Payout.user_id, Payout.idempotency_key)
        .having(func.count(Payout.id) > 1)
        .all()
    )
    for uid, idem, _n in payout_dupes:
        rows = (
            db.query(Payout)
            .filter(Payout.user_id == uid, Payout.idempotency_key == idem)
            .order_by((Payout.status == "sent").desc(), Payout.id.desc())
            .all()
        )
        for stale in rows[1:]:
            db.delete(stale)
            summary["payouts_removed"] += 1

    # Reward accruals: same shape
    accrual_dupes = (
        db.query(
            RewardAccrual.user_id,
            RewardAccrual.epoch_minute,
            func.count(RewardAccrual.id).label("n"),
        )
        .group_by(RewardAccrual.user_id, RewardAccrual.epoch_minute)
        .having(func.count(RewardAccrual.id) > 1)
        .all()
    )
    for uid, epoch_min, _n in accrual_dupes:
        a_rows: list[RewardAccrual] = (
            db.query(RewardAccrual)
            .filter(
                RewardAccrual.user_id == uid,
                RewardAccrual.epoch_minute == epoch_min,
            )
            .order_by(RewardAccrual.id.desc())
            .all()
        )
        for a_stale in a_rows[1:]:
            db.delete(a_stale)
            summary["accruals_removed"] += 1

    db.commit()
    log.warning("admin_db_dedupe", **summary)
    return JSONResponse({"deduped": True, **summary})


@router.post("/config/operator-seed/dedupe")
def admin_dedupe_operator_seed(
    _: None = Depends(_require_admin),
    db: Session = Depends(_get_db),  # noqa: B008
) -> JSONResponse:
    """Cleanup helper: collapse duplicate operator_seed rows.

    Keeps the highest-id row (most recently inserted) and deletes the
    rest. Safe to call any time — no-op when no dupes exist.

    This is a recovery tool for when an out-of-sync alembic_version
    let two inserts happen before the UNIQUE index was added.
    """
    rows = (
        db.query(SecureConfig)
        .filter(SecureConfig.key == "operator_seed")
        .order_by(SecureConfig.id.desc())
        .all()
    )
    if len(rows) <= 1:
        return JSONResponse({"deduped": False, "kept": len(rows), "removed": 0})
    kept_id = rows[0].id
    removed = 0
    for stale in rows[1:]:
        db.delete(stale)
        removed += 1
    db.commit()
    log.warning("operator_seed_dedupe_admin", kept_id=kept_id, removed=removed)
    return JSONResponse({"deduped": True, "kept": kept_id, "removed": removed})


@router.get("/scheduler/status")
def admin_scheduler_status(
    _: None = Depends(_require_admin),
) -> JSONResponse:
    """Read the scheduler heartbeat file to report if the background process is alive."""
    hb_path = Path(os.getenv("P2S_HEARTBEAT_FILE", "/tmp/scheduler_heartbeat.json"))
    if not hb_path.exists():
        return JSONResponse({"alive": False, "detail": "no heartbeat file"})
    try:
        data = json.loads(hb_path.read_text())
        age = _time.time() - data.get("ts", 0)
        interval = int(os.getenv("P2S_INTERVAL_SECONDS", "1200"))
        alive = age < interval * 2  # allow up to 2x the interval before declaring dead
        return JSONResponse(
            {
                "alive": alive,
                "last_heartbeat_ago_sec": round(age, 1),
                "status": data.get("status"),
                "pid": data.get("pid"),
                "error": data.get("error"),
            }
        )
    except Exception as exc:
        return JSONResponse({"alive": False, "detail": str(exc)})


@router.get("/logs/recent")
def admin_logs_recent(
    tail: int = Query(500, ge=1, le=5000),
    _: None = Depends(_require_admin),
) -> JSONResponse:
    """Return the last `tail` log lines from the in-process ring buffer.

    Snapshot-only — for live tail use ``/admin/logs/tail`` (SSE).
    """
    from src.lib.log_buffer import get_ring

    lines = get_ring().snapshot(tail=tail)
    return JSONResponse({"count": len(lines), "lines": lines})


@router.get("/logs/tail")
async def admin_logs_tail(
    tail: int = Query(200, ge=0, le=5000),
    _: None = Depends(_require_admin),
) -> StreamingResponse:
    """Server-Sent Events stream: replay last `tail` lines, then live-tail.

    Browser usage:
        const es = new EventSource('/admin/logs/tail?tail=200', {withCredentials: true});
        es.onmessage = (e) => appendLogLine(e.data);
    """
    from src.lib.log_buffer import stream

    async def _gen() -> Generator[bytes, None, None]:  # type: ignore[misc]
        async for line in stream(tail=tail):
            # SSE: each event is `data: <line>\n\n`. Newlines inside the
            # JSON line aren't an issue because structlog's JSONRenderer
            # produces single-line output.
            yield f"data: {line}\n\n".encode()

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # disable nginx buffering on Akash ingress
            "Connection": "keep-alive",
        },
    )


@router.post("/scheduler/trigger")
def admin_trigger_scheduler(
    request: Request,
    _: None = Depends(_require_admin),
    db: Session = Depends(_get_db),  # noqa: B008
) -> JSONResponse:
    """Run one accrual+settlement cycle synchronously (admin only, works in production)."""
    from src.jobs.__main__ import _build_scheduler_components, _run_once

    try:
        cfg, fortnite, accrual_cfg = _build_scheduler_components()
        _run_once(db, cfg, fortnite, accrual_cfg)
        db.commit()
        return JSONResponse({"status": "ok", "detail": "Scheduler cycle completed"})
    except Exception as exc:
        log.error("admin_scheduler_trigger_error", error=str(exc))
        return JSONResponse({"status": "error", "detail": str(exc)}, status_code=500)


@router.post("/scheduler/settle")
def admin_trigger_settlement(
    request: Request,
    _: None = Depends(_require_admin),
    db: Session = Depends(_get_db),  # noqa: B008
) -> JSONResponse:
    """Run settlement only — pay out unsettled accruals (admin only)."""
    from src.jobs.__main__ import _build_scheduler_components
    from src.jobs.settlement import run_settlement

    try:
        cfg, _fortnite, _accrual_cfg = _build_scheduler_components()
        counters = run_settlement(db, cfg)
        db.commit()
        return JSONResponse(
            {
                "status": "ok",
                "candidates": counters["candidates"],
                "payouts": counters["payouts"],
                "accruals_settled": counters["accruals_settled"],
            }
        )
    except Exception as exc:
        log.error("admin_settlement_trigger_error", error=str(exc))
        return JSONResponse({"status": "error", "detail": str(exc)}, status_code=500)


@router.get("/scheduler/config")
def admin_get_scheduler_config(
    _: None = Depends(_require_admin),
) -> JSONResponse:
    """Return current scheduler interval overrides."""
    from src.jobs.__main__ import SCHEDULER_CONFIG_PATH

    default_interval = int(os.getenv("P2S_INTERVAL_SECONDS", "1200"))
    result: dict[str, object] = {
        "accrual_interval_seconds": default_interval,
        "settlement_interval_seconds": default_interval,
    }
    if SCHEDULER_CONFIG_PATH.exists():
        try:
            data = json.loads(SCHEDULER_CONFIG_PATH.read_text())
            if "accrual_interval_seconds" in data:
                result["accrual_interval_seconds"] = int(data["accrual_interval_seconds"])
            if "settlement_interval_seconds" in data:
                result["settlement_interval_seconds"] = int(data["settlement_interval_seconds"])
        except Exception:
            pass
    return JSONResponse(result)


@router.post("/scheduler/config")
def admin_set_scheduler_config(
    request: Request,
    accrual_interval_seconds: int | None = Body(None),
    settlement_interval_seconds: int | None = Body(None),
    _: None = Depends(_require_admin),
    db: Session = Depends(_get_db),  # noqa: B008
) -> JSONResponse:
    """Update scheduler intervals on the fly. Min 30 seconds."""
    from src.jobs.__main__ import SCHEDULER_CONFIG_PATH

    # Read existing overrides
    current: dict[str, int] = {}
    if SCHEDULER_CONFIG_PATH.exists():
        try:
            current = json.loads(SCHEDULER_CONFIG_PATH.read_text())
        except Exception:
            pass

    default_interval = int(os.getenv("P2S_INTERVAL_SECONDS", "1200"))
    if accrual_interval_seconds is not None:
        current["accrual_interval_seconds"] = max(30, accrual_interval_seconds)
    if settlement_interval_seconds is not None:
        current["settlement_interval_seconds"] = max(30, settlement_interval_seconds)

    SCHEDULER_CONFIG_PATH.write_text(json.dumps(current))

    token = request.cookies.get("p2s_admin")
    admin_email = verify_admin_session(token, session_secret()) if token else "unknown"
    record_admin_audit(
        db,
        AdminAuditPayload(
            action="update_scheduler_config",
            actor_email=admin_email,
            target_type="scheduler",
            target_id="intervals",
            summary=f"accrual={current.get('accrual_interval_seconds', default_interval)}s, "
            f"settlement={current.get('settlement_interval_seconds', default_interval)}s",
        ),
    )
    db.commit()
    log.info("scheduler_config_updated", **current)

    return JSONResponse(
        {
            "status": "ok",
            "accrual_interval_seconds": current.get("accrual_interval_seconds", default_interval),
            "settlement_interval_seconds": current.get(
                "settlement_interval_seconds", default_interval
            ),
        }
    )


@router.get("/payout/config")
def admin_get_payout_config(
    _: None = Depends(_require_admin),
) -> JSONResponse:
    """Return current payout configuration (overrides merged with defaults)."""
    from src.jobs.__main__ import SCHEDULER_CONFIG_PATH
    from src.lib.config import get_config

    payout_cfg = get_config().payout
    ban_per_kill = payout_cfg.payout_amount_ban_per_kill if payout_cfg else 0
    daily_kill_cap = payout_cfg.daily_payout_cap if payout_cfg else 0
    weekly_kill_cap = payout_cfg.weekly_payout_cap if payout_cfg else 0

    has_overrides = False
    if SCHEDULER_CONFIG_PATH.exists():
        try:
            ovr = json.loads(SCHEDULER_CONFIG_PATH.read_text()).get("payout", {})
            if "ban_per_kill" in ovr:
                ban_per_kill = float(ovr["ban_per_kill"])
                has_overrides = True
            if "daily_kill_cap" in ovr:
                daily_kill_cap = int(ovr["daily_kill_cap"])
                has_overrides = True
            if "weekly_kill_cap" in ovr:
                weekly_kill_cap = int(ovr["weekly_kill_cap"])
                has_overrides = True
        except Exception:
            pass

    return JSONResponse(
        {
            "ban_per_kill": float(ban_per_kill),
            "daily_kill_cap": daily_kill_cap,
            "weekly_kill_cap": weekly_kill_cap,
            "has_overrides": has_overrides,
        }
    )


@router.post("/payout/config")
def admin_set_payout_config(
    request: Request,
    ban_per_kill: float | None = Body(None),
    daily_kill_cap: int | None = Body(None),
    weekly_kill_cap: int | None = Body(None),
    _: None = Depends(_require_admin),
    db: Session = Depends(_get_db),  # noqa: B008
) -> JSONResponse:
    """Update payout configuration on the fly."""
    from src.jobs.__main__ import SCHEDULER_CONFIG_PATH

    # Validate
    if ban_per_kill is not None and ban_per_kill <= 0:
        raise HTTPException(400, "ban_per_kill must be positive")
    if daily_kill_cap is not None and daily_kill_cap < 0:
        raise HTTPException(400, "daily_kill_cap must be non-negative")
    if weekly_kill_cap is not None and weekly_kill_cap < 0:
        raise HTTPException(400, "weekly_kill_cap must be non-negative")

    # Read existing config file
    current: dict[str, object] = {}
    if SCHEDULER_CONFIG_PATH.exists():
        try:
            current = json.loads(SCHEDULER_CONFIG_PATH.read_text())
        except Exception:
            pass

    payout: dict[str, object] = {}
    raw_payout = current.get("payout")
    if isinstance(raw_payout, dict):
        payout = raw_payout
    if ban_per_kill is not None:
        payout["ban_per_kill"] = ban_per_kill
    if daily_kill_cap is not None:
        payout["daily_kill_cap"] = daily_kill_cap
    if weekly_kill_cap is not None:
        payout["weekly_kill_cap"] = weekly_kill_cap
    current["payout"] = payout
    SCHEDULER_CONFIG_PATH.write_text(json.dumps(current))

    # Audit
    token = request.cookies.get("p2s_admin")
    admin_email = verify_admin_session(token, session_secret()) if token else "unknown"
    record_admin_audit(
        db,
        AdminAuditPayload(
            action="update_payout_config",
            actor_email=admin_email,
            target_type="payout",
            target_id="config",
            summary=f"ban_per_kill={payout.get('ban_per_kill')}, "
            f"daily_kill_cap={payout.get('daily_kill_cap')}, "
            f"weekly_kill_cap={payout.get('weekly_kill_cap')}",
        ),
    )
    db.commit()
    log.info("payout_config_updated", **payout)

    return JSONResponse({"status": "ok", **payout})
