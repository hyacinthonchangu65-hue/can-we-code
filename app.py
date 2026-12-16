import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, RLock
from typing import Any

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, model_validator

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
DATABASE = Path(os.getenv("DASHBOARD_DB", BASE_DIR / "dashboard.sqlite3"))
SESSION_SECRET = os.getenv("SESSION_SECRET") or secrets.token_urlsafe(48)
SESSION_TTL = 60 * 60 * 12
OKX_FLAG = os.getenv("OKX_FLAG", "1").strip()
if OKX_FLAG not in {"0", "1"}:
    raise RuntimeError("OKX_FLAG must be '1' (demo) or '0' (live).")
MODE = "DEMO" if OKX_FLAG == "1" else "LIVE"
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("trading_dashboard")

DEFAULT_SETTINGS: dict[str, Any] = {
    "strategy": {
        "inst_id": "BTC-USDT",
        "short_period": 9,
        "long_period": 21,
        "timeframe": "1m",
        "trade_size_usdt": 25.0,
    },
    "risk": {
        "max_position_usdt": 100.0,
        "daily_loss_limit_usdt": 25.0,
        "stop_loss_pct": 2.0,
    },
}
ALLOWED_TIMEFRAMES = {"1m", "5m", "15m", "1H", "4H", "1D"}


class Store:
    def __init__(self, path: Path):
        self.path = path
        self.lock = RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS settings "
                "(name TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS events "
                "(id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, "
                "kind TEXT NOT NULL, message TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS orders "
                "(id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, inst_id TEXT NOT NULL, "
                "side TEXT NOT NULL, size TEXT NOT NULL, state TEXT NOT NULL, "
                "order_id TEXT, detail TEXT)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS bot_state "
                "(name TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            for name, value in DEFAULT_SETTINGS.items():
                db.execute(
                    "INSERT OR IGNORE INTO settings(name, value) VALUES (?, ?)",
                    (name, json.dumps(value)),
                )

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def settings(self) -> dict[str, Any]:
        with self.lock, self.connect() as db:
            values = {row["name"]: json.loads(row["value"]) for row in db.execute("SELECT * FROM settings")}
        return {key: values.get(key, value) for key, value in DEFAULT_SETTINGS.items()}

    def save_setting(self, name: str, value: dict[str, Any]) -> None:
        with self.lock, self.connect() as db:
            db.execute(
                "INSERT INTO settings(name, value) VALUES (?, ?) "
                "ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                (name, json.dumps(value)),
            )

    def state(self, name: str, default: str = "") -> str:
        with self.lock, self.connect() as db:
            row = db.execute("SELECT value FROM bot_state WHERE name=?", (name,)).fetchone()
        return row["value"] if row else default

    def save_state(self, name: str, value: str) -> None:
        with self.lock, self.connect() as db:
            db.execute(
                "INSERT INTO bot_state(name, value) VALUES (?, ?) "
                "ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                (name, value),
            )

    def event(self, kind: str, message: str) -> None:
        with self.lock, self.connect() as db:
            db.execute(
                "INSERT INTO events(created_at, kind, message) VALUES (?, ?, ?)",
                (utc_now(), kind, message[:500]),
            )

    def order(self, *, inst_id: str, side: str, size: str, state: str,
              order_id: str | None = None, detail: str = "") -> None:
        with self.lock, self.connect() as db:
            db.execute(
                "INSERT INTO orders(created_at, inst_id, side, size, state, order_id, detail) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (utc_now(), inst_id, side, size, state, order_id, detail[:500]),
            )

    def history(self, limit: int = 100) -> dict[str, list[dict[str, Any]]]:
        with self.lock, self.connect() as db:
            orders = [dict(row) for row in db.execute(
                "SELECT * FROM orders ORDER BY id DESC LIMIT ?", (limit,)
            )]
            events = [dict(row) for row in db.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)
            )]
        return {"orders": orders, "events": events}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def signed_session(timestamp: str) -> str:
    signature = hmac.new(SESSION_SECRET.encode(), timestamp.encode(), hashlib.sha256).hexdigest()
    return f"{timestamp}.{signature}"


def valid_session(value: str | None) -> bool:
    if not value:
        return False
    try:
        timestamp, signature = value.split(".", 1)
        issued = int(timestamp)
    except (ValueError, TypeError):
        return False
    if issued > int(time.time()) or time.time() - issued > SESSION_TTL:
        return False
    expected = hmac.new(SESSION_SECRET.encode(), timestamp.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature, expected)


class OKXGateway:
    def __init__(self):
        self.api_key = os.getenv("OKX_API_KEY", "")
        self.secret_key = os.getenv("OKX_SECRET_KEY", "")
        self.passphrase = os.getenv("OKX_PASSPHRASE", "")
        self._market = None
        self._account = None
        self._trade = None

    @property
    def credentials_configured(self) -> bool:
        return bool(self.api_key and self.secret_key and self.passphrase)

    def _market_api(self):
        if self._market is None:
            from okx import MarketData
            self._market = MarketData.MarketAPI(flag=OKX_FLAG)
        return self._market

    def _private_apis(self):
        if not self.credentials_configured:
            raise RuntimeError("OKX API credentials are not configured on the backend.")
        if self._account is None or self._trade is None:
            from okx import Account, Trade
            self._account = Account.AccountAPI(
                self.api_key, self.secret_key, self.passphrase, False, OKX_FLAG
            )
            self._trade = Trade.TradeAPI(
                self.api_key, self.secret_key, self.passphrase, False, OKX_FLAG
            )
        return self._account, self._trade

    def _safe_error(self, error: Exception) -> str:
        message = str(error)
        for secret in (self.api_key, self.secret_key, self.passphrase):
            if secret:
                message = message.replace(secret, "[redacted]")
        return message[:300] or error.__class__.__name__

    @staticmethod
    def _checked(response: Any, operation: str) -> dict[str, Any]:
        if not isinstance(response, dict) or str(response.get("code")) != "0":
            message = response.get("msg", "Unexpected response") if isinstance(response, dict) else "Invalid response"
            raise RuntimeError(f"OKX {operation} failed: {message}")
        return response

    def candles(self, inst_id: str, timeframe: str, limit: int = 100) -> list[list[str]]:
        response = self._checked(
            self._market_api().get_candlesticks(instId=inst_id, bar=timeframe, limit=str(limit)),
            "candles",
        )
        return response.get("data", [])

    def ticker(self, inst_id: str) -> dict[str, Any]:
        response = self._checked(self._market_api().get_ticker(instId=inst_id), "ticker")
        data = response.get("data", [])
        if not data:
            raise RuntimeError("OKX returned no ticker data.")
        return data[0]

    def balance(self) -> dict[str, Any]:
        account, _ = self._private_apis()
        response = self._checked(account.get_account_balance(), "account balance")
        return (response.get("data") or [{}])[0]

    def positions(self) -> list[dict[str, Any]]:
        account, _ = self._private_apis()
        response = self._checked(account.get_positions(), "positions")
        return response.get("data", [])

    def today_pnl(self) -> float:
        account, _ = self._private_apis()
        today = datetime.now(timezone.utc).date()
        start = datetime.combine(today, datetime.min.time(), timezone.utc)
        end = datetime.now(timezone.utc)
        start_ms = int(start.timestamp() * 1000)
        total = 0.0
        cursor = ""
        for _ in range(100):
            params = {
                "begin": str(start_ms),
                "end": str(int(end.timestamp() * 1000)),
                "limit": "100",
            }
            if cursor:
                params["after"] = cursor
            response = self._checked(account.get_account_bills(**params), "bill history")
            bills = response.get("data", [])
            for bill in bills:
                stamp = datetime.fromtimestamp(int(bill["ts"]) / 1000, timezone.utc).date()
                if stamp == today and bill.get("ccy") in {"USD", "USDT"}:
                    total += float(bill.get("pnl", 0) or 0)
            if len(bills) < 100:
                return total
            next_cursor = str(bills[-1].get("billId", ""))
            if not next_cursor or next_cursor == cursor:
                raise RuntimeError("OKX bill history pagination did not advance; daily P/L is unavailable.")
            cursor = next_cursor
        raise RuntimeError("OKX bill history exceeded the safety pagination limit; daily P/L is unavailable.")

    def available_base(self, base_ccy: str) -> float:
        balance = self.balance()
        details = balance.get("details", [])
        for item in details:
            if item.get("ccy") == base_ccy:
                return float(item.get("availBal", 0) or 0)
        return 0.0

    def place_market(self, inst_id: str, side: str, size: str) -> dict[str, Any]:
        _, trade = self._private_apis()
        response = self._checked(
            trade.place_order(
                instId=inst_id,
                tdMode="cash",
                side=side,
                ordType="market",
                sz=size,
                tgtCcy="quote_ccy" if side == "buy" else "base_ccy",
            ),
            "place order",
        )
        data = response.get("data", [])
        if not data or str(data[0].get("sCode")) != "0":
            detail = data[0].get("sMsg", "No order result") if data else "No order result"
            raise RuntimeError(f"OKX rejected the {side} order: {detail}")
        return data[0]

    def order_details(self, inst_id: str, order_id: str) -> dict[str, Any]:
        _, trade = self._private_apis()
        response = self._checked(
            trade.get_order(instId=inst_id, ordId=order_id), "order status",
        )
        data = response.get("data", [])
        if not data:
            raise RuntimeError("OKX returned no order status.")
        return data[0]

    def pending_orders(self, inst_type: str) -> list[dict[str, Any]]:
        _, trade = self._private_apis()
        response = self._checked(
            trade.get_order_list(instType=inst_type), "open orders",
        )
        return response.get("data", [])

    def cancel_order(self, inst_id: str, order_id: str) -> None:
        _, trade = self._private_apis()
        response = self._checked(
            trade.cancel_order(instId=inst_id, ordId=order_id), "cancel order",
        )
        data = response.get("data", [])
        if not data or str(data[0].get("sCode")) != "0":
            detail = data[0].get("sMsg", "No cancellation result") if data else "No cancellation result"
            raise RuntimeError(f"OKX rejected cancellation: {detail}")

    def close_position(self, position: dict[str, Any]) -> None:
        _, trade = self._private_apis()
        response = self._checked(
            trade.close_positions(
                instId=position["instId"],
                mgnMode=position.get("mgnMode", "cross"),
                posSide=position.get("posSide", "net"),
            ),
            "close position",
        )
        data = response.get("data", [])
        if not data or str(data[0].get("sCode")) != "0":
            detail = data[0].get("sMsg", "No close result") if data else "No close result"
            raise RuntimeError(f"OKX rejected position close: {detail}")


class StrategySettings(BaseModel):
    inst_id: str = Field(default="BTC-USDT", pattern=r"^[A-Z0-9]{2,15}-USDT$")
    short_period: int = Field(default=9, ge=2, le=200)
    long_period: int = Field(default=21, ge=3, le=200)
    timeframe: str = "1m"
    trade_size_usdt: float = Field(default=25, gt=0, le=1_000_000)

    @model_validator(mode="after")
    def validate_periods_and_timeframe(self):
        if self.long_period <= self.short_period:
            raise ValueError("Long period must be greater than short period.")
        if self.timeframe not in ALLOWED_TIMEFRAMES:
            raise ValueError("Unsupported timeframe.")
        return self


class RiskSettings(BaseModel):
    max_position_usdt: float = Field(default=100, gt=0, le=10_000_000)
    daily_loss_limit_usdt: float = Field(default=25, gt=0, le=10_000_000)
    stop_loss_pct: float = Field(default=2, gt=0, le=50)


class SettingsUpdate(BaseModel):
    strategy: StrategySettings
    risk: RiskSettings

    @model_validator(mode="after")
    def validate_trade_size(self):
        if self.strategy.trade_size_usdt > self.risk.max_position_usdt:
            raise ValueError("Trade size cannot exceed maximum position size.")
        return self


class LoginRequest(BaseModel):
    password: str


class CloseRequest(BaseModel):
    confirm: bool


store = Store(DATABASE)
gateway = OKXGateway()
bot_stop = Event()
bot_task: asyncio.Task | None = None
bot_guard = asyncio.Lock()


async def require_login(request: Request) -> None:
    if not valid_session(request.cookies.get("dashboard_session")):
        raise HTTPException(status_code=401, detail="Please log in to continue.")


def sanitized_error(error: Exception) -> str:
    return gateway._safe_error(error)


def record_error(operation: str, error: Exception) -> str:
    message = sanitized_error(error)
    logger.warning("OKX %s failed (%s)", operation, error.__class__.__name__)
    store.event("error", f"{operation}: {message}")
    return message


def position_notional(inst_id: str, positions: list[dict[str, Any]], price: float) -> float:
    total = 0.0
    for position in positions:
        if position.get("instId") != inst_id:
            continue
        try:
            notional = abs(float(position.get("notionalUsd") or 0))
            if notional == 0:
                notional = abs(float(position.get("pos") or 0) * float(position.get("markPx") or price))
            total += notional
        except (TypeError, ValueError):
            continue
    return total


async def execute_strategy_once() -> None:
    settings = store.settings()
    strategy, risk = settings["strategy"], settings["risk"]
    inst_id = strategy["inst_id"]
    candles = await asyncio.to_thread(gateway.candles, inst_id, strategy["timeframe"], max(100, strategy["long_period"] + 3))
    if len(candles) < strategy["long_period"] + 2:
        return
    # OKX sends newest candles first. Skip the still-forming candle.
    closed = list(reversed(candles))
    closed = [row for row in closed if len(row) > 8 and str(row[8]) == "1"]
    if len(closed) < strategy["long_period"] + 1:
        return
    candle_id = str(closed[-1][0])
    closes = [float(row[4]) for row in closed]
    short, long = strategy["short_period"], strategy["long_period"]
    short_now = sum(closes[-short:]) / short
    long_now = sum(closes[-long:]) / long
    short_before = sum(closes[-short-1:-1]) / short
    long_before = sum(closes[-long-1:-1]) / long

    ticker = await asyncio.to_thread(gateway.ticker, inst_id)
    price = float(ticker.get("last") or 0)
    if price <= 0:
        raise RuntimeError("OKX returned an invalid last price.")
    pnl = await asyncio.to_thread(gateway.today_pnl)
    if pnl <= -float(risk["daily_loss_limit_usdt"]):
        store.event("risk", f"Daily loss limit reached ({pnl:.2f} USDT); bot stopped.")
        bot_stop.set()
        return

    side = None
    reason = "Moving-average crossover"
    entry_price_key = f"entry_price:{inst_id}"
    position_qty_key = f"position_qty:{inst_id}"
    entry_price = float(store.state(entry_price_key, "0") or 0)
    tracked_qty = float(store.state(position_qty_key, "0") or 0)
    if tracked_qty > 0 and entry_price > 0 and price <= entry_price * (1 - risk["stop_loss_pct"] / 100):
        side = "sell"
        reason = "Stop loss triggered"
    elif store.state("last_candle") != candle_id:
        if short_before <= long_before and short_now > long_now:
            side = "buy"
        elif short_before >= long_before and short_now < long_now:
            side = "sell"
        if side is None:
            store.save_state("last_candle", candle_id)
    else:
        return
    if side is None:
        return
    if reason == "Moving-average crossover":
        store.save_state("last_candle", candle_id)

    pending = await asyncio.to_thread(gateway.pending_orders, "SPOT")
    if any(order.get("instId") == inst_id for order in pending):
        store.event("risk", f"Trade skipped: an open spot order already exists for {inst_id}.")
        return
    positions = await asyncio.to_thread(gateway.positions)
    current_notional = position_notional(inst_id, positions, price)
    if side == "buy":
        details = await asyncio.to_thread(gateway.balance)
        base_ccy = inst_id.split("-")[0]
        spot_amount = 0.0
        for item in details.get("details", []):
            if item.get("ccy") == base_ccy:
                spot_amount = float(item.get("eq", item.get("availBal", 0)) or 0)
                break
        current_notional += spot_amount * price
        order_quote_size = float(strategy["trade_size_usdt"])
        if order_quote_size > float(risk["max_position_usdt"]):
            store.event("risk", "Trade skipped: trade size exceeds maximum position size.")
            return
        if current_notional + order_quote_size > float(risk["max_position_usdt"]):
            store.event("risk", "Trade skipped: maximum position size would be exceeded.")
            return
        size = f"{order_quote_size:.8f}".rstrip("0").rstrip(".")
    else:
        available = await asyncio.to_thread(gateway.available_base, inst_id.split("-")[0])
        sell_qty = min(available, tracked_qty if tracked_qty > 0 else available)
        if reason == "Stop loss triggered":
            sell_qty = min(available, tracked_qty)
        else:
            sell_qty = min(sell_qty, float(strategy["trade_size_usdt"]) / price)
        if sell_qty <= 0:
            store.event("action", "Sell signal skipped: no available base asset.")
            return
        size = f"{sell_qty:.8f}".rstrip("0").rstrip(".")

    order_id = ""
    try:
        submitted = await asyncio.to_thread(gateway.place_market, inst_id, side, size)
        order_id = str(submitted.get("ordId", ""))
        if not order_id:
            raise RuntimeError("OKX accepted the request without returning an order ID.")
        result = await asyncio.to_thread(gateway.order_details, inst_id, order_id)
        state = str(result.get("state", "unknown"))
        fill_size = float(result.get("accFillSz", 0) or 0)
        fill_price = float(result.get("avgPx", 0) or price)
        if state == "filled" and fill_size <= 0:
            state = "filled_unverified"
        store.order(inst_id=inst_id, side=side, size=size, state=state,
                    order_id=order_id, detail=reason)
        store.event("action", f"{reason}: {side} order {state} ({inst_id}).")
        if fill_size > 0:
            if side == "buy":
                old_qty = float(store.state(position_qty_key, "0") or 0)
                old_entry = float(store.state(entry_price_key, "0") or 0)
                weighted_entry = ((old_qty * old_entry) + (fill_size * fill_price)) / (old_qty + fill_size)
                store.save_state(position_qty_key, str(old_qty + fill_size))
                store.save_state(entry_price_key, str(weighted_entry))
            else:
                remaining = max(0.0, float(store.state(position_qty_key, "0") or 0) - fill_size)
                store.save_state(position_qty_key, str(remaining))
                if remaining == 0:
                    store.save_state(entry_price_key, "0")
    except Exception as error:
        store.order(
            inst_id=inst_id, side=side, size=size,
            state="status_error" if order_id else "error",
            order_id=order_id or None, detail=sanitized_error(error),
        )
        store.event("error", f"Order failed: {sanitized_error(error)}")
        logger.warning("Order attempt failed (%s)", error.__class__.__name__)


async def bot_loop() -> None:
    store.event("action", "Bot started.")
    try:
        while not bot_stop.is_set():
            try:
                await execute_strategy_once()
            except Exception as error:
                record_error("Bot cycle", error)
            if bot_stop.is_set():
                break
            await asyncio.sleep(10)
    finally:
        store.event("action", "Bot stopped.")


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    bot_stop.set()
    if bot_task and not bot_task.done():
        bot_task.cancel()


app = FastAPI(title="OKX Trading Dashboard", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


@app.get("/")
async def index():
    return FileResponse(BASE_DIR / "static" / "index.html")


@app.get("/api/mode")
async def get_mode():
    return {"mode": MODE}


@app.post("/api/login")
async def login(body: LoginRequest, response: Response):
    expected = os.getenv("DASHBOARD_PASSWORD")
    if not expected:
        raise HTTPException(status_code=503, detail="Set DASHBOARD_PASSWORD in the backend environment first.")
    if not hmac.compare_digest(body.password.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Incorrect password.")
    response.set_cookie(
        "dashboard_session", signed_session(str(int(time.time()))),
        httponly=True, secure=False, samesite="strict", max_age=SESSION_TTL, path="/",
    )
    return {"ok": True}


@app.post("/api/logout", dependencies=[Depends(require_login)])
async def logout(response: Response):
    response.delete_cookie("dashboard_session", path="/", httponly=True, samesite="strict")
    return {"ok": True}


@app.get("/api/overview", dependencies=[Depends(require_login)])
async def overview():
    result: dict[str, Any] = {
        "mode": MODE,
        "bot_running": bool(bot_task and not bot_task.done() and not bot_stop.is_set()),
        "balance": None,
        "today_pnl": None,
        "positions": [],
        "errors": {},
        "credentials_configured": gateway.credentials_configured,
    }
    if not gateway.credentials_configured:
        result["errors"]["account"] = "Configure OKX_API_KEY, OKX_SECRET_KEY, and OKX_PASSPHRASE in the backend environment."
        return result
    for name, operation in (
        ("balance", gateway.balance),
        ("today_pnl", gateway.today_pnl),
        ("positions", gateway.positions),
    ):
        try:
            result[name] = await asyncio.to_thread(operation)
        except Exception as error:
            result["errors"][name] = record_error(name.replace("_", " "), error)
    return result


@app.get("/api/chart", dependencies=[Depends(require_login)])
async def chart(inst_id: str = "BTC-USDT", timeframe: str = "1m"):
    try:
        StrategySettings(inst_id=inst_id, timeframe=timeframe)
    except Exception as error:
        raise HTTPException(status_code=422, detail=str(error))
    try:
        candles = await asyncio.to_thread(gateway.candles, inst_id, timeframe, 100)
        return {"mode": MODE, "candles": candles, "inst_id": inst_id, "timeframe": timeframe}
    except Exception as error:
        raise HTTPException(status_code=502, detail=record_error("chart", error))


@app.get("/api/settings", dependencies=[Depends(require_login)])
async def get_settings():
    return {"mode": MODE, **store.settings()}


@app.put("/api/settings", dependencies=[Depends(require_login)])
async def put_settings(body: SettingsUpdate):
    strategy, risk = body.strategy, body.risk
    if bot_task and not bot_task.done():
        raise HTTPException(status_code=409, detail="Stop the bot before changing settings.")
    store.save_setting("strategy", strategy.model_dump())
    store.save_setting("risk", risk.model_dump())
    store.event("action", "Strategy and risk settings updated.")
    return {"mode": MODE, **store.settings()}


@app.get("/api/history", dependencies=[Depends(require_login)])
async def history():
    return {"mode": MODE, **store.history()}


@app.post("/api/bot/start", dependencies=[Depends(require_login)])
async def start_bot():
    global bot_task
    async with bot_guard:
        if bot_task and not bot_task.done():
            return {"running": True, "mode": MODE}
        if not gateway.credentials_configured:
            raise HTTPException(status_code=503, detail="Configure OKX demo API credentials before starting the bot.")
        settings = store.settings()
        if settings["strategy"]["trade_size_usdt"] > settings["risk"]["max_position_usdt"]:
            raise HTTPException(status_code=422, detail="Trade size exceeds the maximum position size.")
        bot_stop.clear()
        bot_task = asyncio.create_task(bot_loop())
    return {"running": True, "mode": MODE}


@app.post("/api/bot/stop", dependencies=[Depends(require_login)])
async def stop_bot():
    bot_stop.set()
    if bot_task and not bot_task.done():
        await bot_task
    return {"running": False, "mode": MODE}


@app.post("/api/emergency", dependencies=[Depends(require_login)])
async def emergency_stop():
    bot_stop.set()
    if bot_task and not bot_task.done():
        await bot_task
    cancelled, errors = 0, []
    for inst_type in ("SPOT", "SWAP", "MARGIN", "FUTURES", "OPTION"):
        try:
            for order in await asyncio.to_thread(gateway.pending_orders, inst_type):
                try:
                    await asyncio.to_thread(gateway.cancel_order, order["instId"], order["ordId"])
                    cancelled += 1
                except Exception as error:
                    errors.append(sanitized_error(error))
        except Exception as error:
            errors.append(record_error(f"list {inst_type} orders", error))
    store.event("action", f"Emergency stop: bot stopped; {cancelled} order(s) cancelled.")
    if errors:
        raise HTTPException(status_code=502, detail=f"Bot stopped; cancelled {cancelled} order(s). Some cancellations failed: {'; '.join(errors)}")
    return {"running": False, "cancelled": cancelled, "mode": MODE}


@app.post("/api/positions/close", dependencies=[Depends(require_login)])
async def close_positions(body: CloseRequest):
    if not body.confirm:
        raise HTTPException(status_code=400, detail="Explicit confirmation is required to close positions.")
    bot_stop.set()
    if bot_task and not bot_task.done():
        await bot_task
    try:
        positions = await asyncio.to_thread(gateway.positions)
    except Exception as error:
        raise HTTPException(status_code=502, detail=record_error("read positions", error))
    requested, errors = 0, []
    for position in positions:
        try:
            if float(position.get("pos", 0) or 0) == 0:
                continue
            await asyncio.to_thread(gateway.close_position, position)
            requested += 1
            store.event("action", f"Position close requested for {position.get('instId', 'unknown')}.")
        except Exception as error:
            errors.append(f"{position.get('instId', 'unknown')}: {sanitized_error(error)}")
    if errors:
        raise HTTPException(status_code=502, detail=f"Close requested for {requested} position(s); failures: {'; '.join(errors)}")
    return {"requested": requested, "mode": MODE}


@app.get("/health")
async def health():
    return {"ok": True}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.getenv("PORT", "8000")))
