-- ERC ETF 回测同步 D1 schema（规划书 §11.3）。
-- 金额/比率以 TEXT 保存十进制字符串，数量以 INTEGER 保存，D1 侧不做浮点运算。
-- 唯一约束是防止重复记账的最终防线（规划书 §11.4）。

-- 回测运行
CREATE TABLE IF NOT EXISTS backtest_runs (
    run_id           TEXT PRIMARY KEY,
    strategy_name    TEXT NOT NULL,
    strategy_version TEXT,
    start_date       TEXT,
    end_date         TEXT,
    initial_cash     TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'running',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

-- 账户（与 run 一对一；account_id = run_id）
CREATE TABLE IF NOT EXISTS accounts (
    account_id   TEXT PRIMARY KEY,
    run_id       TEXT NOT NULL UNIQUE,
    initial_cash TEXT NOT NULL,
    cash         TEXT NOT NULL,
    total_value  TEXT NOT NULL,
    nav          TEXT NOT NULL DEFAULT '1',
    peak_nav     TEXT NOT NULL DEFAULT '1',
    version      INTEGER NOT NULL DEFAULT 0,
    updated_at   TEXT NOT NULL
);

-- 持仓（联合主键 account_id + code）
CREATE TABLE IF NOT EXISTS positions (
    account_id      TEXT NOT NULL,
    code            TEXT NOT NULL,
    quantity        INTEGER NOT NULL,
    sellable        INTEGER NOT NULL,
    cost_price      TEXT NOT NULL,
    valuation_price TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (account_id, code)
);

-- 成交事件（event_id 唯一 → 幂等）
CREATE TABLE IF NOT EXISTS trade_events (
    event_id       TEXT PRIMARY KEY,
    run_id         TEXT NOT NULL,
    account_id     TEXT NOT NULL,
    trade_date     TEXT NOT NULL,
    code           TEXT NOT NULL,
    side           TEXT NOT NULL,
    quantity       INTEGER NOT NULL,
    base_price     TEXT NOT NULL,
    fill_price     TEXT NOT NULL,
    gross          TEXT NOT NULL,
    commission     TEXT NOT NULL,
    cash_change    TEXT NOT NULL,
    expected_version INTEGER,
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trade_events_run ON trade_events(run_id, trade_date);

-- 资金流水（event_id 唯一）
CREATE TABLE IF NOT EXISTS cash_ledger (
    ledger_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        TEXT NOT NULL,
    event_id      TEXT NOT NULL UNIQUE,
    trade_date    TEXT NOT NULL,
    amount        TEXT NOT NULL,
    balance_after TEXT NOT NULL,
    reason        TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cash_ledger_run ON cash_ledger(run_id, trade_date);

-- 每日快照（联合主键 run_id + trade_date）
CREATE TABLE IF NOT EXISTS daily_assets (
    run_id            TEXT NOT NULL,
    trade_date        TEXT NOT NULL,
    cash              TEXT NOT NULL,
    position_value    TEXT NOT NULL,
    total_value       TEXT NOT NULL,
    nav               TEXT NOT NULL,
    daily_return      TEXT NOT NULL,
    cumulative_return TEXT NOT NULL,
    peak_nav          TEXT NOT NULL,
    drawdown          TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    PRIMARY KEY (run_id, trade_date)
);

-- 调仓记录（联合主键 run_id + trade_date）
CREATE TABLE IF NOT EXISTS rebalance_logs (
    run_id        TEXT NOT NULL,
    trade_date    TEXT NOT NULL,
    triggered     INTEGER NOT NULL,
    max_deviation TEXT,
    threshold     TEXT,
    detail_json   TEXT,
    created_at    TEXT NOT NULL,
    PRIMARY KEY (run_id, trade_date)
);

-- 同步日志（审计用）
CREATE TABLE IF NOT EXISTS sync_logs (
    log_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id     TEXT,
    event_id   TEXT,
    endpoint   TEXT NOT NULL,
    method     TEXT NOT NULL,
    status     TEXT NOT NULL,
    http_status INTEGER,
    message    TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sync_logs_run ON sync_logs(run_id, created_at);
