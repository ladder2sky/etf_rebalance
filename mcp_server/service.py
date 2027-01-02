"""实盘 MCP 服务核心（规划书 §6 / §10.1–§10.5 / §12）。

职责：

- ``get_target_weights``：按日历现算 ``day_count``、重放协方差节奏（与回测同口径），
  并把结果落库 ``strategy_state``（§10.1 副作用）；
- ``get_portfolio``：经 Worker 纯读 D1 账本（§10.2）；
- ``compute_rebalance``：按实时价与账本算调仓计划（§6 口径 / §10.3），与回测**同用**
  :meth:`ErcStrategy.plan_sells` / :meth:`ErcStrategy.plan_buys`，故计划结构与回测对拍；
- ``update_positions``：标的级数量更新（含伪标的 ``CASH``，§10.4）；
- ``init_account``：首次建仓草稿（整手折算）+ 账户与 ``live_start`` 初始化（§10.5）；
- ``get_corporate_actions``：复权事件检测 + 账本持仓快照（人工核对用，§10.6 / §3.5）。

**工具永不抛异常穿透**（§12.1）：所有公开方法统一返回 §12.2 结构化结果
（``ok`` / ``status`` / ``tool`` / ``as_of`` / ``data`` / ``warnings`` / ``error``）。
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Sequence, Tuple

from data.data_manager import DataManager, load_instruments
from engine.backtest import MarketData
from engine.models import quantize_money, quantize_price, to_decimal
from live.corporate import (
    CORPORATE_ACTION_NOTE,
    build_corporate_items,
    detect_corporate_actions,
    positions_snapshot,
)
from live.realtime import CODE_RE as JQ_CODE_RE
from live.realtime import QuoteService
from strategy.covariance import is_update_day
from strategy.rebalance import PlannedOrder, target_amount
from strategy.strategy import ErcStrategy, StrategyConfig
from sync.errors import SyncError

logger = logging.getLogger("mcp.live")

# 现金伪标的（方案 A，§11）：与其一同走「改成多少」流程，但不计入 securities 列表。
CASH = "CASH"

STATUS_SUCCESS = "success"
STATUS_DEGRADED = "degraded"
STATUS_FAILED = "failed"

# 调仓模式（§10.3）：一次性全计划 / 只给卖单 / 只给买单（两步确认的第二步）。
MODE_ONE_SHOT = "one_shot"
MODE_SELLS_ONLY = "sells_only"
MODE_BUYS_ONLY = "buys_only"
MODES: Tuple[str, ...] = (MODE_ONE_SHOT, MODE_SELLS_ONLY, MODE_BUYS_ONLY)

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# ============================ 结构化返回（§12.2） ============================
def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _today() -> str:
    """本地（Asia/Shanghai）当日日期 ``YYYY-MM-DD``。"""
    return datetime.now().astimezone().strftime("%Y-%m-%d")


def _success(
    tool: str,
    data: Mapping[str, Any],
    *,
    warnings: Optional[Sequence[dict]] = None,
) -> Dict[str, Any]:
    warn = list(warnings or [])
    out: Dict[str, Any] = {
        "ok": True,
        "status": STATUS_DEGRADED if warn else STATUS_SUCCESS,
        "tool": tool,
        "as_of": _now(),
        "data": dict(data),
    }
    if warn:
        out["warnings"] = warn
    return out


def _failure(
    tool: str,
    *,
    code: str,
    category: str,
    message: str,
    retryable: bool,
    hint: str = "",
    affected: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    return {
        "ok": False,
        "status": STATUS_FAILED,
        "tool": tool,
        "as_of": _now(),
        "error": {
            "code": code,
            "category": category,
            "message": message,
            "retryable": retryable,
            "affected": list(affected or []),
            "hint": hint,
        },
    }


class ServiceError(Exception):
    """内部错误载体；由公开方法在边界处转换为 §12.2 失败结构。"""

    def __init__(
        self,
        code: str,
        category: str,
        message: str,
        *,
        retryable: bool,
        hint: str = "",
        affected: Optional[Sequence[str]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.category = category
        self.message = message
        self.retryable = retryable
        self.hint = hint
        self.affected = list(affected or [])


# ============================ 小工具（数值/格式化） ============================
def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _clean_quote(value: Any) -> Optional[float]:
    """报价清洗：非有限或非正返回 ``None``（视为取价失败）。"""
    price = _to_float(value, default=float("nan"))
    if not math.isfinite(price) or price <= 0:
        return None
    return price


def _money_str(value: Any) -> str:
    return str(quantize_money(value))


def _price_str(value: Any) -> str:
    return str(quantize_price(value))


def _ratio_str(value: Any) -> str:
    """比率字符串：4 位小数并去掉尾随零（如 ``0.0612`` / ``0.05``）。"""
    text = f"{_to_float(value):.4f}".rstrip("0").rstrip(".")
    return text or "0"


def _order_item(order: PlannedOrder) -> Dict[str, Any]:
    return {
        "code": order.code,
        "side": order.side,
        "quantity": int(order.quantity),
        "price": _price_str(order.price),
        "est_amount": _money_str(order.quantity * order.price),
    }


# ============================ 目标权重（纯计算，可与回测对拍） ============================
@dataclass(frozen=True)
class TargetWeights:
    """一次目标权重计算的结果。"""

    as_of: str
    day_count: int
    weights: Dict[str, float]
    cov_source: str
    updated: bool


def compute_target_weights(
    data_manager: DataManager,
    strategy: ErcStrategy,
    *,
    live_start: str,
    as_of: str,
    market: Optional[MarketData] = None,
) -> TargetWeights:
    """按日历重放 ``day_count`` 与协方差节奏，得到 ``as_of`` 日目标权重（§3.1 / §3.4）。

    与回测 ``run_backtest`` 的「开盘前协方差更新」逐日对齐：自 ``live_start`` 起
    （首日 ``day_count=1``）每个交易日调用一次 ``update_covariance``，仅在
    ``is_update_day`` 提供「截至**前一交易日**的 ``cov_lookback + 1`` 个前复权收盘价」，
    非更新日沿用上次权重。因此结果与回测在相同 ``day_count`` 下**数值一致**。
    """
    all_days = data_manager.trading_days()
    live_days = [d for d in all_days if live_start <= d <= as_of]
    if not live_days:
        raise ValueError(f"live_start={live_start} 与 as_of={as_of} 之间无交易日")

    codes = [strategy.config.bond, *strategy.config.nonbond]
    market = market or MarketData(data_manager, codes)
    prev_of = {day: all_days[i - 1] for i, day in enumerate(all_days) if i > 0}

    for count, day in enumerate(live_days, start=1):
        need = strategy.config.cov_mode == "dynamic" and is_update_day(count, strategy.config.cov_update_days)
        prices = (
            market.covariance_prices(
                prev_of[day], strategy.config.cov_lookback + 1, strategy.config.nonbond
            )
            if need
            else None
        )
        strategy.update_covariance(prices)

    day_count = len(live_days)
    updated = (
        strategy.config.cov_mode == "dynamic"
        and is_update_day(day_count, strategy.config.cov_update_days)
    )
    return TargetWeights(
        as_of=live_days[-1],
        day_count=day_count,
        weights=strategy.weights,
        cov_source=strategy.cov_source,
        updated=updated,
    )


# ============================ 调仓计划（纯计算，§6 口径） ============================
@dataclass(frozen=True)
class RebalancePlan:
    """一次调仓计算的纯结果（金额口径，未格式化）。"""

    triggered: bool
    max_deviation: float
    est_available_cash: float
    buy_factor: float
    sell_orders: Tuple[PlannedOrder, ...]
    buy_orders: Tuple[PlannedOrder, ...]


def build_rebalance_plan(
    strategy: ErcStrategy,
    *,
    total_value: float,
    cash: float,
    current_values: Mapping[str, float],
    current_amounts: Mapping[str, int],
    prices: Mapping[str, Optional[float]],
    mode: str = MODE_ONE_SHOT,
    commission_rate: float = 0.0,
) -> RebalancePlan:
    """按 §6.1/§6.2 生成调仓计划。

    直接调用回测同款 :meth:`ErcStrategy.plan_sells` / :meth:`ErcStrategy.plan_buys`，
    因此**计划结构与回测一致**；``one_shot`` 模式下买单基于 §6.2 的**预估可用现金**
    ``est_cash = cash + Σ(卖出手数 × 实时价 × (1 - 佣金率))``。
    未触发阈值时不产生任何指令（与回测一致）。
    """
    triggered, max_dev = strategy.should_rebalance(total_value, current_values)
    sell_orders: Tuple[PlannedOrder, ...] = ()
    buy_orders: Tuple[PlannedOrder, ...] = ()
    buy_factor = 1.0
    est_cash = cash

    if triggered and total_value > 0:
        if mode in (MODE_ONE_SHOT, MODE_SELLS_ONLY):
            sell_orders = strategy.plan_sells(
                total_value=total_value,
                current_values=current_values,
                current_amounts=current_amounts,
                prices=prices,
            )
            proceeds = sum(o.quantity * o.price * (1.0 - commission_rate) for o in sell_orders)
            est_cash = cash + proceeds
        if mode in (MODE_ONE_SHOT, MODE_BUYS_ONLY):
            buy_plan = strategy.plan_buys(
                total_value=total_value,
                current_values=current_values,
                current_amounts=current_amounts,
                prices=prices,
                available_cash=est_cash,
            )
            buy_orders = buy_plan.orders
            buy_factor = buy_plan.factor

    return RebalancePlan(
        triggered=bool(triggered),
        max_deviation=float(max_dev),
        est_available_cash=float(est_cash),
        buy_factor=float(buy_factor),
        sell_orders=sell_orders,
        buy_orders=buy_orders,
    )


# ============================ 服务 ============================
class LiveService:
    """实盘 MCP 工具的服务端实现（依赖注入 Worker 客户端与取价服务，便于测试）。"""

    def __init__(
        self,
        config,
        ledger,
        *,
        data_manager: Optional[DataManager] = None,
        instruments: Optional[Sequence] = None,
        quotes: Optional[QuoteService] = None,
    ) -> None:
        self.config = config
        self.ledger = ledger
        self.data_manager = data_manager or DataManager(config.cache_dir)
        insts = instruments if instruments is not None else load_instruments()
        self._names = {i.jq_code: i.name for i in insts}
        self.quotes = quotes or QuoteService()

    # ---------- 工具：get_target_weights（§10.1） ----------
    def get_target_weights(self, as_of: Optional[str] = None) -> Dict[str, Any]:
        tool = "get_target_weights"
        try:
            data, warnings = self._target_weights(as_of)
        except ServiceError as exc:
            return _self_failure(tool, exc)
        except Exception as exc:  # noqa: BLE001 - 兜底，绝不抛穿透（§12.1）
            logger.exception("get_target_weights 未预期异常")
            return _internal_failure(tool, exc)
        return _success(tool, data, warnings=warnings)

    def _target_weights(self, as_of: Optional[str]) -> Tuple[Dict[str, Any], List[dict]]:
        strategy = self._new_strategy()
        tw = self._replay_target_weights(as_of, strategy)

        data: Dict[str, Any] = {
            "as_of": tw.as_of,
            "weights": tw.weights,
            "bond": self.config.strategy.bond,
            "bond_weight": self.config.strategy.bond_weight,
            "cov_source": tw.cov_source,
            "updated": tw.updated,
            "day_count": tw.day_count,
        }
        return data, _cov_warnings(tw.cov_source)

    # ---------- 工具：get_portfolio（§10.2） ----------
    def get_portfolio(self) -> Dict[str, Any]:
        tool = "get_portfolio"
        try:
            data = self._portfolio()
        except ServiceError as exc:
            return _self_failure(tool, exc)
        except Exception as exc:  # noqa: BLE001
            logger.exception("get_portfolio 未预期异常")
            return _internal_failure(tool, exc)
        return _success(tool, data)

    # ---------- 工具：compute_rebalance（§10.3） ----------
    def compute_rebalance(
        self,
        quotes: Optional[Mapping[str, Any]] = None,
        mode: str = MODE_ONE_SHOT,
    ) -> Dict[str, Any]:
        tool = "compute_rebalance"
        try:
            data, warnings = self._compute_rebalance(quotes, mode)
        except ServiceError as exc:
            return _self_failure(tool, exc)
        except Exception as exc:  # noqa: BLE001
            logger.exception("compute_rebalance 未预期异常")
            return _internal_failure(tool, exc)
        return _success(tool, data, warnings=warnings)

    def _compute_rebalance(
        self, quotes: Optional[Mapping[str, Any]], mode: str
    ) -> Tuple[Dict[str, Any], List[dict]]:
        if mode not in MODES:
            raise ServiceError(
                "INVALID_ARGUMENT", "internal", f"mode 非法: {mode!r}",
                retryable=False, hint=f"mode 取值: {', '.join(MODES)}",
            )
        warnings: List[dict] = []

        portfolio = self._portfolio()
        cash = _to_float(portfolio["cash"])
        amounts = {p["code"]: int(p["quantity"]) for p in portfolio["positions"]}

        strategy = self._new_strategy()
        tw = self._replay_target_weights(None, strategy)
        warnings.extend(_cov_warnings(tw.cov_source))

        codes = [self.config.strategy.bond, *self.config.strategy.nonbond]
        prices, failed, quote_as_of = self._resolve_prices(codes, quotes)
        if failed and len(failed) == len(codes):
            raise ServiceError(
                "QUOTE_ALL_UNAVAILABLE", "quote", "全部标的实时价获取失败",
                retryable=True, hint="检查出网与行情源，或显式传入 quotes", affected=codes,
            )
        if failed:
            warnings.append({
                "code": "QUOTE_PARTIAL",
                "message": f"{', '.join(failed)} 取价失败，本次已跳过这些标的",
                "affected": list(failed),
            })

        current_amounts = {code: amounts.get(code, 0) for code in codes}
        current_values = {
            code: current_amounts[code] * prices[code]
            for code in codes
            if prices[code] is not None
        }
        total_value = cash + sum(current_values.values())

        plan = build_rebalance_plan(
            strategy,
            total_value=total_value,
            cash=cash,
            current_values=current_values,
            current_amounts=current_amounts,
            prices=prices,
            mode=mode,
            commission_rate=self.config.commission_rate,
        )

        data: Dict[str, Any] = {
            "as_of": quote_as_of or _now(),
            "cov_source": tw.cov_source,
            "weights": dict(tw.weights),
            "total_value": _money_str(total_value),
            "cash": _money_str(cash),
            "max_deviation": _ratio_str(plan.max_deviation),
            "threshold": _ratio_str(self.config.strategy.rebalance_threshold),
            "triggered": plan.triggered,
            "est_available_cash": _money_str(plan.est_available_cash),
            "buy_factor": f"{plan.buy_factor:.6f}",
            "sell_orders": [_order_item(o) for o in plan.sell_orders],
            "buy_orders": [_order_item(o) for o in plan.buy_orders],
        }
        # §12.6：当日存在复权事件（未核对）→ 附 warning，不改变任何指令。
        warnings.extend(self._corporate_warnings(_today()))
        self._write_plan(data, plan, warnings)
        return data, warnings

    # ---------- 工具：get_corporate_actions（§10.6） ----------
    def get_corporate_actions(self, ex_date: Optional[str] = None) -> Dict[str, Any]:
        tool = "get_corporate_actions"
        try:
            data, warnings = self._corporate_actions(ex_date)
        except ServiceError as exc:
            return _self_failure(tool, exc)
        except Exception as exc:  # noqa: BLE001
            logger.exception("get_corporate_actions 未预期异常")
            return _internal_failure(tool, exc)
        return _success(tool, data, warnings=warnings)

    def _corporate_actions(
        self, ex_date: Optional[str]
    ) -> Tuple[Dict[str, Any], List[dict]]:
        """检测 ``ex_date``（缺省当日）复权事件，并附账本持仓只读快照（§10.6）。

        纯读：不改动任何账本；账本不可达时 ``positions`` 置空并附 ``LEDGER_*`` warning
        （§12.6 部分成功）。
        """
        date_eff = str(ex_date or _today()).strip()
        if not _DATE_RE.match(date_eff):
            raise ServiceError(
                "INVALID_ARGUMENT", "internal", f"ex_date 非法: {ex_date!r}",
                retryable=False, hint="ex_date 为 YYYY-MM-DD，缺省为当日",
            )

        codes = [self.config.strategy.bond, *self.config.strategy.nonbond]
        actions = detect_corporate_actions(self.data_manager, codes, date_eff)

        warnings: List[dict] = []
        rows: List[dict] = []
        try:
            rows = self._ledger_positions()
        except ServiceError as exc:
            warnings.append({"code": exc.code, "message": exc.message, "affected": []})

        quantities = {
            str(r.get("code", "")): int(r.get("quantity", 0))
            for r in rows
            if str(r.get("code", "")) != CASH
        }
        data: Dict[str, Any] = {
            "as_of": date_eff,
            "items": build_corporate_items(actions, quantities),
            "positions": positions_snapshot({str(r.get("code", "")): r for r in rows}),
            "note": CORPORATE_ACTION_NOTE,
        }
        return data, warnings

    # ---------- 工具：is_trading_day（定时任务前置门） ----------
    def is_trading_day(self, date: Optional[str] = None) -> Dict[str, Any]:
        tool = "is_trading_day"
        try:
            data, warnings = self._is_trading_day(date)
        except ServiceError as exc:
            return _self_failure(tool, exc)
        except Exception as exc:  # noqa: BLE001
            logger.exception("is_trading_day 未预期异常")
            return _internal_failure(tool, exc)
        return _success(tool, data, warnings=warnings)

    def _is_trading_day(
        self, date: Optional[str]
    ) -> Tuple[Dict[str, Any], List[dict]]:
        """判定 ``date``（缺省当日）是否为交易日，并给出相邻交易日（供定时任务自我门控）。

        纯读日历缓存（不联网）。落在日历覆盖范围之外时 ``is_trading_day`` 返回 ``null``
        并附 ``CALENDAR_OUT_OF_RANGE`` warning（§12.6 部分成功），由调用方决定是否先刷新。
        """
        date_eff = str(date or _today()).strip()
        if not _DATE_RE.match(date_eff):
            raise ServiceError(
                "INVALID_ARGUMENT", "internal", f"date 非法: {date!r}",
                retryable=False, hint="date 为 YYYY-MM-DD，缺省为当日",
            )

        dm = self.data_manager
        try:
            cal = dm.calendar()
        except FileNotFoundError as exc:
            raise ServiceError(
                "CALENDAR_MISSING", "calendar", f"交易日历缓存缺失: {exc}",
                retryable=True,
                hint="在 VPS 执行 python -m data.downloader --refresh --end <日期>",
            ) from exc

        open_days = sorted(dm.trading_days())
        if not open_days:
            raise ServiceError("CALENDAR_MISSING", "calendar", "交易日历为空", retryable=True,
                               hint="刷新交易日历缓存")

        def _iso(ts: str) -> str:
            ts = str(ts)
            return f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}" if len(ts) >= 8 else ts

        cal_days = [_iso(x) for x in cal["cal_date"].astype(str).tolist()]
        cover_start, cover_end = min(cal_days), max(cal_days)

        warnings: List[dict] = []
        if date_eff < cover_start or date_eff > cover_end:
            warnings.append({
                "code": "CALENDAR_OUT_OF_RANGE",
                "message": f"{date_eff} 超出交易日历覆盖范围 {cover_start}~{cover_end}",
                "affected": [],
            })
            is_open: Optional[bool] = None
        else:
            is_open = date_eff in set(open_days)

        today = _today()
        next_day = next((d for d in open_days if d > date_eff), None)
        prev_day = next((d for d in reversed(open_days) if d < date_eff), None)

        data: Dict[str, Any] = {
            "date": date_eff,
            "is_trading_day": is_open,
            "today": today,
            "is_today_trading_day": today in set(open_days),
            "next_trading_day": next_day,
            "prev_trading_day": prev_day,
            "calendar_range": [cover_start, cover_end],
        }
        return data, warnings

    # ---------- 工具：update_positions（§10.4） ----------
    def update_positions(
        self,
        updates: Sequence[Mapping[str, Any]],
        note: Optional[str] = None,
        edit_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        tool = "update_positions"
        try:
            data = self._update_positions(updates, note, edit_id)
        except ServiceError as exc:
            return _self_failure(tool, exc)
        except Exception as exc:  # noqa: BLE001
            logger.exception("update_positions 未预期异常")
            return _internal_failure(tool, exc)
        return _success(tool, data)

    def _update_positions(
        self,
        updates: Sequence[Mapping[str, Any]],
        note: Optional[str],
        edit_id: Optional[str],
    ) -> Dict[str, Any]:
        items = _validate_updates(updates)
        try:
            resp = self.ledger.update_positions(
                run_id=self.config.run_id, updates=items, note=note, edit_id=edit_id
            )
        except SyncError as exc:
            raise self._write_error(exc, "持仓更新") from exc
        return {
            "run_id": self.config.run_id,
            "status": str(resp.get("status", "ok")),
            "applied": bool(resp.get("applied", False)),
            "edit_id": str(resp.get("edit_id", "")),
            "version": int(resp.get("version", 0) or 0),
            "before": dict(resp.get("before") or {}),
            "after": dict(resp.get("after") or {}),
        }

    # ---------- 工具：init_account（§10.5） ----------
    def init_account(
        self,
        initial_cash: Any,
        live_start: str,
        quotes: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        tool = "init_account"
        try:
            data, warnings = self._init_account(initial_cash, live_start, quotes)
        except ServiceError as exc:
            return _self_failure(tool, exc)
        except Exception as exc:  # noqa: BLE001
            logger.exception("init_account 未预期异常")
            return _internal_failure(tool, exc)
        return _success(tool, data, warnings=warnings)

    def _init_account(
        self, initial_cash: Any, live_start: str, quotes: Optional[Mapping[str, Any]]
    ) -> Tuple[Dict[str, Any], List[dict]]:
        cash = _money_or_raise(initial_cash, "initial_cash")
        if cash <= 0:
            raise ServiceError(
                "INVALID_ARGUMENT", "internal", "initial_cash 必须为正数",
                retryable=False, hint="initial_cash 为初始本金（元）",
            )
        start = str(live_start or "").strip()
        if not _DATE_RE.match(start):
            raise ServiceError(
                "INVALID_ARGUMENT", "internal", "live_start 必须为 YYYY-MM-DD",
                retryable=False, hint="live_start 为建仓日（day_count 起点）",
            )

        dm = self.data_manager
        try:
            days = dm.trading_days()
        except FileNotFoundError as exc:
            raise ServiceError(
                "CALENDAR_MISSING", "calendar", f"交易日历缓存缺失: {exc}",
                retryable=True,
                hint="在 VPS 执行 python -m data.downloader --refresh --end <今天>",
            ) from exc
        if not days:
            raise ServiceError("CALENDAR_MISSING", "calendar", "交易日历为空", retryable=True,
                               hint="刷新交易日历缓存")
        if start not in days:
            raise ServiceError(
                "INVALID_ARGUMENT", "calendar", f"live_start={start} 非交易日",
                retryable=False, hint="请选择交易日历中的交易日作为建仓日",
            )

        codes = [self.config.strategy.bond, *self.config.strategy.nonbond]
        try:
            market = MarketData(dm, codes)
        except FileNotFoundError as exc:
            raise ServiceError(
                "HISTORY_UNAVAILABLE", "history", f"历史行情缓存缺失: {exc}",
                retryable=True,
                hint="在 VPS 执行 python -m data.downloader --refresh 补齐 Tushare 历史行情",
            ) from exc

        strategy = self._new_strategy()
        tw = compute_target_weights(dm, strategy, live_start=start, as_of=start, market=market)
        weights = dict(tw.weights)

        prices, failed, _quote_as_of = self._resolve_prices(codes, quotes)
        warnings: List[dict] = _cov_warnings(tw.cov_source)
        if failed:
            warnings.append({
                "code": "QUOTE_PARTIAL",
                "message": f"{', '.join(failed)} 取价失败，建仓草稿中按 0 股计",
                "affected": list(failed),
            })

        target_total = float(cash) * self.config.strategy.invest_ratio
        lot = self.config.strategy.lot_size
        edits: List[dict] = [
            {"code": CASH, "old_quantity": "0", "new_quantity": str(cash)},
        ]
        for code in codes:
            target_value = target_total * float(weights.get(code, 0.0))
            qty = target_amount(target_value, prices.get(code), lot) or 0
            if qty > 0:
                edits.append({"code": code, "old_quantity": "0", "new_quantity": int(qty)})

        # §10.5 副作用：建账户（写入初始本金）并初始化 strategy_state.live_start。
        try:
            self.ledger.create_run(
                run_id=self.config.run_id,
                initial_cash=str(cash),
                strategy_name="erc_etf",
                start_date=start,
            )
        except SyncError as exc:
            raise self._write_error(exc, "账户初始化") from exc
        try:
            self.ledger.put_strategy_state({"run_id": self.config.run_id, "live_start": start})
        except SyncError as exc:
            raise self._state_error(exc, write=True) from exc

        data: Dict[str, Any] = {
            "run_id": self.config.run_id,
            "initial_cash": str(cash),
            "live_start": start,
            "weights": weights,
            "portfolio_edits": edits,
        }
        return data, warnings

    # ---------- 内部：账本读 ----------
    def _ledger_positions(self) -> List[dict]:
        """读 D1 持仓原始行（**含**伪标的 ``CASH``）。"""
        try:
            pos_resp = self.ledger.get_positions(self.config.run_id)
        except SyncError as exc:
            raise self._ledger_error(exc, "持仓") from exc
        return list((pos_resp or {}).get("positions") or [])

    def _portfolio(self) -> Dict[str, Any]:
        try:
            acc_resp = self.ledger.get_account(self.config.run_id)
        except SyncError as exc:
            raise self._ledger_error(exc, "账户") from exc
        account = (acc_resp or {}).get("account")
        if not isinstance(account, Mapping):
            raise ServiceError(
                "LEDGER_QUERY_FAILED",
                "ledger_read",
                f"账户不存在（run_id={self.config.run_id}）",
                retryable=False,
                hint="确认已通过 init_account 初始化实盘账户",
            )

        rows = self._ledger_positions()

        positions: List[dict] = []
        for row in rows:
            code = str(row.get("code", ""))
            if code == CASH:
                continue  # 现金以顶层 cash 呈现，不列入持仓
            positions.append({
                "code": code,
                "name": self._names.get(code, ""),
                "quantity": int(row.get("quantity", 0)),
                "sellable": int(row.get("sellable", 0)),
                "cost_price": str(row.get("cost_price", "")),
                "valuation_price": str(row.get("valuation_price", "")),
            })

        return {
            "run_id": self.config.run_id,
            "cash": str(account.get("cash", "")),
            "total_value": str(account.get("total_value", "")),
            "nav": str(account.get("nav", "")),
            "version": int(account.get("version", 0)),
            "positions": positions,
        }

    # ---------- 内部：状态读写 / 取价 ----------
    def _read_state(self) -> Dict[str, Any]:
        try:
            resp = self.ledger.get_strategy_state(self.config.run_id)
        except SyncError as exc:
            raise self._state_error(exc, write=False) from exc
        state = (resp or {}).get("strategy_state")
        return dict(state) if isinstance(state, Mapping) else {}

    def _persist_state(self, tw: TargetWeights) -> None:
        payload: Dict[str, Any] = {
            "run_id": self.config.run_id,
            "day_count": tw.day_count,
            "cov_source": tw.cov_source,
            "weights_json": json.dumps(tw.weights, ensure_ascii=False, sort_keys=True),
        }
        if tw.updated:
            payload["last_update_date"] = tw.as_of
        try:
            self.ledger.put_strategy_state(payload)
        except SyncError as exc:
            raise self._state_error(exc, write=True) from exc

    def _new_strategy(self) -> ErcStrategy:
        """构造策略实例；按 §6.3 覆盖实盘的交易过滤门（默认关闭）。"""
        cfg = self.config.strategy
        if bool(cfg.enable_trade_filter) != bool(self.config.enable_trade_filter):
            cfg = replace(cfg, enable_trade_filter=bool(self.config.enable_trade_filter))
        return ErcStrategy(cfg)

    def _replay_target_weights(self, as_of: Optional[str], strategy: ErcStrategy) -> TargetWeights:
        """读 state + 日历 + 行情，重放得到 ``as_of`` 日目标权重并落库（§10.1 副作用）。"""
        state = self._read_state()
        live_start = state.get("live_start")
        if not live_start:
            raise ServiceError(
                "LIVE_START_MISSING",
                "state",
                "strategy_state 缺少 live_start，无法确定 day_count 起点",
                retryable=False,
                hint="先调用 init_account 初始化实盘账户（写入 live_start）",
            )

        dm = self.data_manager
        try:
            days = dm.trading_days()
        except FileNotFoundError as exc:
            raise ServiceError(
                "CALENDAR_MISSING",
                "calendar",
                f"交易日历缓存缺失: {exc}",
                retryable=True,
                hint="在 VPS 执行 python -m data.downloader --refresh --end <今天>",
            ) from exc
        if not days:
            raise ServiceError("CALENDAR_MISSING", "calendar", "交易日历为空", retryable=True,
                               hint="刷新交易日历缓存")

        as_of_eff = str(as_of or days[-1])
        codes = [self.config.strategy.bond, *self.config.strategy.nonbond]
        try:
            market = MarketData(dm, codes)
        except FileNotFoundError as exc:
            raise ServiceError(
                "HISTORY_UNAVAILABLE",
                "history",
                f"历史行情缓存缺失: {exc}",
                retryable=True,
                hint="在 VPS 执行 python -m data.downloader --refresh 补齐 Tushare 历史行情",
            ) from exc

        try:
            tw = compute_target_weights(
                dm, strategy, live_start=str(live_start), as_of=as_of_eff, market=market
            )
        except ValueError as exc:
            raise ServiceError(
                "HISTORY_UNAVAILABLE",
                "history",
                str(exc),
                retryable=False,
                hint="核对 strategy_state.live_start 是否为有效交易日",
            ) from exc

        self._persist_state(tw)
        return tw

    def _resolve_prices(
        self, codes: Sequence[str], quotes: Optional[Mapping[str, Any]]
    ) -> Tuple[Dict[str, Optional[float]], List[str], Optional[str]]:
        """解析实时价：显式 ``quotes`` 优先，否则按源回退自取（§5.2）。

        返回 ``(prices, failed, quote_as_of)``；``prices`` 覆盖全部 ``codes``（缺失为 ``None``）。
        """
        codes = list(codes)
        if quotes is not None:
            provided = {str(k): v for k, v in dict(quotes).items()}
            prices = {code: _clean_quote(provided.get(code)) for code in codes}
            failed = [code for code in codes if prices[code] is None]
            return prices, failed, None

        batch = self.quotes.fetch(codes)
        prices = {code: (batch.quotes[code].price if code in batch.quotes else None) for code in codes}
        return prices, list(batch.failed), batch.as_of

    def _write_plan(self, data: Mapping[str, Any], plan: RebalancePlan, warnings: List[dict]) -> None:
        """§10.3 副作用：调仓计划留档 D1 ``rebalance_plans``（失败降级为 warning）。"""
        stamp = datetime.now().astimezone().strftime("%Y%m%dT%H%M%S%f")
        payload: Dict[str, Any] = {
            "plan_id": f"{self.config.run_id}.{stamp}",
            "run_id": self.config.run_id,
            "as_of": str(data.get("as_of", _now())),
            "triggered": bool(plan.triggered),
            "max_deviation": _ratio_str(plan.max_deviation),
            "plan_json": json.dumps(dict(data), ensure_ascii=False),
        }
        try:
            self.ledger.create_plan(payload)
        except SyncError as exc:
            err = self._write_error(exc, "调仓计划留档")
            logger.warning("调仓计划留档失败: %s", err.message)
            warnings.append({"code": err.code, "message": err.message, "affected": []})

    def _corporate_warnings(self, ex_date: str) -> List[dict]:
        """§12.6：``ex_date`` 存在复权事件（待人工核对）→ 附加 ``CORPORATE_ACTION_UNCONFIRMED``。

        仅提示人工复核份额/现金，**不改变**任何买卖指令；检测失败也不阻断调仓（§3.5.4）。
        """
        codes = [self.config.strategy.bond, *self.config.strategy.nonbond]
        try:
            actions = detect_corporate_actions(self.data_manager, codes, ex_date)
        except Exception:  # noqa: BLE001 - 检测失败不得阻断调仓（§3.5.4）
            logger.warning("复权事件检测失败（不阻断调仓）", exc_info=True)
            return []
        if not actions:
            return []
        return [{
            "code": "CORPORATE_ACTION_UNCONFIRMED",
            "message": (
                f"当日（{ex_date}）检测到复权事件: {', '.join(a.code for a in actions)}；"
                "账本可能未同步，结果可能偏差，请到券商核对份额/现金后用 update_positions 回填"
            ),
            "affected": [a.code for a in actions],
        }]

    # ---------- 内部：错误映射（§12.3） ----------
    @staticmethod
    def _state_error(exc: SyncError, *, write: bool) -> ServiceError:
        if exc.status == 401:
            return ServiceError(
                "LEDGER_AUTH_FAILED", "ledger_read", f"认证失败: {exc}",
                retryable=False, hint="检查 Worker Token（CF_WORKER_AUTH_TOKEN）",
            )
        code = "STATE_WRITE_FAILED" if write else "STATE_READ_FAILED"
        verb = "写" if write else "读"
        return ServiceError(
            code, "state", f"策略状态{verb}失败: {exc}",
            retryable=True, hint="稍后重试；若持续失败请检查 VPS 出网与 Worker 状态",
        )

    @staticmethod
    def _ledger_error(exc: SyncError, what: str) -> ServiceError:
        if exc.status == 401:
            return ServiceError(
                "LEDGER_AUTH_FAILED", "ledger_read", f"{what}认证失败: {exc}",
                retryable=False, hint="检查 Worker Token（CF_WORKER_AUTH_TOKEN）",
            )
        if exc.status is not None and 400 <= exc.status < 500:
            return ServiceError(
                "LEDGER_QUERY_FAILED", "ledger_read", f"{what}查询失败: {exc}",
                retryable=False, hint="核对 run_id 是否正确、账户是否已初始化",
            )
        return ServiceError(
            "LEDGER_UNREACHABLE", "ledger_read", f"{what}不可达: {exc}",
            retryable=True, hint="稍后重试；若持续失败请检查 VPS 出网与 Worker 状态",
        )

    @staticmethod
    def _write_error(exc: SyncError, what: str) -> ServiceError:
        if exc.status == 401:
            return ServiceError(
                "LEDGER_AUTH_FAILED", "ledger_write", f"{what}认证失败: {exc}",
                retryable=False, hint="检查 Worker Token（CF_WORKER_AUTH_TOKEN）",
            )
        if exc.status == 409:
            return ServiceError(
                "LEDGER_VERSION_CONFLICT", "ledger_write", f"{what}版本冲突: {exc}",
                retryable=True, hint="账户已被并发修改，请重新 get_portfolio 后重试",
            )
        if exc.status is not None and 400 <= exc.status < 500:
            return ServiceError(
                "LEDGER_WRITE_REJECTED", "ledger_write", f"{what}被拒绝: {exc}",
                retryable=False, hint="核对 updates 的 code / quantity 是否合法",
            )
        return ServiceError(
            "LEDGER_WRITE_FAILED", "ledger_write", f"{what}失败: {exc}",
            retryable=True, hint="稍后重试；若持续失败请检查 VPS 出网与 Worker 状态",
        )


# ============================ 模块级小工具 ============================
def _cov_warnings(cov_source: str) -> List[dict]:
    if cov_source.startswith("static_fallback"):
        return [{
            "code": "HISTORY_UNAVAILABLE",
            "message": f"动态协方差不可用，已回退静态权重（{cov_source}）",
            "affected": [],
        }]
    return []


def _money_or_raise(value: Any, name: str) -> Decimal:
    try:
        return quantize_money(to_decimal(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ServiceError(
            "INVALID_ARGUMENT", "internal", f"{name} 非法: {value!r}",
            retryable=False, hint=f"{name} 应为数字（元）",
        ) from exc


def _validate_updates(updates: Any) -> List[Dict[str, Any]]:
    """校验并规范化 ``updates``（§10.4）；不合法即 ``INVALID_ARGUMENT``。

    与 Worker 约定一致：``CASH`` 的数量为非负**数字字符串**，持仓数量为非负**整数**。
    """
    if not isinstance(updates, (list, tuple)) or not updates:
        raise ServiceError(
            "INVALID_ARGUMENT", "internal", "updates 必须为非空数组",
            retryable=False, hint='形如 [{"code": "159915.XSHE", "quantity": 1500}]',
        )

    items: List[Dict[str, Any]] = []
    seen: set = set()
    for raw in updates:
        if not isinstance(raw, Mapping):
            raise ServiceError("INVALID_ARGUMENT", "internal", "updates 每项须为对象",
                               retryable=False, hint="每项形如 {code, quantity}")
        code = raw.get("code")
        if not isinstance(code, str) or not code:
            raise ServiceError("INVALID_ARGUMENT", "internal", "update.code 非法",
                               retryable=False, hint="code 为聚宽格式或 CASH")
        if code in seen:
            raise ServiceError("INVALID_ARGUMENT", "internal", f"updates 中存在重复 code: {code}",
                               retryable=False, hint="每个 code 每次只提交一条")
        seen.add(code)

        qty = raw.get("quantity")
        if code == CASH:
            value = _clean_quote(qty)
            if value is None:  # 允许数量为 0
                value = 0.0 if _to_float(qty, default=float("nan")) == 0 else None
            if value is None or value < 0:
                raise ServiceError(
                    "INVALID_ARGUMENT", "internal", "CASH.quantity 须为非负数字",
                    retryable=False, hint="如 CASH 数量 52310.00",
                )
            items.append({"code": CASH, "quantity": str(quantize_money(qty))})
        else:
            if not JQ_CODE_RE.match(code):
                raise ServiceError(
                    "INVALID_ARGUMENT", "internal", f"code 非法: {code}",
                    retryable=False, hint="code 为聚宽格式（XXXXXX.XSHG/XSHE）或 CASH",
                )
            if isinstance(qty, bool) or not isinstance(qty, int):
                raise ServiceError(
                    "INVALID_ARGUMENT", "internal", f"{code}.quantity 须为非负整数",
                    retryable=False, hint="持仓数量为整数（股/份）",
                )
            if qty < 0:
                raise ServiceError("INVALID_ARGUMENT", "internal", f"{code}.quantity 不能为负",
                                   retryable=False, hint="持仓数量为整数（股/份）")
            items.append({"code": code, "quantity": int(qty)})
    return items


def _self_failure(tool: str, exc: ServiceError) -> Dict[str, Any]:
    return _failure(
        tool,
        code=exc.code,
        category=exc.category,
        message=exc.message,
        retryable=exc.retryable,
        hint=exc.hint,
        affected=exc.affected,
    )


def _internal_failure(tool: str, exc: Exception) -> Dict[str, Any]:
    return _failure(
        tool,
        code="INTERNAL_ERROR",
        category="internal",
        message=f"未预期异常: {exc}",
        retryable=False,
        hint="报障并提供 MCP 服务日志",
    )
