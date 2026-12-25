"""数据校验 —— 纯函数，产出问题清单（规划书 §7.3）。

原则：关键数据缺失必须停止回测并报告，**不得静默填充**。校验只报告，
不改写数据；修复由下载层或人工完成。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Optional, Sequence

import pandas as pd

ERROR = "error"
WARNING = "warning"

# 存储后的日线规范列（download 归一化之后）。
REQUIRED_DAILY = ["date", "open", "high", "low", "close", "volume", "amount"]


@dataclass(frozen=True)
class Issue:
    level: str
    code: str
    check: str
    message: str


@dataclass
class ValidationReport:
    code: str
    rows: int = 0
    start: Optional[str] = None
    end: Optional[str] = None
    issues: list = field(default_factory=list)

    @property
    def errors(self) -> list:
        return [i for i in self.issues if i.level == ERROR]

    @property
    def warnings(self) -> list:
        return [i for i in self.issues if i.level == WARNING]

    @property
    def ok(self) -> bool:
        return not self.errors

    def summary(self) -> dict:
        """写入 metadata.json 的校验摘要。"""
        return {
            "rows": self.rows,
            "start": self.start,
            "end": self.end,
            "errors": [f"{i.check}: {i.message}" for i in self.errors],
            "warnings": [f"{i.check}: {i.message}" for i in self.warnings],
            "ok": self.ok,
        }

    def raise_if_invalid(self) -> None:
        if not self.ok:
            detail = "; ".join(f"{i.check}: {i.message}" for i in self.errors)
            raise ValidationError(f"{self.code} 数据校验未通过: {detail}")


class ValidationError(RuntimeError):
    """数据存在致命问题，必须停止。"""


def _err(code: str, check: str, msg: str) -> Issue:
    return Issue(ERROR, code, check, msg)


def _warn(code: str, check: str, msg: str) -> Issue:
    return Issue(WARNING, code, check, msg)


def check_required_columns(df: pd.DataFrame, code: str, required: Sequence[str] = REQUIRED_DAILY) -> list:
    missing = [c for c in required if c not in df.columns]
    return [_err(code, "required_columns", f"缺少列 {missing}")] if missing else []


def check_duplicate_dates(df: pd.DataFrame, code: str, col: str = "date") -> list:
    dup = df[col].duplicated().sum()
    return [_err(code, "duplicate_dates", f"重复日期 {int(dup)} 行")] if dup else []


def check_ohlc(df: pd.DataFrame, code: str) -> list:
    issues: list = []
    for col in ("open", "high", "low", "close"):
        if col not in df.columns:
            continue
        if df[col].isna().any():
            issues.append(_err(code, "ohlc_nan", f"{col} 存在缺失值"))
        if (df[col] <= 0).any():
            issues.append(_err(code, "ohlc_nonpositive", f"{col} 存在非正价格"))
    if not issues and {"high", "low", "open", "close"} <= set(df.columns):
        bad_high = (df["high"] < df[["open", "close", "low"]].max(axis=1) - 1e-9).sum()
        bad_low = (df["low"] > df[["open", "close", "high"]].min(axis=1) + 1e-9).sum()
        if bad_high:
            issues.append(_err(code, "ohlc_range", f"high 小于其他价 {int(bad_high)} 行"))
        if bad_low:
            issues.append(_err(code, "ohlc_range", f"low 大于其他价 {int(bad_low)} 行"))
    return issues


def check_non_negative(df: pd.DataFrame, code: str, cols: Iterable[str] = ("volume", "amount")) -> list:
    issues: list = []
    for col in cols:
        if col in df.columns and (df[col] < 0).any():
            issues.append(_err(code, "negative", f"{col} 存在负值"))
    return issues


def check_missing_open(df: pd.DataFrame, code: str, col: str = "open") -> list:
    n = df[col].isna().sum() if col in df.columns else 0
    return [_err(code, "open_missing", f"开盘价缺失 {int(n)} 行")] if n else []


def check_coverage(df: pd.DataFrame, code: str, expected_dates: Sequence[str], col: str = "date") -> list:
    """与交易日历比对：缺失的交易日视为致命（在已确认应交易的区间内）。"""
    have = set(df[col])
    missing = [d for d in expected_dates if d not in have]
    if missing:
        sample = ", ".join(missing[:5])
        return [_err(code, "coverage", f"缺失 {len(missing)} 个交易日（示例 {sample}）")]
    return []


def validate_daily(
    df: pd.DataFrame,
    code: str,
    *,
    expected_dates: Optional[Sequence[str]] = None,
) -> ValidationReport:
    """校验归一化后的日线数据；``expected_dates`` 提供时启用覆盖率检查。"""
    report = ValidationReport(code=code, rows=int(len(df)))
    if len(df):
        report.start = str(df["date"].iloc[0]) if "date" in df.columns else None
        report.end = str(df["date"].iloc[-1]) if "date" in df.columns else None

    report.issues += check_required_columns(df, code)
    if report.errors:
        return report  # 列不全时后续检查无意义

    report.issues += check_duplicate_dates(df, code)
    report.issues += check_ohlc(df, code)
    report.issues += check_non_negative(df, code)
    report.issues += check_missing_open(df, code)
    if expected_dates is not None:
        report.issues += check_coverage(df, code, expected_dates)
    return report


def validate_calendar(df: pd.DataFrame, *, expected_open_days: Optional[Sequence[str]] = None) -> ValidationReport:
    """校验交易日历。"""
    report = ValidationReport(code="calendar", rows=int(len(df)))
    if "cal_date" not in df.columns or "is_open" not in df.columns:
        report.issues.append(_err("calendar", "required_columns", "缺少 cal_date/is_open"))
        return report
    if df["cal_date"].duplicated().any():
        report.issues.append(_err("calendar", "duplicate_dates", "日历存在重复日期"))
    if expected_open_days is not None:
        have = set(df.loc[df["is_open"] == 1, "cal_date"])
        missing = [d for d in expected_open_days if d not in have]
        if missing:
            report.issues.append(_err("calendar", "coverage", f"开放日缺失 {len(missing)} 天"))
    return report
