import { FileCode2, GitBranchPlus, HelpCircle, Send } from "lucide-react";
import { useEffect, useState } from "react";
import { formatMicro, shortEvidenceTag } from "../format";
import type { FollowUpRecord, RepositorySpec, RunView } from "../types";

interface SealedRunActionsProps {
  run: RunView;
  followUps: FollowUpRecord[];
  busy: boolean;
  onAskFollowUp: (question: string) => Promise<void>;
  onDeriveCrossCommitRun: (repositories: RepositorySpec[]) => Promise<void>;
  onOpenEvidence: (evidenceId: string) => void;
}

export function SealedRunActions({
  run,
  followUps,
  busy,
  onAskFollowUp,
  onDeriveCrossCommitRun,
  onOpenEvidence,
}: SealedRunActionsProps) {
  const [question, setQuestion] = useState("");
  const [deriveOpen, setDeriveOpen] = useState(false);

  const initialRepos = (): RepositorySpec[] => {
    const rows = run.report?.matrix || [];
    if (rows.length > 0) {
      return rows
        .filter((r) => !r.snapshot.is_anchor)
        .map((r) => ({
          repo_identity: r.snapshot.repo_identity,
          ref: r.snapshot.commit_sha,
          depth: r.snapshot.depth || "DEEP",
        }));
    }
    const specRepos = run.research_spec?.repositories;
    if (Array.isArray(specRepos)) {
      return (specRepos as RepositorySpec[]).map((r) => ({
        repo_identity: r.repo_identity,
        ref: r.ref,
        depth: r.depth || "DEEP",
      }));
    }
    return [];
  };

  const [targetRepos, setTargetRepos] = useState<RepositorySpec[]>(initialRepos);

  useEffect(() => {
    setTargetRepos(initialRepos());
  }, [run.run_id]);

  const handleFollowUpSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = question.trim();
    if (!trimmed) return;
    await onAskFollowUp(trimmed);
    setQuestion("");
  };

  const handleDeriveSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const cleaned = targetRepos
      .map((r) => ({
        repo_identity: r.repo_identity.trim(),
        ref: r.ref.trim(),
        depth: r.depth || "DEEP",
      }))
      .filter((r) => r.repo_identity && r.ref);
    if (cleaned.length === 0) return;
    await onDeriveCrossCommitRun(cleaned);
    setDeriveOpen(false);
  };

  return (
    <div className="space-y-3" data-testid="sealed-run-actions">
      {/* Same-commit Read-Only FollowUp Q&A */}
      <section
        data-testid="followup-panel"
        className="rounded-2xl border border-stone-200 bg-white p-4 shadow-xs dark:border-zinc-800 dark:bg-zinc-900"
      >
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-1.5 text-xs font-semibold text-stone-900 dark:text-zinc-100">
            <HelpCircle className="h-4 w-4 text-teal-600" />
            <span>封板报告只读追问（FollowUp）</span>
          </div>
          <span className="text-[11px] text-stone-500 dark:text-zinc-400">
            独立核算费用 · 原封板证据链零变更
          </span>
        </div>

        {followUps.length > 0 && (
          <div className="mt-3 space-y-2.5">
            {followUps.map((item) => {
              const cost = item.cost_micro ?? item.spent_micro ?? 0;
              return (
                <div
                  key={item.followup_id}
                  data-testid={`followup-card-${item.followup_id}`}
                  className="rounded-xl border border-stone-200/90 bg-stone-50/70 p-3 text-xs dark:border-zinc-800 dark:bg-zinc-950/60"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="font-semibold text-stone-900 dark:text-zinc-100">
                      问：{item.question}
                    </span>
                    <span
                      data-testid="followup-cost-badge"
                      className="rounded-full border border-teal-200 bg-teal-50 px-2 py-0.5 font-mono text-[10px] font-medium text-teal-900 dark:border-teal-800 dark:bg-teal-950/60 dark:text-teal-300"
                    >
                      独立计费 {formatMicro(cost)}
                    </span>
                  </div>
                  <p className="mt-1.5 leading-relaxed whitespace-pre-wrap text-stone-700 dark:text-zinc-300">
                    {item.answer}
                  </p>
                  {item.cited_evidence_ids && item.cited_evidence_ids.length > 0 && (
                    <div className="mt-2 flex flex-wrap items-center gap-1">
                      <span className="text-[11px] text-stone-500">引用证据：</span>
                      {item.cited_evidence_ids.map((evId) => (
                        <button
                          key={evId}
                          type="button"
                          data-testid={`followup-evidence-pill-${evId}`}
                          onClick={() => onOpenEvidence(evId)}
                          className="inline-flex items-center gap-1 rounded-md border border-teal-300 bg-white px-2 py-0.5 font-mono text-[11px] font-semibold text-teal-800 hover:bg-teal-50 dark:border-teal-800 dark:bg-zinc-900 dark:text-teal-300"
                        >
                          <FileCode2 className="h-3 w-3" />
                          <span>[{shortEvidenceTag(evId)}]</span>
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}

        <form onSubmit={handleFollowUpSubmit} className="mt-3 flex items-center gap-1.5">
          <input
            type="text"
            data-testid="followup-question-input"
            value={question}
            onChange={(e) => setQuestion(e.target.value)}
            placeholder="基于本次已固化快照与证据链继续追问细节…"
            className="min-w-0 flex-1 rounded-xl border border-stone-300 bg-stone-50/70 px-3 py-1.5 text-xs text-stone-900 focus:border-teal-600 focus:bg-white focus:outline-hidden dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
          />
          <button
            type="submit"
            disabled={busy || !question.trim()}
            data-testid="followup-submit-btn"
            className="inline-flex items-center gap-1 rounded-xl bg-teal-700 px-3 py-1.5 text-xs font-semibold text-white hover:bg-teal-800 disabled:opacity-40 dark:bg-teal-600"
          >
            <Send className="h-3.5 w-3.5" /> 追问
          </button>
        </form>
      </section>

      {/* Cross-Commit Conservative Incremental Review Launcher */}
      <section
        data-testid="cross-commit-panel"
        className="rounded-2xl border border-stone-200 bg-white p-4 shadow-xs dark:border-zinc-800 dark:bg-zinc-900"
      >
        <div className="flex items-center justify-between gap-2">
          <div>
            <div className="flex items-center gap-1.5 text-xs font-semibold text-stone-900 dark:text-zinc-100">
              <GitBranchPlus className="h-4 w-4 text-indigo-600" />
              <span>候选仓库新提交升级复核（跨版本派生 Run）</span>
            </div>
            <p className="mt-0.5 text-[11px] text-stone-500 dark:text-zinc-400">
              继承当前规格直达增量计划确认：未变仓库零调用继承，变更仓库自动标脏复核受波及主张。
            </p>
          </div>
          <button
            type="button"
            data-testid="toggle-cross-commit-btn"
            onClick={() => setDeriveOpen((prev) => !prev)}
            className="shrink-0 rounded-xl border border-indigo-300 bg-indigo-50 px-3 py-1.5 text-xs font-semibold text-indigo-900 hover:bg-indigo-100 dark:border-indigo-800 dark:bg-indigo-950/60 dark:text-indigo-200"
          >
            {deriveOpen ? "收起版本表单" : "切换目标版本复核"}
          </button>
        </div>

        {deriveOpen && (
          <form onSubmit={handleDeriveSubmit} className="mt-3 space-y-2">
            {targetRepos.map((repo, idx) => (
              <div key={idx} className="flex items-center gap-1.5">
                <input
                  type="text"
                  data-testid={`derive-repo-identity-${idx}`}
                  value={repo.repo_identity}
                  onChange={(e) =>
                    setTargetRepos((prev) =>
                      prev.map((item, i) =>
                        i === idx ? { ...item, repo_identity: e.target.value } : item,
                      ),
                    )
                  }
                  className="w-40 rounded-lg border border-stone-300 bg-stone-50 px-2.5 py-1 font-mono text-xs dark:border-zinc-700 dark:bg-zinc-950"
                />
                <input
                  type="text"
                  data-testid={`derive-repo-ref-${idx}`}
                  value={repo.ref}
                  onChange={(e) =>
                    setTargetRepos((prev) =>
                      prev.map((item, i) => (i === idx ? { ...item, ref: e.target.value } : item)),
                    )
                  }
                  placeholder="输入新分支或 40 位新 Commit SHA"
                  className="min-w-0 flex-1 rounded-lg border border-stone-300 bg-white px-2.5 py-1 font-mono text-xs dark:border-zinc-700 dark:bg-zinc-950"
                />
              </div>
            ))}
            <div className="flex justify-end pt-1">
              <button
                type="submit"
                disabled={busy || targetRepos.length === 0}
                data-testid="derive-cross-commit-submit-btn"
                className="rounded-xl bg-indigo-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
              >
                生成跨版本增量复核计划
              </button>
            </div>
          </form>
        )}
      </section>
    </div>
  );
}
