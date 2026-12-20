import {
  Activity,
  AlertTriangle,
  Clock,
  Coins,
  Database,
  HardDriveDownload,
  RefreshCw,
  RotateCcw,
} from "lucide-react";
import { TraceHistory } from "./TraceHistory";
import { formatMicro, PHASE_LABELS } from "../format";
import type { BudgetState, PriceBook, RunEvent, RunPhase, TelemetryResponse } from "../types";

interface TelemetryPanelProps {
  runId: string;
  focus: string;
  onEvidence: (id: string) => void;
  onClear: () => void;
  budget: BudgetState;
  priceBook: PriceBook;
  telemetry: TelemetryResponse | null;
  events: RunEvent[];
  loading: boolean;
  onRefresh: () => void;
}

export function TelemetryPanel({
  runId, focus, onEvidence, onClear,
  budget,
  priceBook,
  telemetry,
  events,
  loading,
  onRefresh,
}: TelemetryPanelProps) {
  const effectiveBudget = telemetry?.budget || budget;
  const totalCost =
    telemetry?.total_cost_micro ?? telemetry?.spent_micro ?? effectiveBudget.spent_micro;

  // Compute or read token cache breakdown: ΣH / Σ(H + M)
  const fallbackSettled = [...new Map(events.filter(
    (e) => e.type === "ATTEMPT_SETTLED" || e.type === "ATTEMPT_USAGE_UNKNOWN",
  ).map(e => [e.attempt_id ?? e.seq, e])).values()];
  let hitTokens = telemetry?.tokens?.hit_tokens ?? telemetry?.hit_tokens ?? 0;
  let missTokens = telemetry?.tokens?.miss_tokens ?? telemetry?.miss_tokens ?? 0;
  let outputTokens = telemetry?.tokens?.output_tokens ?? telemetry?.output_tokens ?? 0;

  if (telemetry == null && fallbackSettled.length > 0) {
    for (const item of fallbackSettled) {
      const usage = item.usage as Record<string, unknown> | undefined;
      if (usage?.known && item.type === "ATTEMPT_SETTLED") {
        hitTokens += Number(usage.hit_tokens || 0);
        missTokens += Number(usage.miss_tokens || 0);
        outputTokens += Number(usage.output_tokens || 0);
      }
    }
  }

  const totalInputTokens = hitTokens + missTokens;
  const cacheHitRate =
    telemetry?.cache_hit_rate !== undefined
      ? telemetry.cache_hit_rate
      : totalInputTokens > 0
        ? hitTokens / totalInputTokens
        : null;

  const attempts: Array<Record<string, unknown>> =
    telemetry?.attempts ??
    fallbackSettled.map((e) => ({
      seq: e.seq,
      attempt_id: e.attempt_id,
      worker_id: e.worker_id,
      spent_micro: e.spent_micro,
      usage: e.usage,
      known: e.type === "ATTEMPT_SETTLED",
    }));

  const offloads =
    telemetry?.offloads ?? events.filter((e) => e.type === "ARTIFACT_OFFLOADED");
  const resets = telemetry?.resets ?? events.filter((e) => e.type === "CONTEXT_RESET");
  const unknownAlerts =
    telemetry?.unknown_usage_alerts ??
    events.filter((e) => e.type === "ATTEMPT_USAGE_UNKNOWN");
  const phaseDurations = telemetry?.phase_durations_ms || {};

  const spentPct =
    effectiveBudget.budget_micro > 0
      ? Math.min(100, (effectiveBudget.spent_micro / effectiveBudget.budget_micro) * 100)
      : 0;
  const reservedPct =
    effectiveBudget.budget_micro > 0
      ? Math.min(
          100 - spentPct,
          (effectiveBudget.reserved_micro / effectiveBudget.budget_micro) * 100,
        )
      : 0;

  const maxPhaseMs = Math.max(1, ...Object.values(phaseDurations).map((v) => Number(v) || 0));

  return (
    <div className="space-y-5" data-testid="telemetry-tab-content">
      {/* Top KPI Cards */}
      <div className="flex items-center justify-between">
        <div>
          <h2 className="text-base font-semibold text-stone-900 dark:text-zinc-100">
            运行轨迹与费用
          </h2>
          <p className="text-xs text-stone-500 dark:text-zinc-400">
            锁定单价快照 <code className="font-mono">{priceBook.version}</code>（命中{" "}
            {priceBook.p_hit.toLocaleString("zh-CN")} / 未命中{" "}
            {priceBook.p_miss.toLocaleString("zh-CN")} / 输出{" "}
            {priceBook.p_out.toLocaleString("zh-CN")} 微元/百万 Token）
          </p>
        </div>
        <button
          type="button"
          data-testid="refresh-telemetry-btn"
          onClick={onRefresh}
          className="inline-flex items-center gap-1.5 rounded-xl border border-stone-300 bg-white px-3 py-1.5 text-xs font-medium text-stone-700 hover:bg-stone-50 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
          <span>刷新指标</span>
        </button>
      </div>

      <TraceHistory key={runId} runId={runId} focus={focus} live={events} onEvidence={onEvidence} onClear={onClear} />
      {telemetry?.breakdown?.length ? (
        <div className="overflow-x-auto rounded-xl border border-stone-200 p-3 text-xs dark:border-zinc-800">
          <table className="w-full text-right">
            <thead><tr><th className="text-left">阶段 / 快照</th><th>请求</th><th>Token</th>
              <th>实测</th><th>估算</th><th>在途</th></tr></thead>
            <tbody>{telemetry.breakdown.map(row => <tr key={row.phase + row.snapshot_id}>
              <td className="py-1 text-left">{row.phase} · {row.snapshot_id === "shared" ? "共享" : row.snapshot_id.slice(0,8)}</td>
              <td>{row.requests}</td><td>{row.tokens}</td><td>{formatMicro(row.measured_micro)}</td>
              <td>{formatMicro(row.estimated_micro)}</td><td>{formatMicro(row.reserved_micro)}</td>
            </tr>)}</tbody>
          </table>
        </div>
      ) : null}
      {/* Unknown Usage Alerts Banner */}
      {unknownAlerts.length > 0 && (
        <div
          data-testid="telemetry-unknown-usage-alert"
          className="rounded-2xl border border-amber-300 bg-amber-50/90 p-4 text-xs text-amber-950 dark:border-amber-800 dark:bg-amber-950/50 dark:text-amber-100"
        >
          <div className="flex items-center gap-2 font-semibold">
            <AlertTriangle className="h-4 w-4 text-amber-600" />
            <span>
              检测到 {unknownAlerts.length} 次上游流中断保守结算（usage.known = false）
            </span>
          </div>
          <p className="mt-1 text-[11px] opacity-90">
            缺失终态用量字段的请求已按本地保守估算输入全额未命中（p_miss）加已接收/保底输出自动结转微元账本，预算池零锁死。
          </p>
          <div className="mt-2 space-y-1 font-mono text-[11px]">
            {unknownAlerts.map((alert, idx) => (
              <div
                key={idx}
                className="rounded-lg border border-amber-200 bg-white/80 px-2.5 py-1 dark:border-amber-900 dark:bg-zinc-900/80"
              >
                attempt {String(alert.attempt_id || "").slice(0, 10)} · worker{" "}
                {String(alert.worker_id || "").slice(0, 10)} · 保守结转{" "}
                {formatMicro(Number(alert.spent_micro || 0))}
              </div>
            ))}
          </div>
        </div>
      )}

      {/* 3 Core Cards: Micro Budget, Prefix Cache Hit Rate, Token Watermark */}
      <div className="grid gap-4 md:grid-cols-3">
        {/* Card 1: Integer Micro Budget */}
        <div
          data-testid="telemetry-budget-card"
          className="rounded-2xl border border-stone-200 bg-white p-4 shadow-xs dark:border-zinc-800 dark:bg-zinc-900"
        >
          <div className="flex items-center gap-2 text-xs font-medium text-stone-500 dark:text-zinc-400">
            <Coins className="h-4 w-4 text-teal-600" />
            <span>整数微元预算消耗水位</span>
          </div>
          <div
            data-testid="telemetry-total-cost"
            className="mt-2 text-lg font-bold text-stone-900 dark:text-zinc-100"
          >
            {formatMicro(totalCost)}
          </div>
          <div className="mt-2 h-2.5 w-full overflow-hidden rounded-full bg-stone-100 dark:bg-zinc-800">
            <div className="flex h-full">
              <div
                style={{ width: `${spentPct}%` }}
                className="bg-teal-600 transition-all"
                title="已花费"
              />
              <div
                style={{ width: `${reservedPct}%` }}
                className="bg-amber-400 transition-all"
                title="在途预留"
              />
            </div>
          </div>
          <dl className="mt-2.5 grid grid-cols-2 gap-y-1 text-[11px] text-stone-600 dark:text-zinc-400">
            <dt>已花费：</dt>
            <dd data-testid="telemetry-spent-micro" className="text-right font-mono">
              {effectiveBudget.spent_micro.toLocaleString("zh-CN")} 微元
            </dd>
            <dt>预留冻结：</dt>
            <dd data-testid="telemetry-reserved-micro" className="text-right font-mono">
              {effectiveBudget.reserved_micro.toLocaleString("zh-CN")} 微元
            </dd>
            {effectiveBudget.verify_floor_micro + effectiveBudget.synthesize_floor_micro > 0 && <>
            <dt>旧版核验/综合保底：</dt>
            <dd className="text-right font-mono">
              {(
                effectiveBudget.verify_floor_micro + effectiveBudget.synthesize_floor_micro
              ).toLocaleString("zh-CN")}{" "}
              微元
            </dd>
            </>}
            <dt>总预算上限：</dt>
            <dd data-testid="telemetry-limit-micro" className="text-right font-mono font-semibold">
              {effectiveBudget.budget_micro.toLocaleString("zh-CN")} 微元
            </dd>
          </dl>
        </div>

        {/* Card 2: Observed Prefix Cache Hit Rate */}
        <div
          data-testid="telemetry-cache-card"
          className="rounded-2xl border border-stone-200 bg-white p-4 shadow-xs dark:border-zinc-800 dark:bg-zinc-900"
        >
          <div className="flex items-center gap-2 text-xs font-medium text-stone-500 dark:text-zinc-400">
            <Database className="h-4 w-4 text-indigo-600" />
            <span>观测前缀缓存命中率 ΣH / Σ(H + M)</span>
          </div>
          <div
            data-testid="telemetry-cache-hit-rate"
            className="mt-2 text-lg font-bold text-stone-900 dark:text-zinc-100"
          >
            {cacheHitRate !== null ? `${(cacheHitRate * 100).toFixed(1)}%` : "暂无输入样本"}
          </div>
          <dl className="mt-3 grid grid-cols-2 gap-y-1 text-[11px] text-stone-600 dark:text-zinc-400">
            <dt>命中输入 (ΣH)：</dt>
            <dd data-testid="telemetry-hit-tokens" className="text-right font-mono">
              {hitTokens.toLocaleString("zh-CN")}
            </dd>
            <dt>未命中输入 (ΣM)：</dt>
            <dd data-testid="telemetry-miss-tokens" className="text-right font-mono">
              {missTokens.toLocaleString("zh-CN")}
            </dd>
            <dt>模型输出 (ΣO)：</dt>
            <dd data-testid="telemetry-output-tokens" className="text-right font-mono">
              {outputTokens.toLocaleString("zh-CN")}
            </dd>
            <dt>累计输入 (H + M)：</dt>
            <dd className="text-right font-mono font-semibold">
              {totalInputTokens.toLocaleString("zh-CN")}
            </dd>
          </dl>
        </div>

        {/* Card 3: Token Quota & Governance Counts */}
        <div className="rounded-2xl border border-stone-200 bg-white p-4 shadow-xs dark:border-zinc-800 dark:bg-zinc-900">
          <div className="flex items-center gap-2 text-xs font-medium text-stone-500 dark:text-zinc-400">
            <Activity className="h-4 w-4 text-emerald-600" />
            <span>上下文治理与请求统计</span>
          </div>
          <div className="mt-2 text-lg font-bold text-stone-900 dark:text-zinc-100">
            {attempts.length} 次模型尝试
          </div>
          <dl className="mt-3 grid grid-cols-2 gap-y-1 text-[11px] text-stone-600 dark:text-zinc-400">
            <dt>累计消耗 Token：</dt>
            <dd className="text-right font-mono">
              {effectiveBudget.spent_tokens.toLocaleString("zh-CN")} /{" "}
              {effectiveBudget.token_limit.toLocaleString("zh-CN")}
            </dd>
            <dt>外部落盘 Offload：</dt>
            <dd data-testid="telemetry-offload-count" className="text-right font-mono">
              {offloads.length} 次
            </dd>
            <dt>安全点 Reset：</dt>
            <dd data-testid="telemetry-reset-count" className="text-right font-mono">
              {resets.length} 次
            </dd>
            <dt>保守结算告警：</dt>
            <dd data-testid="telemetry-unknown-count" className="text-right font-mono">
              {unknownAlerts.length} 次
            </dd>
          </dl>
        </div>
      </div>

      {/* Phase Duration Distribution */}
      <section
        data-testid="telemetry-phase-durations"
        className="rounded-2xl border border-stone-200 bg-white p-4 shadow-xs dark:border-zinc-800 dark:bg-zinc-900"
      >
        <div className="mb-3 flex items-center gap-2 text-xs font-semibold text-stone-800 dark:text-zinc-200">
          <Clock className="h-4 w-4 text-stone-500" />
          <span>各阶段耗时分布</span>
        </div>
        {Object.keys(phaseDurations).length > 0 ? (
          <div className="space-y-2">
            {Object.entries(phaseDurations).map(([phase, ms]) => {
              const valueMs = Math.max(0, Number(ms) || 0);
              const pct = Math.min(100, (valueMs / maxPhaseMs) * 100);
              const label = PHASE_LABELS[phase as RunPhase] || phase;
              return (
                <div key={phase} className="grid grid-cols-12 items-center gap-2 text-xs">
                  <span className="col-span-3 truncate text-stone-600 dark:text-zinc-400">
                    {label} ({phase})
                  </span>
                  <div className="col-span-7 h-2 overflow-hidden rounded-full bg-stone-100 dark:bg-zinc-800">
                    <div
                      style={{ width: `${pct}%` }}
                      className="h-full rounded-full bg-teal-600/85"
                    />
                  </div>
                  <span className="col-span-2 text-right font-mono text-[11px] text-stone-700 dark:text-zinc-300">
                    {valueMs.toLocaleString("zh-CN")} ms
                  </span>
                </div>
              );
            })}
          </div>
        ) : (
          <p className="text-xs text-stone-500 dark:text-zinc-400">
            阶段流转进行中，耗时统计将随事件实时更新。
          </p>
        )}
      </section>

      {/* Offloads & Checkpoint Resets Governance Lists */}
      <div className="grid gap-4 lg:grid-cols-2">
        <section
          data-testid="telemetry-offloads-list"
          className="rounded-2xl border border-stone-200 bg-white p-4 shadow-xs dark:border-zinc-800 dark:bg-zinc-900"
        >
          <div className="mb-2.5 flex items-center gap-2 text-xs font-semibold text-stone-800 dark:text-zinc-200">
            <HardDriveDownload className="h-4 w-4 text-sky-600" />
            <span>大输出外部落盘明细（Offload · {offloads.length}）</span>
          </div>
          {offloads.length > 0 ? (
            <div className="max-h-56 space-y-1.5 overflow-y-auto text-xs">
              {offloads.map((item, idx) => (
                <div
                  key={idx}
                  className="rounded-xl border border-stone-200/80 bg-stone-50/70 px-3 py-2 font-mono text-[11px] dark:border-zinc-800 dark:bg-zinc-950/60"
                >
                  <div className="flex items-center justify-between">
                    <span className="font-semibold text-sky-800 dark:text-sky-300">
                      工具 {String(item.tool || "read")}
                    </span>
                    <span>
                      原始字节 {Number(item.original_bytes || 0).toLocaleString("zh-CN")} B
                    </span>
                  </div>
                  <div className="mt-0.5 truncate text-stone-500 dark:text-zinc-400">
                    handle {String(item.handle_id || "").slice(0, 16)} · snapshot{" "}
                    {String(item.snapshot_id || item.worker_id || "").slice(0, 12)}
                  </div>
                </div>
              ))}
            </div>
          ) : (
            <p className="text-xs text-stone-500 dark:text-zinc-400">
              当前无超过内联阈值（120 行 / 6 KB / 40 条）的大输出外部落盘。
            </p>
          )}
        </section>

        <section
          data-testid="telemetry-resets-list"
          className="rounded-2xl border border-stone-200 bg-white p-4 shadow-xs dark:border-zinc-800 dark:bg-zinc-900"
        >
          <div className="mb-2.5 flex items-center gap-2 text-xs font-semibold text-stone-800 dark:text-zinc-200">
            <RotateCcw className="h-4 w-4 text-purple-600" />
            <span>安全点上下文重置明细（Checkpoint Reset · {resets.length}）</span>
          </div>
          {resets.length > 0 ? (
            <div className="max-h-56 space-y-1.5 overflow-y-auto text-xs">
              {resets.map((item, idx) => (
                <div
                  key={idx}
                  className="rounded-xl border border-stone-200/80 bg-stone-50/70 px-3 py-2 font-mono text-[11px] dark:border-zinc-800 dark:bg-zinc-950/60"
                >
                  <div className="flex items-center justify-between">
                    <span className="font-semibold text-purple-800 dark:text-purple-300">
                      Epoch #{String(item.context_epoch ?? 1)} · {String(item.reason || "structured")}
                    </span>
                    <span>
                      {item.fallback ? "零 LLM 确定性投影兜底" : "结构化摘要收束"}
                    </span>
                  </div>
                  <div className="mt-0.5 text-stone-500 dark:text-zinc-400">
                    worker {String(item.worker_id || "").slice(0, 12)} · 保留最近协议项{" "}
                    {String(item.retained_protocol_items ?? 0)} 条
                  </div>
                </div>
              ))}
            </div>
          ) : (
            <p className="text-xs text-stone-500 dark:text-zinc-400">
              当前尚未触发安全点 Checkpoint 上下文重置。
            </p>
          )}
        </section>
      </div>

      {/* Model Attempts Timeline Table */}
      <section
        data-testid="telemetry-attempts-table"
        className="rounded-2xl border border-stone-200 bg-white p-4 shadow-xs dark:border-zinc-800 dark:bg-zinc-900"
      >
        <div className="mb-3 text-xs font-semibold text-stone-800 dark:text-zinc-200">
          模型请求尝试逐笔账本（Attempts · {attempts.length}）
        </div>
        {attempts.length > 0 ? (
          <div className="overflow-x-auto">
            <table className="w-full border-collapse text-left font-mono text-[11px]">
              <thead>
                <tr className="border-b border-stone-200 text-stone-500 dark:border-zinc-800 dark:text-zinc-400">
                  <th className="py-1.5 pr-3">Attempt ID</th>
                  <th className="py-1.5 pr-3">Worker</th>
                  <th className="py-1.5 pr-3">命中 H</th>
                  <th className="py-1.5 pr-3">未命中 M</th>
                  <th className="py-1.5 pr-3">输出 O</th>
                  <th className="py-1.5 pr-3">结算微元</th>
                  <th className="py-1.5">用量状态</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-stone-100 dark:divide-zinc-800/70">
                {attempts.map((att, idx) => {
                  const usage = (att.usage as Record<string, unknown> | undefined) || {};
                  const known =
                    typeof usage.known === "boolean"
                      ? usage.known
                      : typeof att.known === "boolean"
                        ? att.known
                        : true;
                  const h = Number(usage.hit_tokens ?? att.hit_tokens ?? 0);
                  const m = Number(usage.miss_tokens ?? att.miss_tokens ?? 0);
                  const o = Number(usage.output_tokens ?? att.output_tokens ?? 0);
                  const cost = Number(att.spent_micro ?? 0);
                  return (
                    <tr
                      key={String(att.attempt_id || idx)}
                      className={!known ? "bg-amber-50/70 dark:bg-amber-950/30" : ""}
                    >
                      <td className="py-1.5 pr-3">
                        {String(att.attempt_id || att.id || "").slice(0, 10)}
                      </td>
                      <td className="py-1.5 pr-3">
                        {String(att.worker_id || "").slice(0, 12)}
                      </td>
                      <td className="py-1.5 pr-3">{h}</td>
                      <td className="py-1.5 pr-3">{m}</td>
                      <td className="py-1.5 pr-3">{o}</td>
                      <td className="py-1.5 pr-3 font-semibold">{cost}</td>
                      <td className="py-1.5">
                        {att.usage === null ? "在途" : known ? (
                          <span className="text-emerald-700 dark:text-emerald-400">
                            精确结算
                          </span>
                        ) : (
                          <span className="font-semibold text-amber-800 dark:text-amber-300">
                            断流保守估算
                          </span>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="text-xs text-stone-500 dark:text-zinc-400">暂无已结算模型调用记录。</p>
        )}
      </section>
    </div>
  );
}
