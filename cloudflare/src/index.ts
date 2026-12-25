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
