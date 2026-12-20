import {
  AlertTriangle,
  CheckCircle2,
  Edit3,
  Lock,
  MessageSquarePlus,
  Send,
  ShieldCheck,
} from "lucide-react";
import { useEffect, useState } from "react";
import { formatMicro, makeDecisionId } from "../format";
import type { ResearchTask, ApprovalRecord, BudgetState, PlanSnapshot, ResearchMode, RubricItem } from "../types";

interface ApprovalCardProps {
  mode: ResearchMode;
  budget: BudgetState;
  approval: ApprovalRecord;
  busy: boolean;
  conflictNotice?: string | null;
  onReviseSpec: (payload: {
    subject_version: number;
    draft?: Record<string, unknown>;
    message?: string;
  }) => Promise<void>;
  onRevisePlan: (payload: {
    subject_version: number;
    draft?: Record<string, unknown>;
    message?: string;
  }) => Promise<void>;
  onConfirm: (decision: {
    approval_id: string;
    subject_version: number;
    subject_hash: string;
    decision_id: string;
  }) => Promise<void>;
}

export function ApprovalCard({
  mode,
  budget,
  approval,
  busy,
  conflictNotice,
  onReviseSpec,
  onRevisePlan,
  onConfirm,
}: ApprovalCardProps) {
  const isPending = approval.status === "PENDING";
  const isSuperseded = approval.status === "SUPERSEDED";
  const isSpec = approval.subject === "ResearchSpec";
  const body = approval.body || {};

  const [editOpen, setEditOpen] = useState(false);
  const [chatMessage, setChatMessage] = useState("");

  // Editable draft fields for ResearchSpec
  const [goalDraft, setGoalDraft] = useState(String(body.goal ?? ""));
  const [queriesDraft, setQueriesDraft] = useState(
    Array.isArray(body.queries) ? (body.queries as string[]).join(", ") : "",
  );
  const [rubricCsvDraft, setRubricCsvDraft] = useState(() => {
    if (!Array.isArray(body.rubric)) return "";
    return (body.rubric as Array<string | RubricItem>)
      .map((r) => (typeof r === "string" ? r : r.id))
      .join(", ");
  });

  // Editable draft fields for ResearchPlan
  const [planSnapshots, setPlanSnapshots] = useState<PlanSnapshot[]>(() =>
    Array.isArray(body.snapshots) ? (body.snapshots as PlanSnapshot[]) : [],
  );

  useEffect(() => {
    setGoalDraft(String(body.goal ?? ""));
    setQueriesDraft(
      Array.isArray(body.queries) ? (body.queries as string[]).join(", ") : "",
    );
    if (Array.isArray(body.rubric)) {
      setRubricCsvDraft(
        (body.rubric as Array<string | RubricItem>)
          .map((r) => (typeof r === "string" ? r : r.id))
          .join(", "),
      );
    }
    if (Array.isArray(body.snapshots)) {
      setPlanSnapshots(body.snapshots as PlanSnapshot[]);
    }
    setEditOpen(false);
  }, [approval.approval_id, approval.subject_version, approval.subject_hash]);

  const splitCsv = (raw: string) =>
    raw
      .split(/[,，\n]/)
      .map((s) => s.trim())
      .filter(Boolean);

  const handleSaveFormDraft = async () => {
    if (isSpec) {
      const rubricIds = splitCsv(rubricCsvDraft);
      if (mode === "SPECIFIED") {
        await onReviseSpec({
          subject_version: approval.subject_version,
          draft: {
            goal: goalDraft.trim(),
            ...(rubricIds.length > 0 ? { rubric: rubricIds } : {}),
          },
        });
      } else {
        const existingStructured = Array.isArray(body.rubric)
          ? (body.rubric as RubricItem[])
          : [];
        const byId = new Map(existingStructured.map((item) => [item.id, item]));
        const nextRubric: RubricItem[] = (rubricIds.length > 0
          ? rubricIds
          : existingStructured.map((i) => i.id)
        ).map((id) => byId.get(id) || { id, kind: "COMPARISON", description: "" });
        await onReviseSpec({
          subject_version: approval.subject_version,
          draft: {
            goal: goalDraft.trim(),
            queries: splitCsv(queriesDraft),
            rubric: nextRubric,
          },
        });
      }
      setEditOpen(false);
    } else {
      await onRevisePlan({
        subject_version: approval.subject_version,
        draft: {
          goal: goalDraft.trim(),
          snapshots: planSnapshots.map(({ snapshot_id, depth }) => ({ snapshot_id, depth })),
        },
      });
      setEditOpen(false);
    }
  };

  const handleChatIterate = async (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = chatMessage.trim();
    if (!trimmed) return;
    if (isSpec) {
      await onReviseSpec({
        subject_version: approval.subject_version,
        message: trimmed,
      });
    } else {
      await onRevisePlan({
        subject_version: approval.subject_version,
        message: trimmed,
      });
    }
    setChatMessage("");
  };

  const handleConfirmClick = async () => {
    const decisionId = makeDecisionId(
      approval.approval_id,
      approval.subject_version,
      approval.subject_hash,
    );
    await onConfirm({
      approval_id: approval.approval_id,
      subject_version: approval.subject_version,
      subject_hash: approval.subject_hash,
      decision_id: decisionId,
    });
  };

  const rubricLabels: Array<{ id: string; isHard: boolean; desc?: string }> = (() => {
    const hardSet = new Set(
      Array.isArray(body.hard_constraints) ? (body.hard_constraints as string[]) : [],
    );
    const structured = Array.isArray(body.structured_rubric)
      ? (body.structured_rubric as RubricItem[])
      : null;
    if (structured) {
      return structured.map((r) => ({
        id: r.id,
        isHard: r.kind === "HARD_CONSTRAINT",
        desc: r.description,
      }));
    }
    if (Array.isArray(body.rubric)) {
      return (body.rubric as Array<string | RubricItem>).map((r) =>
        typeof r === "string"
          ? { id: r, isHard: hardSet.has(r) }
          : { id: r.id, isHard: r.kind === "HARD_CONSTRAINT", desc: r.description },
      );
    }
    return [];
  })();

  return (
    <section
      data-testid={`approval-card-${approval.subject}-v${approval.subject_version}`}
      data-approval-status={approval.status}
      className={`rounded-2xl border p-4 transition ${
        isSuperseded
          ? "border-stone-200/80 bg-stone-100/70 opacity-60 grayscale dark:border-zinc-800/80 dark:bg-zinc-900/40"
          : isPending
            ? "border-teal-500/70 bg-white shadow-sm ring-1 ring-teal-500/15 dark:border-teal-500/60 dark:bg-zinc-900"
            : "border-emerald-300/70 bg-emerald-50/30 dark:border-emerald-900/60 dark:bg-emerald-950/15"
      }`}
    >
      {/* Card Header */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <span className="text-xs font-semibold text-stone-900 dark:text-zinc-100">
            {isSpec ? "第 1 步 · 调研规格确认（ResearchSpec）" : "第 2 步 · 取证计划确认（ResearchPlan）"}
          </span>
          <span className="rounded-md bg-stone-200/80 px-1.5 py-0.5 font-mono text-[11px] font-medium text-stone-700 dark:bg-zinc-800 dark:text-zinc-300">
            v{approval.subject_version}
          </span>
        </div>

        {isSuperseded ? (
          <span
            data-testid={`approval-superseded-badge-v${approval.subject_version}`}
            className="inline-flex items-center gap-1 rounded-full bg-stone-200 px-2.5 py-0.5 text-[11px] font-medium text-stone-600 dark:bg-zinc-800 dark:text-zinc-400"
          >
            已失效 · 已被新版草案取代
          </span>
        ) : approval.status === "ACCEPTED" ? (
          <span className="inline-flex items-center gap-1 rounded-full bg-emerald-100 px-2.5 py-0.5 text-[11px] font-medium text-emerald-800 dark:bg-emerald-950/70 dark:text-emerald-300">
            <Lock className="h-3 w-3" /> 已确认锁定
          </span>
        ) : (
          <span className="inline-flex items-center gap-1 rounded-full bg-teal-100 px-2.5 py-0.5 text-[11px] font-semibold text-teal-900 dark:bg-teal-950/80 dark:text-teal-300">
            <ShieldCheck className="h-3.5 w-3.5" /> 待确认拍板
          </span>
        )}
      </div>

      {/* Conflict Alert */}
      {conflictNotice && isPending && (
        <div
          data-testid="approval-conflict-banner"
          className="mt-3 flex items-start gap-2 rounded-xl border border-amber-300 bg-amber-50 px-3 py-2 text-xs text-amber-950 dark:border-amber-800 dark:bg-amber-950/50 dark:text-amber-200"
        >
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
          <span>{conflictNotice}</span>
        </div>
      )}

      {/* Summary Body */}
      <div className="mt-3 space-y-2.5 text-xs">
        {Boolean(body.goal) && (
          <div>
            <span className="text-[11px] font-medium text-stone-500 dark:text-zinc-400">
              调研目标：
            </span>
            <p className="mt-0.5 text-stone-800 dark:text-zinc-200">{String(body.goal)}</p>
          </div>
        )}

        {/* Rubric pills */}
        {rubricLabels.length > 0 && (
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="text-[11px] font-medium text-stone-500 dark:text-zinc-400">
              锁定维度：
            </span>
            {rubricLabels.map((r) => (
              <span
                key={r.id}
                title={r.desc || r.id}
                className={`inline-flex items-center gap-1 rounded-md border px-2 py-0.5 text-[11px] font-medium ${
                  r.isHard
                    ? "border-rose-300 bg-rose-50 text-rose-900 dark:border-rose-800 dark:bg-rose-950/50 dark:text-rose-200"
                    : "border-stone-200 bg-stone-50 text-stone-700 dark:border-zinc-700 dark:bg-zinc-800 dark:text-zinc-200"
                }`}
              >
                <span>{r.id}</span>
                {r.isHard && <span className="text-[10px] opacity-80">硬约束</span>}
              </span>
            ))}
          </div>
        )}

        {/* ResearchSpec specific details */}
        {isSpec && Array.isArray(body.repositories) && body.repositories.length > 0 && (
          <div>
            <span className="text-[11px] font-medium text-stone-500 dark:text-zinc-400">
              候选仓库（{(body.repositories as Array<Record<string, unknown>>).length} 个）：
            </span>
            <div className="mt-1 flex flex-wrap gap-1.5">
              {(body.repositories as Array<Record<string, unknown>>).map((repo, idx) => (
                <span
                  key={idx}
                  className="rounded-md border border-stone-200 bg-stone-50 px-2 py-0.5 font-mono text-[11px] text-stone-700 dark:border-zinc-700 dark:bg-zinc-800 dark:text-zinc-300"
                >
                  {String(repo.repo_identity)}@{String(repo.ref || "main").slice(0, 10)} (
                  {String(repo.depth || "DEEP")})
                </span>
              ))}
            </div>
          </div>
        )}

        {isSpec && Array.isArray(body.queries) && body.queries.length > 0 && (
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="text-[11px] font-medium text-stone-500 dark:text-zinc-400">
              检索词：
            </span>
            {(body.queries as string[]).map((q, idx) => (
              <span
                key={idx}
                className="rounded-md bg-sky-50 px-2 py-0.5 font-mono text-[11px] text-sky-900 dark:bg-sky-950/50 dark:text-sky-200"
              >
                {q}
              </span>
            ))}
          </div>
        )}

        {/* ResearchPlan Snapshot Table */}
        {!isSpec && (
          <div className="space-y-2.5">
            <div className="rounded-xl border border-stone-200 bg-stone-50/70 p-2.5 dark:border-zinc-800 dark:bg-zinc-950/60">
              <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]">
                <span className="font-semibold text-stone-700 dark:text-zinc-300">
                  候选快照与取证深度（{planSnapshots.length} 个仓库）
                </span>
              </div>
              {body.budget && (body.budget as BudgetState).budget_micro !== budget.budget_micro ? (
                <p>历史审批费用上限 {formatMicro(budget.budget_micro)} → {formatMicro((body.budget as BudgetState).budget_micro)}</p>
              ) : null}
              <div className="mt-2 space-y-1.5">
                {planSnapshots.map((snap, idx) => (
                  <div
                    key={snap.snapshot_id}
                    data-testid={`plan-snapshot-${snap.repo_identity}`}
                    className="rounded-lg border border-stone-200/90 bg-white p-2 dark:border-zinc-800 dark:bg-zinc-900"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-1.5">
                        {Array.isArray(body.tasks) && (body.tasks as ResearchTask[])
                          .filter(t => t.snapshot_id === snap.snapshot_id).map(t => (
                            <div className="w-full text-xs" key={t.task_id}>
                              <strong>{t.dimension} · {t.required ? "必答" : "选答"}</strong> {t.objective}
                              <p>{t.completion_criteria.join("、")}</p>
                              {t.depends_on.length > 0 && <p>依赖 {t.depends_on.map(id => (body.tasks as ResearchTask[])
                                .find(other => other.task_id === id)?.objective ?? id).join("、")}</p>}
                            </div>
                          ))}
                        {snap.is_anchor && (
                          <span className="rounded bg-indigo-100 px-1.5 py-0.5 text-[10px] font-semibold text-indigo-900 dark:bg-indigo-950/80 dark:text-indigo-300">
                            基准参照
                          </span>
                        )}
                        <span className="font-mono text-xs font-semibold text-stone-900 dark:text-zinc-100">
                          {snap.repo_identity}
                        </span>
                        <span className="font-mono text-[11px] text-stone-400">
                          @{snap.commit_sha.slice(0, 8)}
                        </span>
                        {snap.reuse_mode && (
                          <span className="rounded bg-teal-50 px-1.5 py-0.5 text-[10px] font-medium text-teal-800 dark:bg-teal-950/60 dark:text-teal-300">
                            {snap.reuse_mode}
                          </span>
                        )}
                      </div>

                      {editOpen && isPending && !snap.is_anchor ? (
                        <select
                          data-testid={`plan-depth-select-${idx}`}
                          value={snap.depth}
                          onChange={(e) => {
                            const nextDepth = e.target.value as "SKIM" | "DEEP";
                            setPlanSnapshots((prev) =>
                              prev.map((s, i) => (i === idx ? { ...s, depth: nextDepth } : s)),
                            );
                          }}
                          className="rounded-md border border-teal-400 bg-teal-50 px-2 py-0.5 text-[11px] font-semibold text-teal-950 dark:border-teal-700 dark:bg-teal-950 dark:text-teal-200"
                        >
                          <option value="DEEP">源码深挖 DEEP</option>
                          <option value="SKIM">仅速览 SKIM</option>
                        </select>
                      ) : (
                        <span
                          className={`rounded-md px-2 py-0.5 text-[11px] font-semibold ${
                            snap.depth === "DEEP"
                              ? "bg-teal-100 text-teal-900 dark:bg-teal-950/70 dark:text-teal-300"
                              : "bg-sky-100 text-sky-900 dark:bg-sky-950/70 dark:text-sky-300"
                          }`}
                        >
                          {snap.depth === "DEEP" ? "源码深挖 DEEP" : "仅速览 SKIM"}
                        </span>
                      )}
                    </div>

                    {(snap.ranking_reason || snap.depth_reason || snap.skim?.positioning) && (
                      <p className="mt-1 text-[11px] text-stone-600 dark:text-zinc-400">
                        {snap.skim?.positioning ? `${snap.skim.positioning} · ` : ""}
                        {snap.ranking_reason || snap.depth_reason || ""}
                      </p>
                    )}

                    {snap.skim?.information_gaps && snap.skim.information_gaps.length > 0 && (
                      <div className="mt-1 flex flex-wrap items-center gap-1">
                        <span className="text-[10px] text-stone-500">待核信息缺口：</span>
                        {snap.skim.information_gaps.slice(0, 4).map((gap, gIdx) => (
                          <span
                            key={gIdx}
                            className="rounded bg-amber-50 px-1.5 py-0.5 text-[10px] text-amber-900 dark:bg-amber-950/50 dark:text-amber-300"
                          >
                            {gap}
                          </span>
                        ))}
                      </div>
                    )}
                  </div>
                ))}
              </div>

              {Array.isArray(body.import_failures) && body.import_failures.length > 0 && (
                <div className="mt-2 rounded-lg border border-rose-200 bg-rose-50/70 p-2 text-[11px] text-rose-900 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200">
                  获取失败（{(body.import_failures as Array<Record<string, unknown>>).length} 个）：
                  {(body.import_failures as Array<Record<string, unknown>>)
                    .map(
                      (f) =>
                        `${String(
                          f.repo_identity ||
                            (f.repository as { repo_identity?: string } | undefined)
                              ?.repo_identity ||
                            f.role ||
                            "未知仓库",
                        )} (${String(f.reason || "导入失败")})`,
                    )
                    .join("；")}
                </div>
              )}
            </div>
          </div>
        )}
      </div>

      {/* Dual-channel Controls for Pending Approval */}
      {isPending && (
        <div className="mt-3.5 space-y-2.5 border-t border-stone-200/80 pt-3 dark:border-zinc-800">
          {editOpen && (
            <div
              data-testid="approval-direct-edit-panel"
              className="space-y-2 rounded-xl border border-stone-200 bg-stone-50 p-3 dark:border-zinc-800 dark:bg-zinc-950"
            >
              <label className="block">
                <span className="mb-1 block text-[11px] font-medium text-stone-600 dark:text-zinc-400">
                  调整调研目标
                </span>
                <input
                  type="text"
                  data-testid="approval-edit-goal-input"
                  value={goalDraft}
                  onChange={(e) => setGoalDraft(e.target.value)}
                  className="w-full rounded-lg border border-stone-300 bg-white px-2.5 py-1.5 text-xs dark:border-zinc-700 dark:bg-zinc-900"
                />
              </label>

              {isSpec && mode !== "SPECIFIED" && (
                <label className="block">
                  <span className="mb-1 block text-[11px] font-medium text-stone-600 dark:text-zinc-400">
                    调整检索关键词（逗号分隔）
                  </span>
                  <input
                    type="text"
                    data-testid="approval-edit-queries-input"
                    value={queriesDraft}
                    onChange={(e) => setQueriesDraft(e.target.value)}
                    className="w-full rounded-lg border border-stone-300 bg-white px-2.5 py-1.5 text-xs dark:border-zinc-700 dark:bg-zinc-900"
                  />
                </label>
              )}

              {isSpec && (
                <label className="block">
                  <span className="mb-1 block text-[11px] font-medium text-stone-600 dark:text-zinc-400">
                    调整评估维度（逗号分隔）
                  </span>
                  <input
                    type="text"
                    data-testid="approval-edit-rubric-input"
                    value={rubricCsvDraft}
                    onChange={(e) => setRubricCsvDraft(e.target.value)}
                    className="w-full rounded-lg border border-stone-300 bg-white px-2.5 py-1.5 text-xs dark:border-zinc-700 dark:bg-zinc-900"
                  />
                </label>
              )}

              <div className="flex items-center justify-end gap-2 pt-1">
                <button
                  type="button"
                  onClick={() => setEditOpen(false)}
                  className="rounded-lg px-2.5 py-1 text-xs text-stone-600 hover:bg-stone-200/70 dark:text-zinc-400 dark:hover:bg-zinc-800"
                >
                  取消
                </button>
                <button
                  type="button"
                  disabled={busy}
                  data-testid="save-draft-edit-btn"
                  onClick={handleSaveFormDraft}
                  className="rounded-lg bg-stone-900 px-3 py-1 text-xs font-semibold text-white hover:bg-stone-800 disabled:opacity-50 dark:bg-zinc-100 dark:text-zinc-900"
                >
                  生成新版草案 (v{approval.subject_version + 1})
                </button>
              </div>
            </div>
          )}

          {/* Channel 2: Conversational Iteration */}
          <form onSubmit={handleChatIterate} className="flex items-center gap-1.5">
            <div className="relative flex-1">
              <MessageSquarePlus className="pointer-events-none absolute top-2 left-2.5 h-3.5 w-3.5 text-stone-400" />
              <input
                type="text"
                data-testid="approval-chat-input"
                value={chatMessage}
                onChange={(e) => setChatMessage(e.target.value)}
                placeholder={
                  isSpec
                    ? "输入补充要求对话迭代新版规格（例如：增加插件扩展性维度）…"
                    : "输入调整意见对话更新取证计划（例如：把第二个仓库改为仅速览）…"
                }
                className="w-full rounded-xl border border-stone-300 bg-stone-50/70 py-1.5 pr-2.5 pl-8 text-xs text-stone-900 focus:border-teal-600 focus:bg-white focus:outline-hidden dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
              />
            </div>
            <button
              type="submit"
              disabled={busy || !chatMessage.trim()}
              data-testid="approval-chat-submit-btn"
              className="inline-flex items-center gap-1 rounded-xl border border-stone-300 bg-white px-2.5 py-1.5 text-xs font-medium text-stone-700 hover:bg-stone-50 disabled:opacity-40 dark:border-zinc-700 dark:bg-zinc-800 dark:text-zinc-200"
            >
              <Send className="h-3.5 w-3.5" /> 对话改版
            </button>
          </form>

          {/* Primary Action Row */}
          <div className="flex items-center justify-between gap-2">
            <button
              type="button"
              data-testid="toggle-direct-edit-btn"
              onClick={() => setEditOpen((prev) => !prev)}
              className="inline-flex items-center gap-1.5 rounded-xl border border-stone-300 bg-white px-3 py-1.5 text-xs font-medium text-stone-700 hover:bg-stone-50 dark:border-zinc-700 dark:bg-zinc-800 dark:text-zinc-200"
            >
              <Edit3 className="h-3.5 w-3.5" />
              <span>{editOpen ? "收起表单编辑" : "表单字段直改"}</span>
            </button>

            <button
              type="button"
              disabled={busy}
              data-testid="confirm-approval-btn"
              onClick={handleConfirmClick}
              className="inline-flex items-center gap-1.5 rounded-xl bg-teal-700 px-4 py-1.5 text-xs font-semibold text-white shadow-xs transition hover:bg-teal-800 disabled:opacity-50 dark:bg-teal-600 dark:hover:bg-teal-500"
            >
              <CheckCircle2 className="h-3.5 w-3.5" />
              <span>{isSpec ? "确认规格并继续" : "确认计划，开始并发取证"}</span>
            </button>
          </div>
        </div>
      )}
    </section>
  );
}
