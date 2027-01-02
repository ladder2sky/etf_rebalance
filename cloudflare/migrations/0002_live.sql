-- 半自动化实盘交易系统新增表（设计文档 §7.2）。
-- 复用现有 accounts / positions / rebalance_logs，新增以下四张表。
-- 全部 IF NOT EXISTS：迁移可重复执行、幂等。
-- 金额/价格/比率一律 TEXT 存十进制字符串，数量用 INTEGER（与 0001_init.sql 一致，D1 侧不做浮点运算）。

-- 策略状态：支撑 20 日协方差节奏（避免每次重算偏离口径，§3.4 / §10.1）。
-- live_start 为建仓日（day_count 起点），依 §3.4 与 §10.5 落库于此。
CREATE TABLE IF NOT EXISTS strategy_state (
    run_id           TEXT PRIMARY KEY,
    day_count        INTEGER NOT NULL DEFAULT 0,
    live_start       TEXT,
    last_update_date TEXT,
    cov_source       TEXT,
    weights_json     TEXT,
    updated_at       TEXT NOT NULL
);

-- 持仓编辑审计（标的级修改留痕，便于对账，§7.2）。
-- edit_id 由 Worker 按「请求幂等键 + 标的」派生，保证同一请求重复提交不重复留痕。
CREATE TABLE IF NOT EXISTS portfolio_edits (
    edit_id      TEXT PRIMARY KEY,
    run_id       TEXT NOT NULL,
    code         TEXT NOT NULL,      -- 含伪标的 'CASH'
    old_quantity TEXT NOT NULL,      -- 现金时为 old_cash
    new_quantity TEXT NOT NULL,
    source       TEXT NOT NULL,      -- hermes
    note         TEXT,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_portfolio_edits_run ON portfolio_edits(run_id, created_at);

-- 调仓计划审计（每次 compute_rebalance 留档，可多条，§7.2）。
CREATE TABLE IF NOT EXISTS rebalance_plans (
    plan_id       TEXT PRIMARY KEY,
    run_id        TEXT NOT NULL,
    as_of         TEXT NOT NULL,
    triggered     INTEGER NOT NULL,
    max_deviation TEXT,
    plan_json     TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rebalance_plans_run ON rebalance_plans(run_id, as_of);

-- 复权事件（分红/拆分）检测与核对状态（§3.5 / §7.2）。
-- action_id 由 Worker 按 run_id + code + ex_date 派生，重复登记幂等。
CREATE TABLE IF NOT EXISTS corporate_actions (
    action_id      TEXT PRIMARY KEY,
    run_id         TEXT NOT NULL,
    code           TEXT NOT NULL,
    ex_date        TEXT NOT NULL,                    -- 复权事件日（复权因子变化日）
    kind           TEXT NOT NULL,                    -- dividend | split
    cash_per_share TEXT,                             -- dividend：每份派现（元）
    ratio          TEXT,                             -- split：比例 = f_curr/f_prev
    expected_qty   INTEGER,                          -- 提醒时的建议份额（参考）
    status         TEXT NOT NULL DEFAULT 'pending',  -- pending | confirmed
    confirmed_at   TEXT,
    created_at     TEXT NOT NULL,
    UNIQUE (run_id, code, ex_date)
);
CREATE INDEX IF NOT EXISTS idx_corporate_actions_run ON corporate_actions(run_id, ex_date);
