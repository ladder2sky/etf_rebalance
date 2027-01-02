/**
 * ERC ETF 回测同步 Worker（规划书 §11）。
 *
 * 职责（§11.1）：只负责认证、校验、幂等、D1 事务、查询和返回结果。
 * 不在 Worker 中运行 ERC 或回测循环。
 *
 * 认证（§11.5）：Bearer Token（`Authorization: Bearer <token>`），
 * Token 存于 Worker Secret `WORKER_AUTH_TOKEN`，不写入源码。
 *
 * 幂等（§11.4）：以唯一约束为最终防线；重复 event_id 返回幂等成功，不重复记账。
 */

export interface Env {
  DB: D1Database;
  WORKER_AUTH_TOKEN: string;
}

const SERVICE = "erc-backtest";

/** JSON 响应。 */
function json(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "content-type": "application/json; charset=utf-8" },
  });
}

/** 统一错误响应。 */
function fail(status: number, code: string, message: string): Response {
  return json({ error: code, message }, status);
}

/** 常量时间字符串比较（避免时序侧信道）。 */
function safeEqual(a: string, b: string): boolean {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

/** 校验 Bearer Token。 */
function authorize(request: Request, env: Env): boolean {
  const header = request.headers.get("authorization") ?? "";
  const prefix = "bearer ";
  if (!header.toLowerCase().startsWith(prefix)) return false;
  const token = header.slice(prefix.length).trim();
  if (!token || !env.WORKER_AUTH_TOKEN) return false;
  return safeEqual(token, env.WORKER_AUTH_TOKEN);
}

const CODE_RE = /^[0-9]{6}\.(XSHG|XSHE)$/;
const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const ID_RE = /^[A-Za-z0-9_.:-]{1,128}$/;
const SIDES = new Set(["BUY", "SELL"]);

/** 现金伪标的（§11 方案 A）：与普通标的走同一套「改成多少」流程。 */
const CASH = "CASH";
/** 复权事件类型（§3.5.2）：现金分红 / 份额拆分。 */
const ACTION_KINDS = new Set(["dividend", "split"]);
/** 复权事件核对状态（§7.2）。 */
const ACTION_STATUSES = new Set(["pending", "confirmed"]);

function nowIso(): string {
  return new Date().toISOString();
}

/** 十进制字符串数值校验（允许负数与小数）。 */
function isNumeric(v: unknown): v is string {
  if (typeof v !== "string" || v.trim() === "") return false;
  const n = Number(v);
  return Number.isFinite(n);
}

/** 整数校验（可为负数）。 */
function isInteger(v: unknown): v is number {
  return typeof v === "number" && Number.isInteger(v);
}

async function readJson(request: Request): Promise<any> {
  try {
    return await request.json();
  } catch {
    return null;
  }
}

/** 记录同步日志（不影响主流程；失败静默）。 */
async function logSync(
  env: Env,
  entry: {
    run_id?: string | null;
    event_id?: string | null;
    endpoint: string;
    method: string;
    status: string;
    http_status?: number;
    message?: string | null;
  },
): Promise<void> {
  const now = new Date().toISOString();
  try {
    await env.DB.prepare(
      `INSERT INTO sync_logs (run_id, event_id, endpoint, method, status, http_status, message, created_at)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?)`,
    )
      .bind(
        entry.run_id ?? null,
        entry.event_id ?? null,
        entry.endpoint,
        entry.method,
        entry.status,
        entry.http_status ?? null,
        entry.message ?? null,
        now,
      )
      .run();
  } catch {
    // 日志失败不影响业务
  }
}

// ---------------------------------------------------------------------------
// 处理器
// ---------------------------------------------------------------------------

/** POST /api/v1/runs —— 创建回测和账户（幂等：run_id 已存在则忽略）。 */
async function createRun(request: Request, env: Env): Promise<Response> {
  const body = await readJson(request);
  if (!body || typeof body !== "object") return fail(400, "invalid_body", "request body must be JSON");
  const { run_id, strategy_name, strategy_version, start_date, end_date, initial_cash } = body;

  if (typeof run_id !== "string" || !ID_RE.test(run_id)) {
    return fail(400, "invalid_run_id", "run_id must match [A-Za-z0-9_.:-]{1,128}");
  }
  if (!isNumeric(initial_cash)) {
    return fail(400, "invalid_initial_cash", "initial_cash must be a numeric string");
  }
  if (start_date != null && !DATE_RE.test(String(start_date))) {
    return fail(400, "invalid_start_date", "start_date must be YYYY-MM-DD");
  }
  if (end_date != null && !DATE_RE.test(String(end_date))) {
    return fail(400, "invalid_end_date", "end_date must be YYYY-MM-DD");
  }

  const now = new Date().toISOString();
  const cash = String(initial_cash);
  const accountId = run_id;

  await env.DB.batch([
    env.DB.prepare(
      `INSERT OR IGNORE INTO backtest_runs
         (run_id, strategy_name, strategy_version, start_date, end_date, initial_cash, status, created_at, updated_at)
       VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?)`,
    ).bind(
      run_id,
      typeof strategy_name === "string" ? strategy_name : "erc_etf",
      strategy_version == null ? null : String(strategy_version),
      start_date == null ? null : String(start_date),
      end_date == null ? null : String(end_date),
      cash,
      now,
      now,
    ),
    env.DB.prepare(
      `INSERT OR IGNORE INTO accounts
         (account_id, run_id, initial_cash, cash, total_value, nav, peak_nav, version, updated_at)
       VALUES (?, ?, ?, ?, ?, '1', '1', 0, ?)`,
    ).bind(accountId, run_id, cash, cash, cash, now),
  ]);

  return json({ status: "ok", run_id, account_id: accountId });
}

/** GET /api/v1/runs/{run_id} —— 查询回测。 */
async function getRun(runId: string, env: Env): Promise<Response> {
  const run = await env.DB.prepare("SELECT * FROM backtest_runs WHERE run_id = ?").bind(runId).first();
  if (!run) return fail(404, "not_found", `run ${runId} not found`);
  const account = await env.DB.prepare("SELECT * FROM accounts WHERE run_id = ?").bind(runId).first();
  return json({ run, account });
}

/** 单笔成交的字段校验。 */
function validateTrade(body: any): { ok: true; value: any } | { ok: false; message: string } {
  if (!body || typeof body !== "object") return { ok: false, message: "request body must be JSON" };
  const { event_id, run_id, trade, account_after, position_after } = body;
  if (typeof event_id !== "string" || !ID_RE.test(event_id)) {
    return { ok: false, message: "event_id must match [A-Za-z0-9_.:-]{1,128}" };
  }
  if (typeof run_id !== "string" || !ID_RE.test(run_id)) {
    return { ok: false, message: "run_id must match [A-Za-z0-9_.:-]{1,128}" };
  }
  if (!trade || typeof trade !== "object") return { ok: false, message: "trade object required" };
  if (!DATE_RE.test(String(trade.trade_date))) return { ok: false, message: "trade.trade_date must be YYYY-MM-DD" };
  if (typeof trade.code !== "string" || !CODE_RE.test(trade.code)) {
    return { ok: false, message: "trade.code must be a 6-digit XSHG/XSHE code" };
  }
  if (!SIDES.has(trade.side)) return { ok: false, message: "trade.side must be BUY or SELL" };
  if (!isInteger(trade.quantity) || trade.quantity <= 0) {
    return { ok: false, message: "trade.quantity must be a positive integer" };
  }
  for (const key of ["base_price", "fill_price", "gross", "commission", "cash_change"]) {
    if (!isNumeric(trade[key])) return { ok: false, message: `trade.${key} must be a numeric string` };
  }
  if (!account_after || typeof account_after !== "object") return { ok: false, message: "account_after required" };
  if (!isNumeric(account_after.cash) || !isNumeric(account_after.total_value)) {
    return { ok: false, message: "account_after.cash/total_value must be numeric strings" };
  }
  if (!isInteger(account_after.version) || account_after.version < 0) {
    return { ok: false, message: "account_after.version must be a non-negative integer" };
  }
  if (!position_after || typeof position_after !== "object") return { ok: false, message: "position_after required" };
  if (!isInteger(position_after.quantity) || position_after.quantity < 0) {
    return { ok: false, message: "position_after.quantity must be a non-negative integer" };
  }
  if (!isInteger(position_after.sellable) || position_after.sellable < 0) {
    return { ok: false, message: "position_after.sellable must be a non-negative integer" };
  }
  if (!isNumeric(position_after.cost_price)) {
    return { ok: false, message: "position_after.cost_price must be a numeric string" };
  }
  return { ok: true, value: body };
}

/**
 * POST /api/v1/trades —— 幂等同步一笔成交（规划书 §11.4）。
 *
 * 原子提交：写 trade_events → 写 cash_ledger → 更新 accounts（含版本号）→ 更新 positions。
 * event_id 唯一约束为最终防线；重复请求返回幂等成功而不重复记账。
 */
async function syncTrade(request: Request, env: Env): Promise<Response> {
  const body = await readJson(request);
  const check = validateTrade(body);
  if (!check.ok) return fail(400, "invalid_trade", check.message);
  const { event_id, run_id, trade, account_after, position_after } = body;

  // 幂等前置检查 + 唯一约束兜底（§11.4）
  const existing = await env.DB.prepare("SELECT event_id FROM trade_events WHERE event_id = ?")
    .bind(event_id)
    .first();
  if (existing) return json({ status: "duplicate", event_id, applied: false });

  const now = new Date().toISOString();
  const accountId = run_id;
  const statements = [
    env.DB.prepare(
      `INSERT INTO trade_events
         (event_id, run_id, account_id, trade_date, code, side, quantity,
          base_price, fill_price, gross, commission, cash_change, expected_version, created_at)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
    ).bind(
      event_id, run_id, accountId, String(trade.trade_date), trade.code, trade.side, trade.quantity,
      String(trade.base_price), String(trade.fill_price), String(trade.gross),
      String(trade.commission), String(trade.cash_change), account_after.version, now,
    ),
    env.DB.prepare(
      `INSERT INTO cash_ledger
         (run_id, event_id, trade_date, amount, balance_after, reason, created_at)
       VALUES (?, ?, ?, ?, ?, ?, ?)`,
    ).bind(
      run_id, event_id, String(trade.trade_date), String(trade.cash_change),
      String(account_after.cash), trade.side, now,
    ),
    env.DB.prepare(
      `UPDATE accounts
         SET cash = ?, total_value = ?, version = ?, updated_at = ?
       WHERE account_id = ? AND version <= ?`,
    ).bind(
      String(account_after.cash), String(account_after.total_value), account_after.version,
      now, accountId, account_after.version,
    ),
    env.DB.prepare(
      `INSERT INTO positions
         (account_id, code, quantity, sellable, cost_price, valuation_price, updated_at)
       VALUES (?, ?, ?, ?, ?, ?, ?)
       ON CONFLICT(account_id, code) DO UPDATE SET
         quantity = excluded.quantity,
         sellable = excluded.sellable,
         cost_price = excluded.cost_price,
         valuation_price = excluded.valuation_price,
         updated_at = excluded.updated_at`,
    ).bind(
      accountId, position_after.code ?? trade.code, position_after.quantity, position_after.sellable,
      String(position_after.cost_price), String(position_after.valuation_price ?? position_after.cost_price), now,
    ),
  ];

  try {
    await env.DB.batch(statements);
  } catch (e) {
    // 唯一约束冲突 → 说明并发重复请求已写入，幂等返回
    const again = await env.DB.prepare("SELECT event_id FROM trade_events WHERE event_id = ?")
      .bind(event_id)
      .first();
    if (again) return json({ status: "duplicate", event_id, applied: false });
    return fail(500, "trade_write_failed", e instanceof Error ? e.message : String(e));
  }

  return json({ status: "ok", event_id, applied: true, version: account_after.version });
}

/** GET /api/v1/account?run_id= */
async function getAccount(url: URL, env: Env): Promise<Response> {
  const runId = url.searchParams.get("run_id");
  if (!runId) return fail(400, "missing_run_id", "run_id query parameter required");
  const account = await env.DB.prepare("SELECT * FROM accounts WHERE run_id = ?").bind(runId).first();
  if (!account) return fail(404, "not_found", `account for run ${runId} not found`);
  return json({ account });
}

/** GET /api/v1/positions?run_id= */
async function getPositions(url: URL, env: Env): Promise<Response> {
  const runId = url.searchParams.get("run_id");
  if (!runId) return fail(400, "missing_run_id", "run_id query parameter required");
  const { results } = await env.DB.prepare(
    "SELECT * FROM positions WHERE account_id = ? ORDER BY code",
  )
    .bind(runId)
    .all();
  return json({ positions: results ?? [] });
}

/** POST /api/v1/daily-assets —— 同步每日快照（run_id + trade_date 唯一，upsert 幂等）。 */
async function syncDailyAsset(request: Request, env: Env): Promise<Response> {
  const body = await readJson(request);
  if (!body || typeof body !== "object") return fail(400, "invalid_body", "request body must be JSON");
  const { run_id, trade_date } = body;
  if (typeof run_id !== "string" || !ID_RE.test(run_id)) return fail(400, "invalid_run_id", "invalid run_id");
  if (!DATE_RE.test(String(trade_date))) return fail(400, "invalid_trade_date", "trade_date must be YYYY-MM-DD");
  for (const key of ["cash", "position_value", "total_value", "nav", "daily_return", "cumulative_return", "peak_nav", "drawdown"]) {
    if (!isNumeric(body[key])) return fail(400, "invalid_field", `${key} must be a numeric string`);
  }
  const now = new Date().toISOString();
  await env.DB.prepare(
    `INSERT INTO daily_assets
       (run_id, trade_date, cash, position_value, total_value, nav, daily_return,
        cumulative_return, peak_nav, drawdown, updated_at)
     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
     ON CONFLICT(run_id, trade_date) DO UPDATE SET
       cash = excluded.cash, position_value = excluded.position_value,
       total_value = excluded.total_value, nav = excluded.nav,
       daily_return = excluded.daily_return, cumulative_return = excluded.cumulative_return,
       peak_nav = excluded.peak_nav, drawdown = excluded.drawdown, updated_at = excluded.updated_at`,
  )
    .bind(
      run_id, String(trade_date), String(body.cash), String(body.position_value), String(body.total_value),
      String(body.nav), String(body.daily_return), String(body.cumulative_return),
      String(body.peak_nav), String(body.drawdown), now,
    )
    .run();

  // 同步更新账户的现金/总资产/净值/峰值
  // 注：分红等无成交事件的现金变动只体现在每日快照的 cash 中，
  //     故此处需一并更新 accounts.cash，保证本地与 D1 现金一致（§14.2）。
  await env.DB.prepare(
    `UPDATE accounts SET cash = ?, total_value = ?, nav = ?, peak_nav = ?, updated_at = ? WHERE account_id = ?`,
  )
    .bind(String(body.cash), String(body.total_value), String(body.nav), String(body.peak_nav), now, run_id)
    .run();

  return json({ status: "ok", run_id, trade_date });
}

/** GET /api/v1/daily-assets?run_id= */
async function getDailyAssets(url: URL, env: Env): Promise<Response> {
  const runId = url.searchParams.get("run_id");
  if (!runId) return fail(400, "missing_run_id", "run_id query parameter required");
  const { results } = await env.DB.prepare(
    "SELECT * FROM daily_assets WHERE run_id = ? ORDER BY trade_date",
  )
    .bind(runId)
    .all();
  return json({ daily_assets: results ?? [] });
}

/** POST /api/v1/rebalance-logs —— 同步调仓记录（run_id + trade_date 唯一，upsert 幂等）。 */
async function syncRebalanceLog(request: Request, env: Env): Promise<Response> {
  const body = await readJson(request);
  if (!body || typeof body !== "object") return fail(400, "invalid_body", "request body must be JSON");
  const { run_id, trade_date } = body;
  if (typeof run_id !== "string" || !ID_RE.test(run_id)) return fail(400, "invalid_run_id", "invalid run_id");
  if (!DATE_RE.test(String(trade_date))) return fail(400, "invalid_trade_date", "trade_date must be YYYY-MM-DD");
  const now = new Date().toISOString();
  await env.DB.prepare(
    `INSERT INTO rebalance_logs
       (run_id, trade_date, triggered, max_deviation, threshold, detail_json, created_at)
     VALUES (?, ?, ?, ?, ?, ?, ?)
     ON CONFLICT(run_id, trade_date) DO UPDATE SET
       triggered = excluded.triggered, max_deviation = excluded.max_deviation,
       threshold = excluded.threshold, detail_json = excluded.detail_json,
       created_at = excluded.created_at`,
  )
    .bind(
      run_id, String(trade_date), body.triggered ? 1 : 0,
      body.max_deviation == null ? null : String(body.max_deviation),
      body.threshold == null ? null : String(body.threshold),
      body.detail_json == null ? null : String(body.detail_json),
      now,
    )
    .run();
  return json({ status: "ok", run_id, trade_date });
}

/** POST /api/v1/runs/{run_id}/complete */
async function completeRun(runId: string, env: Env): Promise<Response> {
  const now = new Date().toISOString();
  const res = await env.DB.prepare(
    "UPDATE backtest_runs SET status = 'completed', updated_at = ? WHERE run_id = ?",
  )
    .bind(now, runId)
    .run();
  if (!res.meta.changes) return fail(404, "not_found", `run ${runId} not found`);
  return json({ status: "ok", run_id: runId, run_status: "completed" });
}

/** POST /api/v1/runs/{run_id}/fail */
async function failRun(runId: string, request: Request, env: Env): Promise<Response> {
  const body = await readJson(request).catch(() => null);
  const message = body && typeof body === "object" && body.message != null ? String(body.message) : null;
  const now = new Date().toISOString();
  const res = await env.DB.prepare(
    "UPDATE backtest_runs SET status = 'failed', updated_at = ? WHERE run_id = ?",
  )
    .bind(now, runId)
    .run();
  if (!res.meta.changes) return fail(404, "not_found", `run ${runId} not found`);
  await logSync(env, {
    run_id: runId, endpoint: `/api/v1/runs/${runId}/fail`, method: "POST",
    status: "failed", http_status: 200, message,
  });
  return json({ status: "ok", run_id: runId, run_status: "failed" });
}

// ---------------------------------------------------------------------------
// 半自动化实盘（run_id='live'）端点（设计文档 §8）
// ---------------------------------------------------------------------------

/**
 * POST /api/v1/positions/update —— 标的级数量更新（含现金伪标的，§8.1 / §11）。
 *
 * 单事务 `D1 batch` 内更新 `positions` / `accounts.cash` / 写 `portfolio_edits`，
 * `accounts.version += 1`；可选 `edit_id` 幂等（重复提交安全返回 `duplicate`）。
 * 响应含 `before` / `after` 快照，供 Hermes 写前回显与写后复核（§10.4 / §12.7）。
 */
async function updatePositions(request: Request, env: Env): Promise<Response> {
  const body = await readJson(request);
  if (!body || typeof body !== "object") return fail(400, "invalid_body", "request body must be JSON");
  const { run_id, updates, note, edit_id } = body;

  if (typeof run_id !== "string" || !ID_RE.test(run_id)) {
    return fail(400, "invalid_run_id", "run_id must match [A-Za-z0-9_.:-]{1,128}");
  }
  if (!Array.isArray(updates) || updates.length === 0) {
    return fail(400, "invalid_updates", "updates must be a non-empty array");
  }
  if (edit_id != null && (typeof edit_id !== "string" || !ID_RE.test(edit_id))) {
    return fail(400, "invalid_edit_id", "edit_id must match [A-Za-z0-9_.:-]{1,128}");
  }

  const items: { code: string; quantity: number | string; isCash: boolean }[] = [];
  const seen = new Set<string>();
  for (const u of updates) {
    if (!u || typeof u !== "object") return fail(400, "invalid_updates", "each update must be an object");
    const code = u.code;
    if (typeof code !== "string") return fail(400, "invalid_code", "each update.code must be a string");
    if (seen.has(code)) return fail(400, "duplicate_code", `duplicate code in updates: ${code}`);
    seen.add(code);

    if (code === CASH) {
      if (!isNumeric(u.quantity) || Number(u.quantity) < 0) {
        return fail(400, "invalid_quantity", "CASH quantity must be a non-negative numeric string");
      }
      items.push({ code, quantity: String(u.quantity), isCash: true });
    } else {
      if (!CODE_RE.test(code)) {
        return fail(400, "invalid_code", `code must be a 6-digit XSHG/XSHE code or ${CASH}: ${code}`);
      }
      if (!isInteger(u.quantity) || u.quantity < 0) {
        return fail(400, "invalid_quantity", "position quantity must be a non-negative integer");
      }
      items.push({ code, quantity: u.quantity, isCash: false });
    }
  }

  // 幂等键：请求级 edit_id 派生到每个标的（`portfolio_edits` 主键为 edit_id）。
  const requestKey = typeof edit_id === "string" && edit_id ? edit_id : `auto-${crypto.randomUUID()}`;
  const rows = items.map((it) => ({ ...it, editId: `${requestKey}:${it.code}` }));

  const placeholders = rows.map(() => "?").join(",");
  const dup = await env.DB.prepare(
    `SELECT edit_id FROM portfolio_edits WHERE edit_id IN (${placeholders})`,
  )
    .bind(...rows.map((r) => r.editId))
    .all();
  if ((dup.results ?? []).length > 0) {
    return json({ status: "duplicate", applied: false, run_id, edit_id: requestKey });
  }

  const account = await env.DB.prepare("SELECT cash, version FROM accounts WHERE account_id = ?")
    .bind(run_id)
    .first();
  if (!account) return fail(404, "not_found", `account for run ${run_id} not found`);

  const { results: posRows } = await env.DB.prepare(
    "SELECT code, quantity FROM positions WHERE account_id = ?",
  )
    .bind(run_id)
    .all();
  const posMap = new Map<string, number>(
    (posRows ?? []).map((r: any) => [String(r.code), Number(r.quantity)]),
  );

  const before: Record<string, string | number> = {};
  for (const r of rows) {
    before[r.code] = r.isCash ? String(account.cash) : (posMap.get(r.code) ?? 0);
  }

  const now = nowIso();
  const version = Number(account.version) + 1;
  const statements: D1PreparedStatement[] = [];
  const cashRow = rows.find((r) => r.isCash);
  if (cashRow) {
    // 只改现金与版本号；total_value 由 compute_rebalance / 快照回写（§7.1）。
    statements.push(
      env.DB.prepare(
        "UPDATE accounts SET cash = ?, version = ?, updated_at = ? WHERE account_id = ?",
      ).bind(String(cashRow.quantity), version, now, run_id),
    );
  } else {
    statements.push(
      env.DB.prepare("UPDATE accounts SET version = ?, updated_at = ? WHERE account_id = ?")
        .bind(version, now, run_id),
    );
  }

  for (const r of rows) {
    if (!r.isCash) {
      // 半自动默认 sellable = quantity（§7.1.2）；cost_price 保留旧值，新建记 '0'。
      statements.push(
        env.DB.prepare(
          `INSERT INTO positions (account_id, code, quantity, sellable, cost_price, valuation_price, updated_at)
           VALUES (?, ?, ?, ?, '0', '0', ?)
           ON CONFLICT(account_id, code) DO UPDATE SET
             quantity = excluded.quantity,
             sellable = excluded.quantity,
             updated_at = excluded.updated_at`,
        ).bind(run_id, r.code, r.quantity, r.quantity, now),
      );
    }
    statements.push(
      env.DB.prepare(
        `INSERT INTO portfolio_edits (edit_id, run_id, code, old_quantity, new_quantity, source, note, created_at)
         VALUES (?, ?, ?, ?, ?, 'hermes', ?, ?)`,
      ).bind(r.editId, run_id, r.code, String(before[r.code]), String(r.quantity), note == null ? null : String(note), now),
    );
  }

  try {
    await env.DB.batch(statements);
  } catch (e) {
    return fail(500, "positions_update_failed", e instanceof Error ? e.message : String(e));
  }

  const { results: afterRows } = await env.DB.prepare(
    "SELECT code, quantity FROM positions WHERE account_id = ?",
  )
    .bind(run_id)
    .all();
  const afterMap = new Map<string, number>(
    (afterRows ?? []).map((r: any) => [String(r.code), Number(r.quantity)]),
  );
  const after: Record<string, string | number> = {};
  for (const r of rows) {
    after[r.code] = r.isCash ? String(r.quantity) : (afterMap.get(r.code) ?? 0);
  }

  return json({ status: "ok", applied: true, run_id, edit_id: requestKey, before, after, version });
}

/** GET /api/v1/strategy-state?run_id= —— 读策略状态（day_count / 协方差来源 / 权重快照，§10.1）。 */
async function getStrategyState(url: URL, env: Env): Promise<Response> {
  const runId = url.searchParams.get("run_id");
  if (!runId) return fail(400, "missing_run_id", "run_id query parameter required");
  const row = await env.DB.prepare("SELECT * FROM strategy_state WHERE run_id = ?").bind(runId).first();
  return json({ strategy_state: row ?? null });
}

/**
 * POST /api/v1/strategy-state —— 写策略状态（部分更新，未提供的字段沿用旧值，§10.1）。
 *
 * `live_start` 为建仓日（day_count 起点，§3.4 / §10.5）。
 */
async function putStrategyState(request: Request, env: Env): Promise<Response> {
  const body = await readJson(request);
  if (!body || typeof body !== "object") return fail(400, "invalid_body", "request body must be JSON");
  const { run_id, day_count, live_start, last_update_date, cov_source, weights_json } = body;

  if (typeof run_id !== "string" || !ID_RE.test(run_id)) {
    return fail(400, "invalid_run_id", "run_id must match [A-Za-z0-9_.:-]{1,128}");
  }
  if (day_count != null && (!isInteger(day_count) || day_count < 0)) {
    return fail(400, "invalid_day_count", "day_count must be a non-negative integer");
  }
  for (const [key, value] of [["live_start", live_start], ["last_update_date", last_update_date]] as const) {
    if (value != null && !DATE_RE.test(String(value))) {
      return fail(400, `invalid_${key}`, `${key} must be YYYY-MM-DD`);
    }
  }
  if (cov_source != null && typeof cov_source !== "string") {
    return fail(400, "invalid_cov_source", "cov_source must be a string");
  }

  let weightsText: string | null = null;
  if (weights_json != null) {
    weightsText = typeof weights_json === "string" ? weights_json : JSON.stringify(weights_json);
  }

  const current = await env.DB.prepare("SELECT * FROM strategy_state WHERE run_id = ?").bind(run_id).first();
  const merged = {
    day_count: day_count == null ? Number(current?.day_count ?? 0) : day_count,
    live_start: live_start == null ? (current?.live_start ?? null) : String(live_start),
    last_update_date: last_update_date == null ? (current?.last_update_date ?? null) : String(last_update_date),
    cov_source: cov_source == null ? (current?.cov_source ?? null) : cov_source,
    weights_json: weightsText == null ? (current?.weights_json ?? null) : weightsText,
  };
  const now = nowIso();

  await env.DB.prepare(
    `INSERT INTO strategy_state (run_id, day_count, live_start, last_update_date, cov_source, weights_json, updated_at)
     VALUES (?, ?, ?, ?, ?, ?, ?)
     ON CONFLICT(run_id) DO UPDATE SET
       day_count = excluded.day_count,
       live_start = excluded.live_start,
       last_update_date = excluded.last_update_date,
       cov_source = excluded.cov_source,
       weights_json = excluded.weights_json,
       updated_at = excluded.updated_at`,
  )
    .bind(
      run_id, merged.day_count, merged.live_start, merged.last_update_date,
      merged.cov_source, merged.weights_json, now,
    )
    .run();

  return json({ status: "ok", run_id, strategy_state: { ...merged, updated_at: now } });
}

/** POST /api/v1/plans —— 存完整调仓计划 JSON（`plan_id` 主键，重复即幂等，§7.2）。 */
async function createPlan(request: Request, env: Env): Promise<Response> {
  const body = await readJson(request);
  if (!body || typeof body !== "object") return fail(400, "invalid_body", "request body must be JSON");
  const { plan_id, run_id, as_of, triggered, max_deviation, plan_json } = body;

  if (typeof plan_id !== "string" || !ID_RE.test(plan_id)) {
    return fail(400, "invalid_plan_id", "plan_id must match [A-Za-z0-9_.:-]{1,128}");
  }
  if (typeof run_id !== "string" || !ID_RE.test(run_id)) {
    return fail(400, "invalid_run_id", "run_id must match [A-Za-z0-9_.:-]{1,128}");
  }
  if (typeof as_of !== "string" || as_of.trim() === "" || as_of.length > 64) {
    return fail(400, "invalid_as_of", "as_of must be a non-empty string (ISO8601)");
  }
  if (plan_json == null) return fail(400, "invalid_plan_json", "plan_json is required");
  if (max_deviation != null && !isNumeric(String(max_deviation))) {
    return fail(400, "invalid_max_deviation", "max_deviation must be a numeric string");
  }

  const planText = typeof plan_json === "string" ? plan_json : JSON.stringify(plan_json);
  const now = nowIso();
  const res = await env.DB.prepare(
    `INSERT OR IGNORE INTO rebalance_plans
       (plan_id, run_id, as_of, triggered, max_deviation, plan_json, created_at)
     VALUES (?, ?, ?, ?, ?, ?, ?)`,
  )
    .bind(
      plan_id, run_id, as_of, triggered ? 1 : 0,
      max_deviation == null ? null : String(max_deviation), planText, now,
    )
    .run();

  const applied = (res.meta?.changes ?? 0) > 0;
  return json({ status: applied ? "ok" : "duplicate", applied, plan_id, run_id });
}

/** GET /api/v1/corporate-actions?run_id=&ex_date= —— 读复权事件与核对状态（§3.5 / §10.6）。 */
async function getCorporateActions(url: URL, env: Env): Promise<Response> {
  const runId = url.searchParams.get("run_id");
  if (!runId) return fail(400, "missing_run_id", "run_id query parameter required");
  const exDate = url.searchParams.get("ex_date");
  if (exDate != null && !DATE_RE.test(exDate)) {
    return fail(400, "invalid_ex_date", "ex_date must be YYYY-MM-DD");
  }
  const sql = exDate
    ? "SELECT * FROM corporate_actions WHERE run_id = ? AND ex_date = ? ORDER BY code"
    : "SELECT * FROM corporate_actions WHERE run_id = ? ORDER BY ex_date, code";
  const stmt = exDate ? env.DB.prepare(sql).bind(runId, exDate) : env.DB.prepare(sql).bind(runId);
  const { results } = await stmt.all();
  return json({ corporate_actions: results ?? [] });
}

/**
 * POST /api/v1/corporate-actions —— 登记 / 确认复权事件（§3.5 / §8）。
 *
 * - `actions`：登记检测到的事件（按 `run_id + code + ex_date` 幂等 upsert，状态默认 `pending`）；
 * - `confirm`：把已核对事件置为 `confirmed` 并记 `confirmed_at`。
 */
async function postCorporateActions(request: Request, env: Env): Promise<Response> {
  const body = await readJson(request);
  if (!body || typeof body !== "object") return fail(400, "invalid_body", "request body must be JSON");
  const { run_id, actions, confirm, status } = body;

  if (typeof run_id !== "string" || !ID_RE.test(run_id)) {
    return fail(400, "invalid_run_id", "run_id must match [A-Za-z0-9_.:-]{1,128}");
  }
  const defaultStatus = status == null ? "pending" : String(status);
  if (!ACTION_STATUSES.has(defaultStatus)) {
    return fail(400, "invalid_status", "status must be pending or confirmed");
  }
  if (actions != null && !Array.isArray(actions)) {
    return fail(400, "invalid_actions", "actions must be an array");
  }
  if (confirm != null && !Array.isArray(confirm)) {
    return fail(400, "invalid_confirm", "confirm must be an array");
  }

  const now = nowIso();
  const statements: D1PreparedStatement[] = [];

  for (const a of actions ?? []) {
    if (!a || typeof a !== "object") return fail(400, "invalid_actions", "each action must be an object");
    const { code, ex_date, kind, cash_per_share, ratio, expected_qty } = a;
    if (typeof code !== "string" || !CODE_RE.test(code)) {
      return fail(400, "invalid_code", `action.code must be a 6-digit XSHG/XSHE code: ${code}`);
    }
    if (!DATE_RE.test(String(ex_date))) {
      return fail(400, "invalid_ex_date", "action.ex_date must be YYYY-MM-DD");
    }
    if (typeof kind !== "string" || !ACTION_KINDS.has(kind)) {
      return fail(400, "invalid_kind", "action.kind must be dividend or split");
    }
    if (kind === "dividend" && !isNumeric(String(cash_per_share))) {
      return fail(400, "invalid_cash_per_share", "dividend action requires numeric cash_per_share");
    }
    if (kind === "split" && !isNumeric(String(ratio))) {
      return fail(400, "invalid_ratio", "split action requires numeric ratio");
    }
    if (expected_qty != null && (!isInteger(expected_qty) || expected_qty < 0)) {
      return fail(400, "invalid_expected_qty", "expected_qty must be a non-negative integer");
    }

    const actionId = `${run_id}:${code}:${String(ex_date)}`;
    statements.push(
      env.DB.prepare(
        `INSERT INTO corporate_actions
           (action_id, run_id, code, ex_date, kind, cash_per_share, ratio, expected_qty, status, confirmed_at, created_at)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
         ON CONFLICT(run_id, code, ex_date) DO UPDATE SET
           kind = excluded.kind,
           cash_per_share = excluded.cash_per_share,
           ratio = excluded.ratio,
           expected_qty = excluded.expected_qty,
           status = excluded.status,
           confirmed_at = excluded.confirmed_at`,
      ).bind(
        actionId, run_id, code, String(ex_date), kind,
        cash_per_share == null ? null : String(cash_per_share),
        ratio == null ? null : String(ratio),
        expected_qty == null ? null : expected_qty,
        defaultStatus,
        defaultStatus === "confirmed" ? now : null,
        now,
      ),
    );
  }

  for (const c of confirm ?? []) {
    if (!c || typeof c !== "object" || typeof c.code !== "string" || !CODE_RE.test(c.code) || !DATE_RE.test(String(c.ex_date))) {
      return fail(400, "invalid_confirm", "each confirm entry needs a valid code and ex_date");
    }
    statements.push(
      env.DB.prepare(
        `UPDATE corporate_actions SET status = 'confirmed', confirmed_at = ?
         WHERE run_id = ? AND code = ? AND ex_date = ?`,
      ).bind(now, run_id, c.code, String(c.ex_date)),
    );
  }

  if (statements.length === 0) {
    return fail(400, "empty_request", "provide actions and/or confirm");
  }

  try {
    await env.DB.batch(statements);
  } catch (e) {
    return fail(500, "corporate_actions_write_failed", e instanceof Error ? e.message : String(e));
  }

  return json({
    status: "ok",
    run_id,
    registered: (actions ?? []).length,
    confirmed: (confirm ?? []).length,
  });
}

// ---------------------------------------------------------------------------
// 路由
// ---------------------------------------------------------------------------

export default {
  async fetch(request: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
    const url = new URL(request.url);
    const path = url.pathname.replace(/\/+$/, "") || "/";
    const method = request.method.toUpperCase();

    if (path === "/health" || path === "/api/v1/health") {
      return json({ status: "ok", service: SERVICE, time: new Date().toISOString() });
    }

    if (!path.startsWith("/api/v1/")) {
      return fail(404, "not_found", `no route for ${method} ${path}`);
    }

    if (!authorize(request, env)) {
      return fail(401, "unauthorized", "invalid or missing bearer token");
    }

    let response: Response;
    const completeMatch = path.match(/^\/api\/v1\/runs\/([^/]+)\/complete$/);
    const failMatch = path.match(/^\/api\/v1\/runs\/([^/]+)\/fail$/);
    const runMatch = path.match(/^\/api\/v1\/runs\/([^/]+)$/);

    if (path === "/api/v1/runs" && method === "POST") {
      response = await createRun(request, env);
    } else if (completeMatch && method === "POST") {
      response = await completeRun(decodeURIComponent(completeMatch[1]), env);
    } else if (failMatch && method === "POST") {
      response = await failRun(decodeURIComponent(failMatch[1]), request, env);
    } else if (runMatch && method === "GET") {
      response = await getRun(decodeURIComponent(runMatch[1]), env);
    } else if (path === "/api/v1/trades" && method === "POST") {
      response = await syncTrade(request, env);
    } else if (path === "/api/v1/account" && method === "GET") {
      response = await getAccount(url, env);
    } else if (path === "/api/v1/positions" && method === "GET") {
      response = await getPositions(url, env);
    } else if (path === "/api/v1/daily-assets" && method === "POST") {
      response = await syncDailyAsset(request, env);
    } else if (path === "/api/v1/daily-assets" && method === "GET") {
      response = await getDailyAssets(url, env);
    } else if (path === "/api/v1/rebalance-logs" && method === "POST") {
      response = await syncRebalanceLog(request, env);
    } else if (path === "/api/v1/positions/update" && method === "POST") {
      response = await updatePositions(request, env);
    } else if (path === "/api/v1/strategy-state" && method === "GET") {
      response = await getStrategyState(url, env);
    } else if (path === "/api/v1/strategy-state" && method === "POST") {
      response = await putStrategyState(request, env);
    } else if (path === "/api/v1/plans" && method === "POST") {
      response = await createPlan(request, env);
    } else if (path === "/api/v1/corporate-actions" && method === "GET") {
      response = await getCorporateActions(url, env);
    } else if (path === "/api/v1/corporate-actions" && method === "POST") {
      response = await postCorporateActions(request, env);
    } else {
      response = fail(404, "not_found", `no route for ${method} ${path}`);
    }

    // 审计日志（不阻塞响应）
    ctx.waitUntil(
      logSync(env, {
        run_id: url.searchParams.get("run_id"),
        endpoint: path,
        method,
        status: response.status < 400 ? "ok" : "error",
        http_status: response.status,
      }),
    );

    return response;
  },
};
