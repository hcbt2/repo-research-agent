import {
  AlertCircle,
  Award,
  CheckCircle2,
  FileCode2,
  GitCommitHorizontal,
  Scale,
  XCircle,
} from "lucide-react";
import { resolveCoverageBadge, shortEvidenceTag } from "../format";
import type { PlanSnapshot, RubricItem, RunReport, VerdictRecord } from "../types";

interface MatrixReportViewProps {
  report: RunReport;
  onTrace: (id: string) => void;
  onOpenEvidence: (evidenceId: string) => void;
}

export function MatrixReportView({ onTrace, report, onOpenEvidence }: MatrixReportViewProps) {
  // Ensure AnchorSnapshot is always pinned as the leftmost repository column
  const sortedRows = [...(report.matrix || [])].sort(
    (a, b) => Number(Boolean(b.snapshot.is_anchor)) - Number(Boolean(a.snapshot.is_anchor)),
  );

  const snapshotMap = new Map<string, PlanSnapshot>();
  for (const row of sortedRows) {
    snapshotMap.set(row.snapshot.snapshot_id, row.snapshot);
  }

  const rubrics: Array<{ id: string; isHard: boolean; description?: string }> = (() => {
    if (Array.isArray(report.structured_rubric) && report.structured_rubric.length > 0) {
      return report.structured_rubric.map((item: RubricItem) => ({
        id: item.id,
        isHard: item.kind === "HARD_CONSTRAINT",
        description: item.description,
      }));
    }
    const hardSet = new Set(
      Array.isArray(report.hard_constraints) ? report.hard_constraints : [],
    );
    const firstCells = Object.assign({}, ...sortedRows.map(row => row.cells));
    return Object.keys(firstCells).map((id) => ({
      id,
      isHard: hardSet.has(id),
    }));
  })();

  const coverageCounts = {
    UNRESOLVED: 0,
    EVIDENCED: 0,
    SKIM_ONLY: 0,
    BUDGET_EXHAUSTED: 0,
    ACQUISITION_FAILED: (report.import_failures || []).length,
  };
  for (const row of sortedRows) {
    const badge = resolveCoverageBadge(row.snapshot);
    coverageCounts[badge.kind] += 1;
  }

  return (
    <div className="space-y-6" data-testid="report-tab-content">
      {/* SECTION 1 (STRICTLY FIRST): Structured Comparison Matrix & Coverage */}
      <section
        data-testid="section-matrix-coverage"
        className="rounded-2xl border border-stone-200 bg-white p-5 shadow-xs dark:border-zinc-800 dark:bg-zinc-900"
      >
        <div className="flex flex-wrap items-start justify-between gap-3 border-b border-stone-200/80 pb-4 dark:border-zinc-800">
          <div>
            <h2 className="text-base font-semibold text-stone-900 dark:text-zinc-100">
              1. 结构化对比矩阵与证据覆盖度（Snapshot × Rubric）
            </h2>
            <p className="mt-0.5 text-xs text-stone-500 dark:text-zinc-400">
              点击任意 <code className="font-mono">[E-xxxxxx]</code> 引用标签即可打开只读源码抽屉核验原始行区间与字节哈希。
            </p>
          </div>

          {!report.plan_version && <span className="text-xs text-amber-700">历史报告 · 轨迹可能不完整</span>}
          {report.tasks && <span className="text-xs">
            已核验必答项 {report.tasks.filter(t => t.required && t.status === "SATISFIED").length}
            /{report.tasks.filter(t => t.required).length}
          </span>}
          <div className="flex flex-wrap items-center gap-1.5 text-xs">
            <span className="rounded-full border border-emerald-200 bg-emerald-50 px-2.5 py-0.5 font-medium text-emerald-900 dark:border-emerald-800/70 dark:bg-emerald-950/50 dark:text-emerald-300">
              已取证 {coverageCounts.EVIDENCED} · 待补证 {coverageCounts.UNRESOLVED}
            </span>
            <span className="rounded-full border border-sky-200 bg-sky-50 px-2.5 py-0.5 font-medium text-sky-900 dark:border-sky-800/70 dark:bg-sky-950/50 dark:text-sky-300">
              仅速览 {coverageCounts.SKIM_ONLY}
            </span>
            <span className="rounded-full border border-amber-200 bg-amber-50 px-2.5 py-0.5 font-medium text-amber-900 dark:border-amber-800/70 dark:bg-amber-950/50 dark:text-amber-300">
              预算不足 {coverageCounts.BUDGET_EXHAUSTED}
            </span>
            <span className="rounded-full border border-rose-200 bg-rose-50 px-2.5 py-0.5 font-medium text-rose-900 dark:border-rose-800/70 dark:bg-rose-950/50 dark:text-rose-300">
              获取失败 {coverageCounts.ACQUISITION_FAILED}
            </span>
          </div>
        </div>

        {/* Acquisition / Import Failures explicit cards */}
        {report.import_failures && report.import_failures.length > 0 && (
          <div
            data-testid="import-failures-list"
            className="mt-4 flex flex-wrap gap-2 rounded-xl border border-rose-200 bg-rose-50/60 p-3 dark:border-rose-900/60 dark:bg-rose-950/30"
          >
            {report.import_failures.map((item, idx) => {
              const name =
                item.repo_identity ||
                item.repository?.repo_identity ||
                (item.role === "ANCHOR" ? "基准项目 Anchor" : "候选仓库");
              return (
                <div
                  key={idx}
                  className="inline-flex items-center gap-2 rounded-lg border border-rose-200 bg-white px-2.5 py-1 text-xs dark:border-rose-800 dark:bg-zinc-900"
                >
                  <span className="rounded border border-rose-200 bg-rose-100 px-1.5 py-0.5 text-[10px] font-semibold text-rose-800 dark:border-rose-800 dark:bg-rose-950 dark:text-rose-300">
                    获取失败
                  </span>
                  <span className="font-mono font-semibold text-stone-800 dark:text-zinc-200">
                    {name}
                  </span>
                  <span className="text-stone-500 dark:text-zinc-400">{item.reason}</span>
                </div>
              );
            })}
          </div>
        )}

        {/* Matrix Table */}
        {sortedRows.length > 0 ? (
          <div className="mt-4 overflow-x-auto rounded-xl border border-stone-200 dark:border-zinc-800">
            <table
              data-testid="comparison-matrix-table"
              className="w-full min-w-[640px] border-collapse text-left text-xs"
            >
              <thead>
                <tr className="border-b border-stone-200 bg-stone-50 dark:border-zinc-800 dark:bg-zinc-950/80">
                  <th className="sticky left-0 z-10 w-44 border-r border-stone-200 bg-stone-50 p-3 font-semibold text-stone-700 dark:border-zinc-800 dark:bg-zinc-950 dark:text-zinc-300">
                    评估维度 Rubric
                  </th>
                  {sortedRows.map(({ snapshot }) => {
                    const badge = resolveCoverageBadge(snapshot);
                    const screening = report.candidate_screening?.[snapshot.snapshot_id];
                    return (
                      <th
                        key={snapshot.snapshot_id}
                        data-testid={
                          snapshot.is_anchor
                            ? "anchor-column-header"
                            : `repo-column-header-${snapshot.repo_identity}`
                        }
                        className={`min-w-[240px] border-r border-stone-200 p-3 align-top last:border-r-0 dark:border-zinc-800 ${
                          snapshot.is_anchor
                            ? "bg-indigo-50/70 dark:bg-indigo-950/30"
                            : ""
                        }`}
                      >
                        <div className="flex flex-wrap items-center gap-1.5">
                          {snapshot.is_anchor && (
                            <span className="rounded bg-indigo-600 px-1.5 py-0.5 text-[10px] font-semibold text-white">
                              基准参照列
                            </span>
                          )}
                          <span
                            data-testid={`coverage-badge-${snapshot.repo_identity}`}
                            className={`rounded border px-1.5 py-0.5 text-[10px] font-semibold ${badge.className}`}
                          >
                            {badge.label}
                          </span>
                          {screening?.status === "REJECTED" && (
                            <span className="rounded bg-rose-100 px-1.5 py-0.5 text-[10px] font-semibold text-rose-800 dark:bg-rose-950 dark:text-rose-300">
                              硬约束不符
                            </span>
                          )}
                          {screening?.status === "DOWNGRADED" && (
                            <span className="rounded bg-amber-100 px-1.5 py-0.5 text-[10px] font-medium text-amber-900 dark:bg-amber-950 dark:text-amber-300">
                              硬约束待核
                            </span>
                          )}
                        </div>
                        <div className="mt-1.5 font-mono text-xs font-bold text-stone-900 dark:text-zinc-100">
                          {snapshot.repo_identity}
                        </div>
                        <div className="mt-0.5 inline-flex items-center gap-1 font-mono text-[11px] font-normal text-stone-500 dark:text-zinc-400">
                          <GitCommitHorizontal className="h-3 w-3" />
                          <span>{snapshot.commit_sha.slice(0, 10)}</span>
                        </div>
                      </th>
                    );
                  })}
                </tr>
              </thead>

              <tbody className="divide-y divide-stone-200 dark:divide-zinc-800">
                {rubrics.map((rubric) => (
                  <tr key={rubric.id} className="align-top">
                    <td className="sticky left-0 z-10 border-r border-stone-200 bg-stone-50/95 p-3 dark:border-zinc-800 dark:bg-zinc-950/95">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-semibold text-stone-900 dark:text-zinc-100">
                          {rubric.id}
                        </span>
                        {rubric.isHard && (
                          <span className="rounded border border-rose-300 bg-rose-50 px-1.5 py-0.5 text-[10px] font-semibold text-rose-800 dark:border-rose-800 dark:bg-rose-950 dark:text-rose-300">
                            硬约束
                          </span>
                        )}
                      </div>
                      {rubric.description && (
                        <p className="mt-1 text-[11px] leading-snug text-stone-500 dark:text-zinc-400">
                          {rubric.description}
                        </p>
                      )}
                    </td>

                    {sortedRows.map(({ snapshot, cells }) => {
                      const cell = cells[rubric.id];
                      const task = report.tasks?.find(t =>
                        t.snapshot_id === snapshot.snapshot_id && t.dimension === rubric.id);
                      const blockers = task?.blocked_by?.map(id =>
                        report.tasks?.find(t => t.task_id === id)?.objective ?? id);
                      const claims = cell?.claims || [];
                      const unverifiedCount = cell?.unverified_claim_ids?.length || 0;
                      return (
                        <td
                          key={`${snapshot.snapshot_id}-${rubric.id}`}
                          className={`border-r border-stone-200 p-3 last:border-r-0 dark:border-zinc-800 ${
                            snapshot.is_anchor
                              ? "bg-indigo-50/25 dark:bg-indigo-950/10"
                              : ""
                          }`}
                        >
                          {claims.length > 0 ? (
                            <div className="space-y-2.5">
                              {claims.map((claim) => (
                                <div
                                  key={claim.claim_id}
                                  data-testid={`matrix-claim-${claim.claim_id}`}
                                  className="rounded-xl border border-stone-200/80 bg-stone-50/70 p-2.5 dark:border-zinc-800 dark:bg-zinc-950/60"
                                >
                                  <div className="mb-1 flex flex-wrap items-center gap-1">
                                    {claim.source === "SKIM" ? (
                                      <span
                                        data-testid="claim-origin-SKIM"
                                        className="rounded bg-sky-200/80 px-1.5 py-0.5 font-mono text-[10px] font-bold text-sky-950 dark:bg-sky-900/70 dark:text-sky-200"
                                      >
                                        SKIM
                                      </span>
                                    ) : (
                                      <span className="rounded bg-teal-100 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-teal-900 dark:bg-teal-950/70 dark:text-teal-300">
                                        DEEP
                                      </span>
                                    )}
                                    {claim.scope !== "LOCAL" && (
                                      <span className="rounded border border-stone-200 px-1.5 py-0.5 font-mono text-[10px] text-stone-600 dark:border-zinc-700 dark:text-zinc-400">
                                        {claim.scope}
                                      </span>
                                    )}
                                    {claim.constraint_status &&
                                      claim.constraint_status !== "UNKNOWN" && (
                                        <span
                                          className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${
                                            claim.constraint_status === "MET"
                                              ? "bg-emerald-100 text-emerald-900 dark:bg-emerald-950 dark:text-emerald-300"
                                              : "bg-rose-100 text-rose-900 dark:bg-rose-950 dark:text-rose-300"
                                          }`}
                                        >
                                          {claim.constraint_status === "MET"
                                            ? "满足约束"
                                            : "违反约束"}
                                        </span>
                                      )}
                                    {claim.inherited_from_claim_id && (
                                      <span className="rounded bg-purple-100 px-1.5 py-0.5 text-[10px] text-purple-900 dark:bg-purple-950/70 dark:text-purple-300">
                                        跨版本沿用
                                      </span>
                                    )}
                                  </div>

                                  {/* Pure escaped plain text statement */}
                                  <p className="leading-relaxed text-stone-800 dark:text-zinc-200">
                                    {claim.statement}
                                    <button className="ml-2 text-xs text-teal-700 underline" data-testid="claim-trace"
                                      onClick={() => onTrace(claim.claim_id)}>查看执行轨迹</button>
                                  </p>

                                  {/* Evidence citation pills */}
                                  <div className="mt-2 flex flex-wrap gap-1">
                                    {claim.evidence_ids.map((evId) => {
                                      const evMeta = report.evidence?.[evId];
                                      return (
                                        <button
                                          key={evId}
                                          type="button"
                                          data-testid={`evidence-pill-${evId}`}
                                          onClick={() => onOpenEvidence(evId)}
                                          title={
                                            evMeta
                                              ? `${evMeta.path}:${evMeta.start_line}-${evMeta.end_line}`
                                              : evId
                                          }
                                          className="inline-flex items-center gap-1 rounded-md border border-teal-300 bg-white px-2 py-0.5 font-mono text-[11px] font-semibold text-teal-800 transition hover:bg-teal-50 dark:border-teal-800 dark:bg-zinc-900 dark:text-teal-300 dark:hover:bg-teal-950/60"
                                        >
                                          <FileCode2 className="h-3 w-3" />
                                          <span>[{shortEvidenceTag(evId)}]</span>
                                          {evMeta && (
                                            <span className="max-w-[120px] truncate font-normal text-stone-500 dark:text-zinc-400">
                                              {evMeta.path}:L{evMeta.start_line}
                                            </span>
                                          )}
                                        </button>
                                      );
                                    })}
                                  </div>
                                </div>
                              ))}
                            </div>
                          ) : (
                            <div className="rounded-lg border border-dashed border-stone-200 p-2.5 text-[11px] text-stone-400 dark:border-zinc-800 dark:text-zinc-500">
                              {!cell ? "不适用" : report.tasks?.some(t => t.snapshot_id === snapshot.snapshot_id
                                && t.dimension === rubric.id && t.status === "BLOCKED")
                                ? "前置任务未完成" : unverifiedCount ? "未证实" : "未答"} · 不推定缺少该特性
                              {cell?.unverified_claim_ids.map(id => <button key={id} onClick={() => onTrace(id)}
                                className="ml-2 underline">查看核验轨迹</button>)}
                            </div>
                          )}

                          {task && task.status !== "SATISFIED" && (
                            <div className="mt-2 space-y-1 text-xs text-amber-800 dark:text-amber-300">
                              {!!blockers?.length && <p>等待前置结论 · {blockers.join("、")}</p>}
                              {task.missing_criteria?.map((text, i) => <p key={i}>尚未证实 · {text}</p>)}
                              <button className="underline" onClick={() => onTrace("task:" + task.task_id)}>
                                查看任务轨迹
                              </button>
                            </div>
                          )}
                          {unverifiedCount > 0 && (
                            <div className="mt-1.5 text-[11px] text-amber-700 dark:text-amber-400">
                              另有 {unverifiedCount} 条主张未通过核验已拦截
                            </div>
                          )}
                        </td>
                      );
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <div className="mt-4 rounded-xl border border-dashed border-stone-300 p-6 text-center text-xs text-stone-500 dark:border-zinc-800">
            本次运行未成功导入可用仓库快照。
          </div>
        )}
      </section>

      {/* SECTION 2 (STRICTLY SECOND): Cross-Repository Verdicts */}
      <section
        data-testid="section-verdicts"
        className="rounded-2xl border border-stone-200 bg-white p-5 shadow-xs dark:border-zinc-800 dark:bg-zinc-900"
      >
        <div className="border-b border-stone-200/80 pb-3.5 dark:border-zinc-800">
          <h2 className="text-base font-semibold text-stone-900 dark:text-zinc-100">
            2. 跨仓选型裁决与推荐（Verdict 终审门禁）
          </h2>
          <p className="mt-0.5 text-xs text-stone-500 dark:text-zinc-400">
            所有跨仓结论均经双侧源码证据核对与联合硬约束回查；证据不足自动降级，违反硬约束自动移出推荐。
          </p>
        </div>

        {report.verdicts && report.verdicts.length > 0 ? (
          <div className="mt-4 space-y-3">
            {report.verdicts.map((verdict: VerdictRecord) => {
              const isSupported = verdict.status === "SUPPORTED";
              const isDowngraded = verdict.status === "DOWNGRADED";
              const candidateSnap = verdict.candidate_snapshot_id
                ? snapshotMap.get(verdict.candidate_snapshot_id)
                : null;

              return (
                <article
                  key={verdict.verdict_id}
                  data-testid={`verdict-card-${verdict.verdict_id}`}
                  data-verdict-status={verdict.status}
                  className={`rounded-xl border p-4 transition ${
                    isSupported
                      ? "border-emerald-300/90 bg-emerald-50/35 dark:border-emerald-800/80 dark:bg-emerald-950/20"
                      : isDowngraded
                        ? "border-dashed border-amber-300 bg-amber-50/35 dark:border-amber-800/80 dark:bg-amber-950/15"
                        : "border-rose-300/90 bg-rose-50/35 opacity-85 dark:border-rose-900/80 dark:bg-rose-950/20"
                  }`}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      {verdict.kind === "RECOMMENDATION" ? (
                        <span className="inline-flex items-center gap-1 rounded-md bg-stone-900 px-2 py-0.5 text-[11px] font-semibold text-white dark:bg-zinc-100 dark:text-zinc-900">
                          <Award className="h-3 w-3" /> 选型推荐
                        </span>
                      ) : (
                        <span className="inline-flex items-center gap-1 rounded-md bg-stone-200 px-2 py-0.5 text-[11px] font-medium text-stone-800 dark:bg-zinc-800 dark:text-zinc-200">
                          <Scale className="h-3 w-3" />{" "}
                          {verdict.kind === "ANCHOR_GAP" ? "基准差距对标" : "横向对比"}
                        </span>
                      )}
                      <span className="rounded-md border border-stone-300/80 bg-white px-2 py-0.5 font-mono text-[11px] font-semibold text-stone-700 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-300">
                        维度：{verdict.rubric}
                      </span>
                      {candidateSnap && (
                        <span className="font-mono text-xs font-semibold text-stone-800 dark:text-zinc-200">
                          对象：{candidateSnap.repo_identity}
                        </span>
                      )}
                    </div>

                    {isSupported ? (
                      <span
                        data-testid="verdict-badge-SUPPORTED"
                        className="inline-flex items-center gap-1 rounded-full bg-emerald-100 px-2.5 py-0.5 text-xs font-semibold text-emerald-900 dark:bg-emerald-950 dark:text-emerald-300"
                      >
                        <CheckCircle2 className="h-3.5 w-3.5" /> 证据充分 · 已支持
                      </span>
                    ) : isDowngraded ? (
                      <span
                        data-testid="verdict-badge-DOWNGRADED"
                        className="inline-flex items-center gap-1 rounded-full bg-amber-100 px-2.5 py-0.5 text-xs font-semibold text-amber-900 dark:bg-amber-950 dark:text-amber-300"
                      >
                        <AlertCircle className="h-3.5 w-3.5" /> 待确认 · 已降级
                      </span>
                    ) : (
                      <span
                        data-testid="verdict-badge-REJECTED"
                        className="inline-flex items-center gap-1 rounded-full bg-rose-100 px-2.5 py-0.5 text-xs font-semibold text-rose-900 dark:bg-rose-950 dark:text-rose-300"
                      >
                        <XCircle className="h-3.5 w-3.5" /> 硬约束不符 · 已移出推荐
                      </span>
                    )}
                  </div>

                  <p className="mt-2.5 text-xs leading-relaxed font-medium text-stone-900 dark:text-zinc-100">
                    {verdict.conclusion}
                  </p>

                  {verdict.shared_findings && verdict.shared_findings.length > 0 && (
                    <div className="mt-2 rounded-lg border border-stone-200/70 bg-white/60 px-2.5 py-1.5 text-[11px] text-stone-600 dark:border-zinc-800 dark:bg-zinc-950/40 dark:text-zinc-400">
                      <span className="font-semibold text-stone-700 dark:text-zinc-300">
                        双方共同事实：
                      </span>
                      {verdict.shared_findings.join("；")}
                    </div>
                  )}

                  {verdict.constraint_check &&
                    (verdict.constraint_check.failed_constraints.length > 0 ||
                      verdict.constraint_check.unverified_constraints.length > 0) && (
                      <div className="mt-2 flex flex-wrap gap-2 text-[11px]">
                        {verdict.constraint_check.failed_constraints.length > 0 && (
                          <span className="rounded bg-rose-100 px-2 py-0.5 text-rose-900 dark:bg-rose-950 dark:text-rose-200">
                            未通过硬约束：
                            {verdict.constraint_check.failed_constraints.join(", ")}
                          </span>
                        )}
                        {verdict.constraint_check.unverified_constraints.length > 0 && (
                          <span className="rounded bg-amber-100 px-2 py-0.5 text-amber-900 dark:bg-amber-950 dark:text-amber-200">
                            待核实硬约束：
                            {verdict.constraint_check.unverified_constraints.join(", ")}
                          </span>
                        )}
                      </div>
                    )}

                  {/* Compared Sides & Citations */}
                  <div className="mt-3 grid gap-2 sm:grid-cols-2">
                    {verdict.sides.map((side) => {
                      const snap = snapshotMap.get(side.snapshot_id);
                      const displayFindings =
                        side.distinct_findings && side.distinct_findings.length > 0
                          ? side.distinct_findings
                          : side.findings || [];
                      return (
                        <div
                          key={side.snapshot_id}
                          className="rounded-lg border border-stone-200/80 bg-white/80 p-2.5 text-xs dark:border-zinc-800 dark:bg-zinc-950/60"
                        >
                          <div className="font-mono text-[11px] font-semibold text-stone-800 dark:text-zinc-200">
                            {snap
                              ? `${snap.repo_identity}@${snap.commit_sha.slice(0, 8)}`
                              : side.snapshot_id.slice(0, 12)}
                          </div>
                          {displayFindings.length > 0 && (
                            <ul className="mt-1 list-inside list-disc space-y-0.5 text-[11px] text-stone-600 dark:text-zinc-400">
                              {displayFindings.map((finding, fIdx) => (
                                <li key={fIdx}>{finding}</li>
                              ))}
                            </ul>
                          )}
                          {side.evidence_ids.length > 0 && (
                            <div className="mt-2 flex flex-wrap gap-1">
                              {side.evidence_ids.map((evId) => (
                                <button
                                  key={evId}
                                  type="button"
                                  data-testid={`verdict-evidence-pill-${evId}`}
                                  onClick={() => onOpenEvidence(evId)}
                                  className="inline-flex items-center gap-1 rounded border border-teal-300 bg-teal-50/60 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-teal-900 hover:bg-teal-100 dark:border-teal-800 dark:bg-teal-950/50 dark:text-teal-300"
                                >
                                  [{shortEvidenceTag(evId)}]
                                </button>
                              ))}
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>
                </article>
              );
            })}
          </div>
        ) : (
          <div className="mt-4 rounded-xl border border-dashed border-stone-300 p-6 text-center text-xs text-stone-500 dark:border-zinc-800 dark:text-zinc-400">
            单仓调研或当前已核验主张不足以构成双侧跨仓裁决，请参考上方结构化证据矩阵。
          </div>
        )}
      </section>
    </div>
  );
}
