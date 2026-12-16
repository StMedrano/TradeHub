import json
from decimal import Decimal
from datetime import datetime
from zoneinfo import ZoneInfo
from uuid import uuid4
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.schemas import ApprovalAction, CandidatePromotionRequest, PauseAck, RiskCheckRequest, SimulationCloseRequest
from app.config import RiskCapitalMode, settings
from app.db import SessionLocal
from app.identity import audit_actor
from app.domain.models import AccountRiskSnapshot, RiskPolicy, StrategyType, TradeIntent
from app.persistence.models import AuditEvent, MarketScanRun, SimulationPosition, TradeProposal, TradeProposalDetail, UnderlyingPause
from app.risk.manager import RiskManager
from app.risk.state import portfolio_risk_state_service, simulation_risk_state_service
from app.robinhood.client import RobinhoodTradingMCP
from app.robinhood.read_service import RobinhoodSnapshot, account_read_service
from app.robinhood.market_data import robinhood_market_data
from app.robinhood.normalize import payload_shape, redacted_text_fingerprint
from app.robinhood.schema_args import build_arguments
from app.strategy.candidates import phase_one_candidate_engine

router = APIRouter(prefix="/api")
risk_manager = RiskManager()
robinhood = RobinhoodTradingMCP()

def db_session():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def _watchlist_symbols(raw: str | None) -> list[str]:
    source = raw if raw is not None else settings.strategy_watchlist
    values: list[str] = []
    seen: set[str] = set()

    for part in source.split(","):
        symbol = part.strip().upper()
        if not symbol:
            continue
        if len(symbol) > 12 or not all(ch.isalnum() or ch in {".", "-"} for ch in symbol):
            raise HTTPException(400, f"Invalid symbol in watchlist: {symbol}")
        if symbol not in seen:
            seen.add(symbol)
            values.append(symbol)

    if not values:
        raise HTTPException(
            400,
            "No symbols supplied. Pass ?symbols=AAPL,MSFT or configure STRATEGY_WATCHLIST.",
        )
    if len(values) > settings.strategy_watchlist_max_symbols:
        raise HTTPException(
            400,
            f"Too many symbols. Maximum per scan is {settings.strategy_watchlist_max_symbols}.",
        )
    return values


def _using_simulation() -> bool:
    return settings.risk_capital_mode == RiskCapitalMode.SIMULATION


def _effective_risk_state(db: Session):
    if _using_simulation():
        return simulation_risk_state_service.build(
            db,
            capital=Decimal(str(settings.simulation_capital)),
        )
    return portfolio_risk_state_service.build(
        db,
        account_read_service().snapshot,
    )


def _strategy_account_snapshot(
    risk_snapshot: AccountRiskSnapshot | None,
) -> RobinhoodSnapshot:
    if not _using_simulation():
        return account_read_service().snapshot

    reserved = (
        risk_snapshot.open_position_max_loss
        if risk_snapshot is not None
        else Decimal("0")
    )
    capital = Decimal(str(settings.simulation_capital))
    available = max(capital - reserved, Decimal("0"))

    return RobinhoodSnapshot(
        connection_state="connected",
        equity=float(capital),
        buying_power=float(available),
        cash=float(available),
        realized_pnl_today=0.0,
        realized_pnl_authoritative=True,
        equity_positions=[],
        option_positions=[],
        open_equity_positions=0,
        open_option_positions=0,
        open_orders=0,
    )


def _risk_mode_label() -> str:
    return settings.risk_capital_mode.value


def _require_simulation_mode() -> None:
    if not _using_simulation():
        raise HTTPException(
            409,
            "Simulation lifecycle endpoints require RISK_CAPITAL_MODE=simulation.",
        )


def _account_csp_capacity(
    risk_snapshot: AccountRiskSnapshot,
    buying_power: float | None,
    policy: RiskPolicy,
) -> dict[str, object]:
    equity = max(risk_snapshot.equity, Decimal("0"))
    trade_limit = equity * policy.max_trade_loss_pct
    portfolio_limit = equity * policy.max_portfolio_loss_pct
    remaining_portfolio = max(
        portfolio_limit - risk_snapshot.open_position_max_loss,
        Decimal("0"),
    )
    bp_limit = (
        Decimal(str(buying_power))
        if buying_power is not None
        else None
    )

    limits: list[tuple[str, Decimal]] = [
        ("per_trade_risk", trade_limit),
        ("remaining_portfolio_risk", remaining_portfolio),
    ]
    if bp_limit is not None:
        limits.append(("buying_power", max(bp_limit, Decimal("0"))))

    binding_name, binding_limit = min(limits, key=lambda item: item[1])
    approximate_max_strike = binding_limit / Decimal("100")

    return {
        "account_equity": str(equity),
        "synchronized_buying_power": (
            str(bp_limit) if bp_limit is not None else None
        ),
        "per_trade_loss_limit": str(trade_limit),
        "portfolio_loss_limit": str(portfolio_limit),
        "open_position_max_loss": str(risk_snapshot.open_position_max_loss),
        "remaining_portfolio_loss_capacity": str(remaining_portfolio),
        "binding_constraint": binding_name,
        "max_csp_collateral": str(binding_limit),
        "approximate_max_csp_strike_before_premium": str(
            approximate_max_strike.quantize(Decimal("0.01"))
        ),
        "contracts_assumed": 1,
        "multiplier_assumed": 100,
        "note": (
            "Approximate max strike is a screening ceiling only. Actual CSP "
            "collateral is reduced by premium received and every candidate still "
            "must pass the full TradeHub risk evaluation."
        ),
    }


def current_policy() -> RiskPolicy:
    return RiskPolicy(
        max_trade_loss_pct=Decimal(str(settings.max_trade_loss_pct)),
        max_portfolio_loss_pct=Decimal(str(settings.max_portfolio_loss_pct)),
        daily_loss_breaker_pct=Decimal(str(settings.daily_loss_breaker_pct)),
        max_concurrent_positions=settings.max_concurrent_positions,
        phase=settings.phase,
        require_approval=settings.require_approval,
    )

@router.get("/health")
def health():
    return {
        "status": "ok",
        "trading_mode": settings.trading_mode,
        "risk_capital_mode": settings.risk_capital_mode,
        "simulation_capital": settings.simulation_capital if _using_simulation() else None,
        "simulation_execution_prohibited": _using_simulation(),
        "phase": settings.phase,
        "robinhood_mcp_enabled": settings.robinhood_mcp_enabled,
        "robinhood_spreads_enabled": settings.robinhood_spreads_enabled,
        "robinhood_only": True,
    }

@router.get("/approvals")
def approvals(db: Session = Depends(db_session)):
    rows = db.scalars(
        select(TradeProposal)
        .where(TradeProposal.status == "pending_approval")
        .order_by(TradeProposal.created_at.desc())
    ).all()
    return [
        {
            "id": x.id,
            "underlying": x.underlying,
            "strategy": x.strategy,
            "contracts": x.contracts,
            "known_max_loss": x.known_max_loss,
            "risk_capital_mode": (
                RiskCapitalMode.SIMULATION.value
                if x.id.startswith("sim-")
                else RiskCapitalMode.LIVE_ACCOUNT.value
            ),
            "execution_enabled": False,
            "created_at": x.created_at,
        }
        for x in rows
    ]

@router.post("/risk/check")
def risk_check(body: RiskCheckRequest, db: Session = Depends(db_session)):
    if (
        body.strategy in {
            StrategyType.BULL_PUT_SPREAD,
            StrategyType.BEAR_CALL_SPREAD,
            StrategyType.IRON_CONDOR,
            StrategyType.DEBIT_SPREAD,
        }
        and not settings.robinhood_spreads_enabled
    ):
        raise HTTPException(
            409,
            "Spread strategies are disabled for this Robinhood account.",
        )

    intent = TradeIntent(
        strategy=body.strategy,
        underlying=body.underlying.upper(),
        contracts=body.contracts,
        known_max_loss=body.known_max_loss,
        shares_held=body.shares_held,
        has_short_call=body.has_short_call,
        has_short_put=body.has_short_put,
        is_defined_risk=body.is_defined_risk,
        id=(f"sim-{uuid4()}" if _using_simulation() else str(uuid4())),
    )
    if _using_simulation():
        simulated_state = simulation_risk_state_service.build(
            db,
            capital=Decimal(str(settings.simulation_capital)),
        )
        if not simulated_state.authoritative or simulated_state.snapshot is None:
            raise HTTPException(
                409,
                {
                    "message": "Simulation risk state is not available.",
                    "reasons": list(simulated_state.reasons),
                },
            )
        account = simulated_state.snapshot
    else:
        account = AccountRiskSnapshot(
            equity=body.account_equity,
            open_position_max_loss=body.open_position_max_loss,
            realized_pnl_today=body.realized_pnl_today,
            concurrent_positions=body.concurrent_positions,
            paused_underlyings=frozenset(x.upper() for x in body.paused_underlyings),
        )
    result = risk_manager.evaluate(intent, account, current_policy())
    status = "pending_approval" if result.approved else "rejected"

    db.add(
        TradeProposal(
            id=intent.id,
            underlying=intent.underlying,
            strategy=intent.strategy.value,
            contracts=intent.contracts,
            known_max_loss=float(intent.known_max_loss),
            status=status,
            risk_reasons="\n".join(result.reasons),
        )
    )
    db.add(
        AuditEvent(
            event_type="risk_decision",
            severity="info" if result.approved else "warning",
            underlying=intent.underlying,
            message=f"Risk decision: {'PASS' if result.approved else 'REJECT'}",
            payload_json=json.dumps(
                {
                    "proposal_id": intent.id,
                    "risk_capital_mode": _risk_mode_label(),
                    "reasons": result.reasons,
                    "trade_max_loss": str(result.trade_max_loss),
                    "trade_limit": str(result.trade_limit),
                    "projected_portfolio_max_loss": str(result.projected_portfolio_max_loss),
                    "portfolio_limit": str(result.portfolio_limit),
                    "realized_loss_today": str(result.realized_loss_today),
                    "daily_loss_limit": str(result.daily_loss_limit),
                }
            ),
        )
    )
    db.commit()

    return {
        "proposal_id": intent.id,
        "approved_by_risk": result.approved,
        "status": status,
        "reasons": result.reasons,
        "risk_capital_mode": _risk_mode_label(),
        "execution_enabled": False,
    }

@router.post("/approvals/{proposal_id}/approve")
def approve(proposal_id: str, action: ApprovalAction, db: Session = Depends(db_session)):
    p = db.get(TradeProposal, proposal_id, with_for_update=True)
    if not p:
        raise HTTPException(404, "Proposal not found.")
    if p.status != "pending_approval":
        raise HTTPException(409, f"Proposal is already {p.status}.")
    p.status = "approved"
    p.approved_by = audit_actor(action.actor)
    p.approval_note = action.note
    db.add(
        AuditEvent(
            event_type="manual_approval",
            underlying=p.underlying,
            message=f"Proposal {p.id} approved by {audit_actor(action.actor)}.",
            payload_json=json.dumps({"note": action.note}),
        )
    )
    db.commit()
    return {
        "status": "approved",
        "proposal_id": p.id,
        "risk_capital_mode": (
            RiskCapitalMode.SIMULATION.value
            if p.id.startswith("sim-")
            else RiskCapitalMode.LIVE_ACCOUNT.value
        ),
        "execution_enabled": False,
    }

@router.post("/approvals/{proposal_id}/reject")
def reject(proposal_id: str, action: ApprovalAction, db: Session = Depends(db_session)):
    p = db.get(TradeProposal, proposal_id, with_for_update=True)
    if not p:
        raise HTTPException(404, "Proposal not found.")
    if p.status != "pending_approval":
        raise HTTPException(409, f"Proposal is already {p.status}.")
    p.status = "rejected"
    p.approved_by = audit_actor(action.actor)
    p.approval_note = action.note
    db.add(
        AuditEvent(
            event_type="manual_rejection",
            severity="warning",
            underlying=p.underlying,
            message=f"Proposal {p.id} rejected by {audit_actor(action.actor)}.",
            payload_json=json.dumps({"note": action.note}),
        )
    )
    db.commit()
    return {"status": "rejected", "proposal_id": p.id}

@router.get("/pauses")
def pauses(db: Session = Depends(db_session)):
    rows = db.scalars(
        select(UnderlyingPause).where(UnderlyingPause.acknowledged.is_(False))
    ).all()
    return [
        {"symbol": x.symbol, "reason": x.reason, "created_at": x.created_at}
        for x in rows
    ]

@router.post("/pauses/{symbol}/acknowledge")
def acknowledge_pause(symbol: str, body: PauseAck, db: Session = Depends(db_session)):
    p = db.scalar(select(UnderlyingPause).where(UnderlyingPause.symbol == symbol.upper()))
    if not p:
        raise HTTPException(404, "Pause not found.")
    p.acknowledged = True
    p.acknowledged_by = audit_actor(body.actor)
    db.add(
        AuditEvent(
            event_type="underlying_pause_acknowledged",
            underlying=symbol.upper(),
            message=f"{symbol.upper()} pause acknowledged by {audit_actor(body.actor)}.",
        )
    )
    db.commit()
    return {"status": "acknowledged", "symbol": symbol.upper()}

@router.get("/robinhood/tools")
async def robinhood_tools():
    if not settings.robinhood_mcp_enabled:
        return {
            "enabled": False,
            "message": "Robinhood MCP is disabled until authentication is configured.",
        }
    result = await robinhood.list_tools()
    return {"enabled": True, "result": str(result)}


@router.get("/dashboard/summary")
def dashboard_summary(db: Session = Depends(db_session)):
    pending = db.scalars(
        select(TradeProposal).where(TradeProposal.status == "pending_approval")
    ).all()
    active_pauses = db.scalars(
        select(UnderlyingPause).where(UnderlyingPause.acknowledged.is_(False))
    ).all()
    latest_market_scan = db.scalar(
        select(MarketScanRun).order_by(MarketScanRun.created_at.desc())
    )

    snapshot = account_read_service().snapshot
    risk_state = _effective_risk_state(db)
    authoritative_open_risk = (
        float(risk_state.snapshot.open_position_max_loss)
        if risk_state.authoritative and risk_state.snapshot is not None
        else None
    )
    authoritative_risk_equity = (
        float(risk_state.snapshot.equity)
        if risk_state.authoritative and risk_state.snapshot is not None
        else None
    )
    risk_utilization_pct = (
        authoritative_open_risk / authoritative_risk_equity * 100
        if authoritative_open_risk is not None and authoritative_risk_equity
        else None
    )

    # Brokerage values come only from the authenticated Robinhood MCP read path.
    # Unsynced fields remain null rather than being simulated.
    return {
        "equity": snapshot.equity,
        "buying_power": snapshot.buying_power,
        "cash": snapshot.cash,
        "options_value": snapshot.options_value,
        "daily_pnl": snapshot.realized_pnl_today,
        "daily_pnl_pct": (
            (snapshot.realized_pnl_today / snapshot.equity * 100)
            if snapshot.realized_pnl_today is not None and snapshot.equity
            else None
        ),
        "total_pnl": None,
        "open_risk": authoritative_open_risk,
        "risk_utilization_pct": risk_utilization_pct,
        "portfolio_risk_authoritative": risk_state.authoritative,
        "portfolio_risk_reasons": list(risk_state.reasons),
        "open_positions": snapshot.open_positions,
        "open_orders": snapshot.open_orders,
        "pending_approvals": len(pending),
        "paused_underlyings": len(active_pauses),
        "trading_mode": settings.trading_mode.value,
        "risk_capital_mode": _risk_mode_label(),
        "simulation_capital": (
            settings.simulation_capital if _using_simulation() else None
        ),
        "simulation_execution_prohibited": _using_simulation(),
        "risk_equity": authoritative_risk_equity,
        "phase": settings.phase,
        "require_approval": settings.require_approval,
        "robinhood_mcp_enabled": settings.robinhood_mcp_enabled,
        "robinhood_connection_state": snapshot.connection_state,
        "robinhood_last_sync": snapshot.last_sync,
        "robinhood_last_error": snapshot.last_error,
        "max_concurrent_positions": settings.max_concurrent_positions,
        "max_trade_loss_pct": settings.max_trade_loss_pct,
        "max_portfolio_loss_pct": settings.max_portfolio_loss_pct,
        "daily_loss_breaker_pct": settings.daily_loss_breaker_pct,
        "liquidity_max_spread_pct": settings.liquidity_max_spread_pct,
        "system_status": "healthy",
        "market_scanner_enabled": settings.market_scanner_enabled,
        "market_scan_status": (
            latest_market_scan.status if latest_market_scan is not None else "idle"
        ),
        "market_scan_run_id": (
            latest_market_scan.id if latest_market_scan is not None else None
        ),
        "market_scan_matches": (
            latest_market_scan.matches_found if latest_market_scan is not None else 0
        ),
        "market_scan_symbols_discovered": (
            latest_market_scan.symbols_discovered if latest_market_scan is not None else 0
        ),
        "market_scan_symbols_deep_scanned": (
            latest_market_scan.symbols_deep_scanned if latest_market_scan is not None else 0
        ),
    }


@router.get("/activity")
def activity(db: Session = Depends(db_session)):
    rows = db.scalars(
        select(AuditEvent).order_by(AuditEvent.created_at.desc()).limit(100)
    ).all()
    return [
        {
            "id": x.id,
            "event_type": x.event_type,
            "severity": x.severity,
            "underlying": x.underlying,
            "message": x.message,
            "created_at": x.created_at,
        }
        for x in rows
    ]



@router.get("/robinhood/status")
def robinhood_status():
    snapshot = account_read_service().snapshot
    return {
        "enabled": settings.robinhood_mcp_enabled,
        "auth_state_present": robinhood.auth_state_exists(),
        "connection_state": snapshot.connection_state,
        "last_sync": snapshot.last_sync,
        "last_error": snapshot.last_error,
        "tool_errors": snapshot.tool_errors,
        "open_equity_positions": snapshot.open_equity_positions,
        "open_option_positions": snapshot.open_option_positions,
        "open_orders": snapshot.open_orders,
        "realized_pnl_today": snapshot.realized_pnl_today,
        "realized_pnl_authoritative": snapshot.realized_pnl_authoritative,
        "realized_pnl_shape": snapshot.realized_pnl_shape,
        "realized_pnl_source": snapshot.realized_pnl_source,
        "pnl_trade_history_shape": snapshot.pnl_trade_history_shape,
    }


@router.post("/robinhood/sync")
async def robinhood_sync():
    if not settings.robinhood_mcp_enabled:
        raise HTTPException(
            409,
            "Robinhood MCP is disabled. Authenticate first and enable it in .env.",
        )
    snapshot = await account_read_service().sync_once()
    return {
        "connection_state": snapshot.connection_state,
        "last_sync": snapshot.last_sync,
        "last_error": snapshot.last_error,
        "tool_errors": snapshot.tool_errors,
    }



@router.get("/positions")
def robinhood_positions():
    snapshot = account_read_service().snapshot

    equities = [
        {
            "symbol": row.get("symbol"),
            "quantity": row.get("quantity"),
            "average_buy_price": row.get("average_buy_price"),
            "shares_available_for_sells": row.get("shares_available_for_sells"),
            "direction": row.get("type"),
        }
        for row in snapshot.equity_positions
    ]

    options = [
        {
            "symbol": row.get("chain_symbol") or row.get("symbol"),
            "option_id": row.get("option_id") or row.get("instrument_id"),
            "direction": row.get("type"),
            "quantity": row.get("quantity"),
            "average_price": row.get("average_price"),
            "expiration_date": row.get("expiration_date"),
            "trade_value_multiplier": row.get("trade_value_multiplier"),
            "opened_at": row.get("opened_at"),
        }
        for row in snapshot.option_positions
    ]

    return {
        "connection_state": snapshot.connection_state,
        "last_sync": snapshot.last_sync,
        "equities": equities,
        "options": options,
    }



@router.get("/robinhood/tool-schemas")
async def robinhood_tool_schemas():
    if not settings.robinhood_mcp_enabled:
        raise HTTPException(409, "Robinhood MCP is disabled.")
    catalog = await robinhood.tool_catalog()
    allowed = {
        name: data
        for name, data in catalog.items()
        if name.startswith("get_")
    }
    return {"tools": allowed}


@router.get("/opportunities/scan")
async def scan_option_opportunities(symbol: str):
    if not settings.robinhood_mcp_enabled:
        raise HTTPException(409, "Robinhood MCP is disabled.")
    if account_read_service().snapshot.connection_state not in {
        "connected",
        "degraded",
    }:
        raise HTTPException(
            409,
            "Robinhood read connection is not ready. Complete OAuth and sync first.",
        )

    try:
        result = await robinhood_market_data.scan_symbol(symbol)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502, f"Robinhood option scan failed: {exc}") from exc

    return {
        "symbol": result.symbol,
        "scanned_at": result.scanned_at,
        "chain_count": result.chain_count,
        "instrument_count": result.instrument_count,
        "quote_count": result.quote_count,
        "underlying_price": result.underlying_price,
        "selected_expirations": result.selected_expirations,
        "strike_search_count": result.strike_search_count,
        "contracts": result.contracts,
        "tool_errors": result.tool_errors,
        "response_shapes": result.response_shapes,
        "execution_enabled": False,
        "informational_only": True,
    }



@router.get("/opportunities/candidates")
async def phase_one_candidates(symbol: str, db: Session = Depends(db_session)):
    if not settings.robinhood_mcp_enabled:
        raise HTTPException(409, "Robinhood MCP is disabled.")

    # Risk decisions must use a fresh account/P&L snapshot, not merely the
    # background-sync cache.
    await account_read_service().sync_once()
    if account_read_service().snapshot.connection_state not in {
        "connected",
        "degraded",
    }:
        raise HTTPException(
            409,
            "Robinhood read connection is not ready. Complete OAuth and sync first.",
        )

    try:
        scan = await robinhood_market_data.scan_symbol(symbol)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            502,
            f"Robinhood strategy scan failed: {exc}",
        ) from exc

    risk_state = _effective_risk_state(db)
    strategy_snapshot = _strategy_account_snapshot(risk_state.snapshot)
    candidates = phase_one_candidate_engine.generate(
        scan,
        strategy_snapshot,
    )
    diagnostics = phase_one_candidate_engine.diagnose(
        scan,
        strategy_snapshot,
    )
    candidate_rows = []
    risk_approved_candidate_exists = False

    for candidate in candidates:
        row = candidate.as_dict()
        row["risk_preview_authoritative"] = risk_state.authoritative
        row["risk_approved"] = False
        row["risk_reasons"] = list(risk_state.reasons)
        row["risk_preview_status"] = "portfolio_risk_unavailable"

        if risk_state.authoritative and risk_state.snapshot is not None:
            row["risk_preview_status"] = "candidate_precheck"

            if candidate.strategy != "cash_secured_put":
                row["risk_reasons"] = [
                    "Covered-call promotion remains disabled until whole-position stock risk is authoritative."
                ]
                row["risk_preview_status"] = "unsupported_strategy"
            elif candidate.buying_power_sufficient is False:
                row["risk_reasons"] = list(candidate.reasons) or [
                    "Estimated cash-secured collateral exceeds available risk-capital buying power."
                ]
                row["risk_preview_status"] = "insufficient_buying_power"
            elif candidate.buying_power_sufficient is None:
                row["risk_reasons"] = [
                    "Active risk-capital buying power is unavailable."
                ]
                row["risk_preview_status"] = "buying_power_unavailable"
            elif candidate.estimated_max_loss is None:
                row["risk_reasons"] = [
                    "Candidate maximum loss is unavailable."
                ]
                row["risk_preview_status"] = "max_loss_unavailable"

        if (
            risk_state.authoritative
            and risk_state.snapshot is not None
            and candidate.strategy == "cash_secured_put"
            and candidate.buying_power_sufficient is True
            and candidate.estimated_max_loss is not None
        ):
            preview_intent = TradeIntent(
                strategy=StrategyType.CASH_SECURED_PUT,
                underlying=candidate.symbol,
                contracts=candidate.contracts,
                known_max_loss=candidate.estimated_max_loss,
                shares_held=candidate.shares_held,
                has_short_put=True,
                is_defined_risk=True,
            )
            preview = risk_manager.evaluate(
                preview_intent,
                risk_state.snapshot,
                current_policy(),
            )
            row["risk_approved"] = preview.approved
            row["risk_reasons"] = list(preview.reasons)
            row["risk_preview_status"] = (
                "approved" if preview.approved else "risk_rejected"
            )
            row["trade_limit"] = str(preview.trade_limit)
            row["portfolio_limit"] = str(preview.portfolio_limit)
            row["daily_loss_limit"] = str(preview.daily_loss_limit)
            if preview.approved:
                risk_approved_candidate_exists = True

        candidate_rows.append(row)

    affordable_candidates = sum(
        1
        for row in candidate_rows
        if row.get("buying_power_sufficient") is True
    )
    insufficient_buying_power_candidates = sum(
        1
        for row in candidate_rows
        if row.get("risk_preview_status") == "insufficient_buying_power"
    )

    return {
        "symbol": scan.symbol,
        "scanned_at": scan.scanned_at,
        "underlying_price": scan.underlying_price,
        "selected_expirations": scan.selected_expirations,
        "strike_search_count": scan.strike_search_count,
        "candidates": candidate_rows,
        "candidate_summary": {
            "generated_candidates": len(candidate_rows),
            "market_filter_passes": sum(1 for item in diagnostics if item.passed),
            "market_filter_rejections": sum(1 for item in diagnostics if not item.passed),
            "buying_power_sufficient": affordable_candidates,
            "insufficient_buying_power": insufficient_buying_power_candidates,
        },
        "diagnostics": [item.as_dict() for item in diagnostics],
        "passed_contracts": sum(1 for item in diagnostics if item.passed),
        "rejected_contracts": sum(1 for item in diagnostics if not item.passed),
        "filters": {
            "min_open_interest": settings.strategy_min_open_interest,
            "min_volume": settings.strategy_min_volume,
            "min_dte": settings.strategy_min_dte,
            "max_dte": settings.strategy_max_dte,
            "short_delta_min": settings.strategy_short_delta_min,
            "short_delta_max": settings.strategy_short_delta_max,
            "max_spread_pct": settings.liquidity_max_spread_pct * 100,
        },
        "portfolio_risk_authoritative": risk_state.authoritative,
        "risk_capital_mode": _risk_mode_label(),
        "simulation_capital": settings.simulation_capital if _using_simulation() else None,
        "risk_state_reasons": list(risk_state.reasons),
        "approval_ready": risk_state.authoritative and risk_approved_candidate_exists,
        "execution_enabled": False,
        "note": (
            "A CSP can be promoted into the dry-run approval queue."
            if risk_state.authoritative and risk_approved_candidate_exists
            else (
                "No option contracts passed the configured market-data filters."
                if not candidate_rows
                and not any(item.passed for item in diagnostics)
                else (
                    "Contracts passed market filters, but no valid CSP/covered-call candidate could be formed from the synchronized quotes/account state."
                    if not candidate_rows
                    else (
                        "No CSP candidate for this symbol currently fits the active risk-capital buying power."
                        if all(
                            row.get("risk_preview_status") == "insufficient_buying_power"
                            for row in candidate_rows
                        )
                        else "Candidates remain non-executable until all authoritative risk gates pass."
                    )
                )
            )
        ),
        "tool_errors": scan.tool_errors,
        "response_shapes": scan.response_shapes,
    }



@router.get("/opportunities/account-fit")
async def account_fit_opportunities(
    symbols: str | None = None,
    db: Session = Depends(db_session),
):
    """Read-only watchlist scan for CSPs that fit synchronized account risk."""
    if not settings.robinhood_mcp_enabled:
        raise HTTPException(409, "Robinhood MCP is disabled.")

    requested_symbols = _watchlist_symbols(symbols)

    # One authoritative refresh for the complete watchlist pass. Scans remain
    # read-only and execution stays disabled.
    await account_read_service().sync_once()
    if account_read_service().snapshot.connection_state not in {
        "connected",
        "degraded",
    }:
        raise HTTPException(
            409,
            "Robinhood read connection is not ready. Complete OAuth and sync first.",
        )

    risk_state = _effective_risk_state(db)
    if not risk_state.authoritative or risk_state.snapshot is None:
        raise HTTPException(
            409,
            {
                "message": "Authoritative portfolio risk state is not available.",
                "reasons": list(risk_state.reasons),
            },
        )

    policy = current_policy()
    strategy_snapshot = _strategy_account_snapshot(risk_state.snapshot)
    capacity = _account_csp_capacity(
        risk_state.snapshot,
        strategy_snapshot.buying_power,
        policy,
    )
    matches: list[dict[str, object]] = []
    near_misses: list[dict[str, object]] = []
    scanned: list[dict[str, object]] = []

    for symbol in requested_symbols:
        try:
            scan = await robinhood_market_data.scan_symbol(symbol)
        except Exception as exc:
            scanned.append(
                {
                    "symbol": symbol,
                    "status": "scan_error",
                    "error": str(exc),
                }
            )
            continue

        candidates = phase_one_candidate_engine.generate(
            scan,
            strategy_snapshot,
        )

        generated_csps = 0
        buying_power_fit = 0
        risk_passes = 0
        rejection_reasons: dict[str, int] = {}

        for candidate in candidates:
            if candidate.strategy != "cash_secured_put":
                continue

            generated_csps += 1
            if candidate.buying_power_sufficient is not True:
                reason = (
                    candidate.reasons[0]
                    if candidate.reasons
                    else "Buying power is insufficient or unavailable."
                )
                rejection_reasons[reason] = rejection_reasons.get(reason, 0) + 1
                near_miss = candidate.as_dict()
                near_miss.update(
                    {
                        "risk_approved": False,
                        "rejection_stage": "buying_power",
                        "risk_reasons": [reason],
                        "execution_enabled": False,
                        "mechanical_only": True,
                    }
                )
                near_misses.append(near_miss)
                continue

            buying_power_fit += 1
            if candidate.estimated_max_loss is None:
                reason = "Candidate maximum loss is unavailable."
                rejection_reasons[reason] = rejection_reasons.get(reason, 0) + 1
                near_miss = candidate.as_dict()
                near_miss.update(
                    {
                        "risk_approved": False,
                        "rejection_stage": "max_loss",
                        "risk_reasons": [reason],
                        "execution_enabled": False,
                        "mechanical_only": True,
                    }
                )
                near_misses.append(near_miss)
                continue

            intent = TradeIntent(
                strategy=StrategyType.CASH_SECURED_PUT,
                underlying=candidate.symbol,
                contracts=candidate.contracts,
                known_max_loss=candidate.estimated_max_loss,
                shares_held=candidate.shares_held,
                has_short_put=True,
                is_defined_risk=True,
            )
            preview = risk_manager.evaluate(
                intent,
                risk_state.snapshot,
                policy,
            )

            if not preview.approved:
                for reason in preview.reasons:
                    rejection_reasons[reason] = rejection_reasons.get(reason, 0) + 1
                near_miss = candidate.as_dict()
                required_equity = (
                    candidate.estimated_max_loss / policy.max_trade_loss_pct
                    if candidate.estimated_max_loss is not None
                    and policy.max_trade_loss_pct > 0
                    else None
                )
                near_miss.update(
                    {
                        "risk_approved": False,
                        "rejection_stage": "risk_manager",
                        "risk_reasons": list(preview.reasons),
                        "trade_limit": str(preview.trade_limit),
                        "portfolio_limit": str(preview.portfolio_limit),
                        "daily_loss_limit": str(preview.daily_loss_limit),
                        "minimum_equity_for_trade_limit": (
                            str(required_equity)
                            if required_equity is not None
                            else None
                        ),
                        "execution_enabled": False,
                        "mechanical_only": True,
                    }
                )
                near_misses.append(near_miss)
                continue

            risk_passes += 1
            row = candidate.as_dict()
            row.update(
                {
                    "risk_approved": True,
                    "risk_reasons": [],
                    "trade_limit": str(preview.trade_limit),
                    "portfolio_limit": str(preview.portfolio_limit),
                    "daily_loss_limit": str(preview.daily_loss_limit),
                    "execution_enabled": False,
                    "mechanical_only": True,
                }
            )
            matches.append(row)

        scanned.append(
            {
                "symbol": symbol,
                "status": "scanned",
                "market_filter_passes": sum(
                    1
                    for item in phase_one_candidate_engine.diagnose(
                        scan,
                        strategy_snapshot,
                    )
                    if item.passed
                ),
                "generated_csps": generated_csps,
                "buying_power_fit": buying_power_fit,
                "risk_passes": risk_passes,
                "rejection_reasons": rejection_reasons,
                "tool_errors": scan.tool_errors,
            }
        )

    matches.sort(
        key=lambda row: (
            -float(row.get("score") or 0),
            str(row.get("symbol") or ""),
            str(row.get("expiration_date") or ""),
        )
    )
    near_misses.sort(
        key=lambda row: (
            float(row.get("estimated_max_loss") or "999999999"),
            -float(row.get("score") or 0),
            str(row.get("symbol") or ""),
        )
    )

    return {
        "symbols": requested_symbols,
        "portfolio_risk_authoritative": risk_state.authoritative,
        "risk_capital_mode": _risk_mode_label(),
        "simulation_capital": settings.simulation_capital if _using_simulation() else None,
        "account_capacity": capacity,
        "mechanical_matches": matches,
        "match_count": len(matches),
        "near_misses": near_misses[:10],
        "near_miss_count": len(near_misses),
        "scan_summary": scanned,
        "execution_enabled": False,
        "trading_mode": settings.trading_mode.value,
        "note": (
            "These are mechanical CSP matches that fit the active risk-capital mode "
            "and current TradeHub risk rules. They are not investment recommendations."
        ),
    }


@router.post("/opportunities/promote")
async def promote_phase_one_candidate(
    body: CandidatePromotionRequest,
    db: Session = Depends(db_session),
):
    """Re-scan and promote one CSP candidate through authoritative server-side risk.

    Covered-call promotion remains disabled until whole-position stock cost-basis
    semantics are implemented. This endpoint never calls a Robinhood write tool.
    """
    if not settings.robinhood_mcp_enabled:
        raise HTTPException(409, "Robinhood MCP is disabled.")

    # Refresh authoritative account state immediately before any promotion
    # risk decision. This endpoint still never calls a Robinhood write tool.
    await account_read_service().sync_once()

    symbol = body.symbol.strip().upper()
    risk_mode = _risk_mode_label()
    candidate_key = f"{risk_mode}:{symbol}:{body.option_id}"

    existing = db.scalar(
        select(TradeProposalDetail).where(
            TradeProposalDetail.candidate_key == candidate_key
        )
    )
    if existing:
        raise HTTPException(
            409,
            "This Robinhood option candidate has already been promoted.",
        )

    risk_state = _effective_risk_state(db)
    if not risk_state.authoritative or risk_state.snapshot is None:
        raise HTTPException(
            409,
            {
                "message": "Authoritative portfolio risk state is not available.",
                "reasons": list(risk_state.reasons),
            },
        )

    try:
        scan = await robinhood_market_data.scan_symbol(symbol)
        strategy_snapshot = _strategy_account_snapshot(risk_state.snapshot)
        candidates = phase_one_candidate_engine.generate(
            scan,
            strategy_snapshot,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            502,
            f"Robinhood candidate refresh failed: {exc}",
        ) from exc

    candidate = next(
        (item for item in candidates if item.option_id == body.option_id),
        None,
    )
    if candidate is None:
        raise HTTPException(
            409,
            "Candidate no longer passes the current market-data filters.",
        )

    if candidate.strategy != "cash_secured_put":
        raise HTTPException(
            409,
            "Covered-call promotion is held until whole-position stock risk is authoritative.",
        )

    if candidate.buying_power_sufficient is not True:
        raise HTTPException(
            409,
            "Active risk-capital buying power is insufficient or unavailable.",
        )

    if candidate.estimated_max_loss is None:
        raise HTTPException(409, "Candidate max loss is unavailable.")

    intent = TradeIntent(
        strategy=StrategyType.CASH_SECURED_PUT,
        underlying=symbol,
        contracts=candidate.contracts,
        known_max_loss=candidate.estimated_max_loss,
        shares_held=candidate.shares_held,
        has_short_put=True,
        is_defined_risk=True,
        id=(f"sim-{uuid4()}" if _using_simulation() else str(uuid4())),
    )
    result = risk_manager.evaluate(
        intent,
        risk_state.snapshot,
        current_policy(),
    )
    status = "pending_approval" if result.approved else "rejected"

    db.add(
        TradeProposal(
            id=intent.id,
            underlying=intent.underlying,
            strategy=intent.strategy.value,
            contracts=intent.contracts,
            known_max_loss=float(intent.known_max_loss),
            status=status,
            risk_reasons="\n".join(result.reasons),
        )
    )
    db.add(
        TradeProposalDetail(
            proposal_id=intent.id,
            candidate_key=candidate_key,
            option_id=body.option_id,
            candidate_json=json.dumps(
                {
                    **candidate.as_dict(),
                    "risk_capital_mode": risk_mode,
                    "simulation_capital": (
                        settings.simulation_capital if _using_simulation() else None
                    ),
                    "execution_enabled": False,
                }
            ),
        )
    )
    db.add(
        AuditEvent(
            event_type="candidate_promoted",
            severity="info" if result.approved else "warning",
            underlying=symbol,
            message=(
                f"CSP candidate {body.option_id} promoted: "
                f"{'PASS' if result.approved else 'REJECT'}"
            ),
            payload_json=json.dumps(
                {
                    "proposal_id": intent.id,
                    "risk_capital_mode": risk_mode,
                    "candidate": candidate.as_dict(),
                    "risk_reasons": list(result.reasons),
                    "trade_limit": str(result.trade_limit),
                    "portfolio_limit": str(result.portfolio_limit),
                    "daily_loss_limit": str(result.daily_loss_limit),
                }
            ),
        )
    )
    db.commit()

    return {
        "proposal_id": intent.id,
        "status": status,
        "approved_by_risk": result.approved,
        "risk_reasons": list(result.reasons),
        "execution_enabled": False,
        "trading_mode": settings.trading_mode.value,
        "risk_capital_mode": risk_mode,
        "simulation": _using_simulation(),
    }



@router.get("/simulation/positions")
def simulation_positions(db: Session = Depends(db_session)):
    _require_simulation_mode()

    rows = db.scalars(
        select(SimulationPosition)
        .order_by(SimulationPosition.opened_at.desc())
    ).all()
    fillable = db.scalars(
        select(TradeProposal)
        .join(TradeProposalDetail, TradeProposalDetail.proposal_id == TradeProposal.id)
        .where(TradeProposal.status == "approved", TradeProposal.id.startswith("sim-"))
        .order_by(TradeProposal.created_at.desc())
    ).all()
    risk_state = simulation_risk_state_service.build(
        db,
        capital=Decimal(str(settings.simulation_capital)),
    )

    return {
        "risk_capital_mode": RiskCapitalMode.SIMULATION.value,
        "simulation_capital": settings.simulation_capital,
        "execution_enabled": False,
        "risk_authoritative": risk_state.authoritative,
        "risk_state_reasons": list(risk_state.reasons),
        "open_position_max_loss": (
            str(risk_state.snapshot.open_position_max_loss)
            if risk_state.snapshot is not None
            else None
        ),
        "realized_pnl_today": (
            str(risk_state.snapshot.realized_pnl_today)
            if risk_state.snapshot is not None
            else None
        ),
        "fillable": [
            {"id": row.id, "underlying": row.underlying,
             "strategy": row.strategy, "contracts": row.contracts}
            for row in fillable
        ],
        "positions": [
            {
                "id": row.id,
                "proposal_id": row.proposal_id,
                "underlying": row.underlying,
                "strategy": row.strategy,
                "option_id": row.option_id,
                "contracts": row.contracts,
                "strike_price": str(row.strike_price),
                "expiration_date": row.expiration_date,
                "entry_credit": str(row.entry_credit),
                "known_max_loss": str(row.known_max_loss),
                "status": row.status,
                "exit_debit": (
                    str(row.exit_debit) if row.exit_debit is not None else None
                ),
                "realized_pnl": (
                    str(row.realized_pnl)
                    if row.realized_pnl is not None
                    else None
                ),
                "opened_at": row.opened_at,
                "closed_at": row.closed_at,
            }
            for row in rows
        ],
    }


@router.post("/simulation/proposals/{proposal_id}/fill")
def simulate_fill(
    proposal_id: str,
    action: ApprovalAction,
    db: Session = Depends(db_session),
):
    _require_simulation_mode()

    proposal = db.get(TradeProposal, proposal_id, with_for_update=True)
    if proposal is None:
        raise HTTPException(404, "Proposal not found.")
    if not proposal.id.startswith("sim-"):
        raise HTTPException(409, "Only simulation proposals can be simulated.")
    if proposal.status != "approved":
        raise HTTPException(
            409,
            f"Simulation proposal must be approved before fill; current status is {proposal.status}.",
        )

    existing_position = db.scalar(
        select(SimulationPosition).where(
            SimulationPosition.proposal_id == proposal.id
        )
    )
    if existing_position is not None:
        raise HTTPException(
            409,
            "This simulation proposal already has a persisted position.",
        )

    detail = db.get(TradeProposalDetail, proposal.id)
    if detail is None:
        raise HTTPException(409, "Simulation proposal detail is missing.")

    try:
        candidate = json.loads(detail.candidate_json)
        strike_price = Decimal(str(candidate["strike_price"]))
        expiration_date = str(candidate["expiration_date"])
        entry_credit = Decimal(str(candidate["estimated_credit"]))
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(
            409,
            "Simulation candidate data is incomplete or invalid.",
        ) from exc

    current_state = simulation_risk_state_service.build(
        db,
        capital=Decimal(str(settings.simulation_capital)),
    )
    if not current_state.authoritative or current_state.snapshot is None:
        raise HTTPException(
            409,
            {
                "message": "Simulation risk state is not authoritative.",
                "reasons": list(current_state.reasons),
            },
        )

    reserved_loss = Decimal(str(proposal.known_max_loss))
    base_snapshot = AccountRiskSnapshot(
        equity=current_state.snapshot.equity,
        open_position_max_loss=max(
            current_state.snapshot.open_position_max_loss - reserved_loss,
            Decimal("0"),
        ),
        realized_pnl_today=current_state.snapshot.realized_pnl_today,
        concurrent_positions=max(
            current_state.snapshot.concurrent_positions - 1,
            0,
        ),
        paused_underlyings=current_state.snapshot.paused_underlyings,
    )
    intent = TradeIntent(
        strategy=StrategyType(proposal.strategy),
        underlying=proposal.underlying,
        contracts=proposal.contracts,
        known_max_loss=reserved_loss,
        has_short_put=(proposal.strategy == StrategyType.CASH_SECURED_PUT.value),
        is_defined_risk=True,
        id=proposal.id,
    )
    decision = risk_manager.evaluate(
        intent,
        base_snapshot,
        current_policy(),
    )
    if not decision.approved:
        raise HTTPException(
            409,
            {
                "message": "Simulation fill no longer passes current risk rules.",
                "reasons": list(decision.reasons),
            },
        )

    position = SimulationPosition(
        id=f"simpos-{uuid4()}",
        proposal_id=proposal.id,
        underlying=proposal.underlying,
        strategy=proposal.strategy,
        option_id=detail.option_id,
        contracts=proposal.contracts,
        strike_price=strike_price,
        expiration_date=expiration_date,
        entry_credit=entry_credit,
        known_max_loss=reserved_loss,
        status="open",
    )
    proposal.status = "filled"
    db.add(position)
    db.add(
        AuditEvent(
            event_type="simulation_fill",
            severity="info",
            underlying=proposal.underlying,
            message=f"Simulation proposal {proposal.id} filled in virtual ledger.",
            payload_json=json.dumps(
                {
                    "proposal_id": proposal.id,
                    "position_id": position.id,
                    "actor": audit_actor(action.actor),
                    "note": action.note,
                    "entry_credit": str(entry_credit),
                    "known_max_loss": str(reserved_loss),
                    "execution_enabled": False,
                }
            ),
        )
    )
    db.commit()

    return {
        "status": "open",
        "position_id": position.id,
        "proposal_id": proposal.id,
        "entry_credit": str(position.entry_credit),
        "known_max_loss": str(position.known_max_loss),
        "risk_capital_mode": RiskCapitalMode.SIMULATION.value,
        "execution_enabled": False,
    }


@router.post("/simulation/positions/{position_id}/close")
def close_simulation_position(
    position_id: str,
    body: SimulationCloseRequest,
    db: Session = Depends(db_session),
):
    _require_simulation_mode()

    position = db.get(SimulationPosition, position_id, with_for_update=True)
    if position is None:
        raise HTTPException(404, "Simulation position not found.")
    if position.status != "open":
        raise HTTPException(
            409,
            f"Simulation position is already {position.status}.",
        )

    exit_debit = Decimal(str(body.exit_debit))
    realized_pnl = Decimal(str(position.entry_credit)) - exit_debit

    position.exit_debit = exit_debit
    position.realized_pnl = realized_pnl
    position.status = "closed"
    position.closed_at = datetime.now(ZoneInfo("UTC"))

    proposal = db.get(TradeProposal, position.proposal_id)
    if proposal is not None:
        proposal.status = "dry_run_logged"

    db.add(
        AuditEvent(
            event_type="simulation_close",
            severity="info" if realized_pnl >= 0 else "warning",
            underlying=position.underlying,
            message=f"Simulation position {position.id} closed in virtual ledger.",
            payload_json=json.dumps(
                {
                    "proposal_id": position.proposal_id,
                    "position_id": position.id,
                    "actor": audit_actor(body.actor),
                    "note": body.note,
                    "entry_credit": str(position.entry_credit),
                    "exit_debit": str(exit_debit),
                    "realized_pnl": str(realized_pnl),
                    "execution_enabled": False,
                }
            ),
        )
    )
    db.commit()

    return {
        "status": "closed",
        "position_id": position.id,
        "proposal_id": position.proposal_id,
        "entry_credit": str(position.entry_credit),
        "exit_debit": str(position.exit_debit),
        "realized_pnl": str(position.realized_pnl),
        "risk_capital_mode": RiskCapitalMode.SIMULATION.value,
        "execution_enabled": False,
    }


@router.get("/robinhood/pnl-diagnostics")
async def robinhood_pnl_diagnostics():
    """Safe diagnostics for Robinhood P&L tools.

    Returns schemas and response shapes only. It does not expose account numbers
    or raw trade/P&L payload values.
    """
    if not settings.robinhood_mcp_enabled:
        raise HTTPException(409, "Robinhood MCP is disabled.")

    account_number = account_read_service().snapshot.agentic_account_number
    if not account_number:
        await account_read_service().sync_once()
        account_number = account_read_service().snapshot.agentic_account_number

    today = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    if not account_number:
        return {
            "market_date": today,
            "account_number_present": False,
            "connection_state": account_read_service().snapshot.connection_state,
            "sync_errors": account_read_service().snapshot.tool_errors,
            "detail": "Agentic account number could not be synchronized.",
            "tools": {},
        }

    catalog = await robinhood.tool_catalog()
    result: dict[str, object] = {
        "market_date": today,
        "account_number_present": True,
        "tools": {},
    }

    for tool_name in ("get_realized_pnl", "get_pnl_trade_history"):
        tool = catalog.get(tool_name)
        if not tool:
            result["tools"][tool_name] = {
                "advertised": False,
            }
            continue

        schema = tool.get("input_schema") or {}
        if tool_name == "get_realized_pnl":
            context = {
                "account_number": account_number,
                "start_date": today,
                "end_date": today,
            }
        else:
            context = {
                "account_number": account_number,
                "span": "week",
                "limit": 500,
            }

        try:
            args = build_arguments(schema, context)
        except Exception as exc:
            result["tools"][tool_name] = {
                "advertised": True,
                "schema": schema,
                "argument_build_error": str(exc),
            }
            continue

        safe_args = {
            key: {
                "type": type(value).__name__,
                "value": (
                    "<redacted>"
                    if "account" in key.lower()
                    else value
                ),
            }
            for key, value in args.items()
        }

        try:
            payload = await robinhood.call(tool_name, args)
            tool_result = {
                "advertised": True,
                "schema": schema,
                "arguments": safe_args,
                "response_shape": payload_shape(payload),
                "response_fingerprint": redacted_text_fingerprint(payload),
            }

            if tool_name == "get_realized_pnl":
                from app.robinhood.read_service import _parse_realized_pnl
                parsed, authoritative = _parse_realized_pnl(payload)
                tool_result["parsed_value"] = parsed
                tool_result["parser_authoritative"] = authoritative
            else:
                from app.robinhood.read_service import _parse_trade_history_daily_pnl
                scope_fields = {
                    "start_date", "from_date", "start", "since", "after", "date",
                    "end_date", "to_date", "end", "until", "before",
                }
                scoped_to_day = any(key in args for key in scope_fields)
                parsed, authoritative = _parse_trade_history_daily_pnl(
                    payload,
                    scoped_to_day=scoped_to_day,
                )
                tool_result["scoped_to_day"] = scoped_to_day
                tool_result["parsed_value"] = parsed
                tool_result["parser_authoritative"] = authoritative

            result["tools"][tool_name] = tool_result
        except Exception as exc:
            result["tools"][tool_name] = {
                "advertised": True,
                "schema": schema,
                "arguments": safe_args,
                "error": str(exc),
            }

    return result
