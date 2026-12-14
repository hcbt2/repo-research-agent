import { Compass, FolderGit2, Layers, Plus, Trash2 } from "lucide-react";
import { useState } from "react";
import { MODE_LABELS } from "../format";
import type { AnchorSource, RepositorySpec, ResearchMode, RubricItem } from "../types";

interface LaunchFormProps {
  busy: boolean;
  onLaunch: (mode: ResearchMode, payload: Record<string, unknown>) => Promise<void>;
}

const MODE_ICONS: Record<ResearchMode, typeof Compass> = {
  DISCOVERY: Compass,
  BENCHMARK: FolderGit2,
  SPECIFIED: Layers,
};

export function LaunchForm({ busy, onLaunch }: LaunchFormProps) {
  const [mode, setMode] = useState<ResearchMode>("SPECIFIED");
  const [goal, setGoal] = useState("对比候选代码库的架构边界、核心调度机制与许可证合规性");
  const [queriesText, setQueriesText] = useState("async task scheduler python");
  const [specifiedRubricText, setSpecifiedRubricText] = useState("architecture, concurrency, license");
  const [specifiedHardText, setSpecifiedHardText] = useState("license");
  const [structuredRubric, setStructuredRubric] = useState<RubricItem[]>([
    { id: "architecture", kind: "COMPARISON", description: "核心模块边界与数据流设计" },
    { id: "license", kind: "HARD_CONSTRAINT", description: "开源许可证是否允许商用集成" },
  ]);
  const [languagesText, setLanguagesText] = useState("Python");
  const [licensesText, setLicensesText] = useState("MIT, Apache-2.0");
  const [allowArchived, setAllowArchived] = useState(false);

  const [anchorKind, setAnchorKind] = useState<"GITHUB" | "LOCAL_COMMIT" | "LOCAL_SYNTHETIC">("GITHUB");
  const [anchorRepo, setAnchorRepo] = useState("encode/httpx");
  const [anchorRef, setAnchorRef] = useState("main");
  const [anchorPath, setAnchorPath] = useState("");
  const [anchorSha, setAnchorSha] = useState("");

  const [repositories, setRepositories] = useState<RepositorySpec[]>([
    { repo_identity: "pallets/click", ref: "main", depth: "DEEP" },
    { repo_identity: "tiangolo/typer", ref: "main", depth: "DEEP" },
  ]);

  const [budgetMicro, setBudgetMicro] = useState(250_000);
  const [verifyFloorMicro, setVerifyFloorMicro] = useState(20_000);
  const [synthesizeFloorMicro, setSynthesizeFloorMicro] = useState(20_000);
  const [tokenLimit, setTokenLimit] = useState(400_000);
  const [formError, setFormError] = useState<string | null>(null);

  const splitCsv = (raw: string) =>
    raw
      .split(/[,，\n]/)
      .map((item) => item.trim())
      .filter(Boolean);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setFormError(null);

    const commonLimits = {
      budget_micro: Math.max(100, Number(budgetMicro) || 250_000),
      verify_floor_micro: Math.max(0, Number(verifyFloorMicro) || 0),
      synthesize_floor_micro: Math.max(0, Number(synthesizeFloorMicro) || 0),
      token_limit: Math.max(1000, Number(tokenLimit) || 400_000),
    };

    if (mode === "SPECIFIED") {
      const cleanedRepos = repositories
        .map((r) => ({
          repo_identity: r.repo_identity.trim(),
          ref: r.ref.trim() || "main",
          depth: r.depth || "DEEP",
        }))
        .filter((r) => r.repo_identity);
      const rubricList = splitCsv(specifiedRubricText);
      if (cleanedRepos.length === 0 || rubricList.length === 0) {
        setFormError("请至少填写 1 个候选仓库（owner/repo）和 1 个对比维度。");
        return;
      }
      await onLaunch(mode, {
        mode,
        goal: goal.trim(),
        repositories: cleanedRepos,
        rubric: rubricList,
        hard_constraints: splitCsv(specifiedHardText),
        ...commonLimits,
      });
      return;
    }

    const cleanedRubric = structuredRubric
      .map((item) => ({
        id: item.id.trim(),
        kind: item.kind,
        description: (item.description || "").trim(),
      }))
      .filter((item) => item.id);
    if (cleanedRubric.length === 0) {
      setFormError("请至少保留 1 个评估维度。");
      return;
    }

    let anchor: AnchorSource | undefined;
    if (mode === "BENCHMARK") {
      if (anchorKind === "GITHUB") {
        if (!anchorRepo.trim()) {
          setFormError("请填写基准 GitHub 仓库（owner/repo）。");
          return;
        }
        anchor = {
          source_kind: "GITHUB",
          repo_identity: anchorRepo.trim(),
          ref: anchorRef.trim() || null,
        };
      } else if (anchorKind === "LOCAL_COMMIT") {
        if (!anchorPath.trim() || !anchorSha.trim()) {
          setFormError("请填写本地 Git 目录路径与完整 40 位 Commit SHA。");
          return;
        }
        anchor = {
          source_kind: "LOCAL_COMMIT",
          path: anchorPath.trim(),
          commit_sha: anchorSha.trim(),
        };
      } else {
        if (!anchorPath.trim()) {
          setFormError("请填写本地项目目录路径。");
          return;
        }
        anchor = {
          source_kind: "LOCAL_SYNTHETIC",
          path: anchorPath.trim(),
        };
      }
    }

    await onLaunch(mode, {
      mode,
      goal: goal.trim(),
      queries: splitCsv(queriesText),
      rubric: cleanedRubric,
      hard_constraints: {
        languages: splitCsv(languagesText),
        license_allowlist: splitCsv(licensesText),
        allow_archived: allowArchived,
        max_size_kb: null,
      },
      ...(anchor ? { anchor } : {}),
      ...commonLimits,
    });
  };

  return (
    <form
      onSubmit={handleSubmit}
      data-testid="launch-form"
      className="rounded-2xl border border-stone-200/90 bg-white p-4 shadow-xs dark:border-zinc-800 dark:bg-zinc-900"
    >
      <div className="mb-3 flex items-center justify-between">
        <h2 className="text-sm font-semibold text-stone-900 dark:text-zinc-100">发起新调研</h2>
        <span className="text-xs text-stone-500 dark:text-zinc-400">固定 Commit 只读源码取证</span>
      </div>

      {/* Mode Switcher */}
      <div className="mb-4 grid grid-cols-3 gap-2" role="tablist" aria-label="调研模式">
        {(["DISCOVERY", "BENCHMARK", "SPECIFIED"] as ResearchMode[]).map((item) => {
          const Icon = MODE_ICONS[item];
          const active = mode === item;
          return (
            <button
              key={item}
              type="button"
              role="tab"
              aria-selected={active}
              data-testid={`mode-tab-${item}`}
              onClick={() => setMode(item)}
              className={`flex flex-col items-start rounded-xl border p-2.5 text-left transition ${
                active
                  ? "border-teal-600 bg-teal-50/70 text-teal-950 dark:border-teal-500 dark:bg-teal-950/40 dark:text-teal-100"
                  : "border-stone-200 bg-stone-50/60 text-stone-700 hover:border-stone-300 dark:border-zinc-800 dark:bg-zinc-950/50 dark:text-zinc-300"
              }`}
            >
              <div className="flex items-center gap-1.5 text-xs font-semibold">
                <Icon className="h-3.5 w-3.5 shrink-0" />
                <span>{MODE_LABELS[item].title}</span>
              </div>
              <p className="mt-1 line-clamp-2 text-[11px] leading-snug opacity-80">
                {MODE_LABELS[item].subtitle}
              </p>
            </button>
          );
        })}
      </div>

      {/* Goal */}
      <label className="mb-3 block">
        <span className="mb-1 block text-xs font-medium text-stone-700 dark:text-zinc-300">
          调研目标与核心问题
        </span>
        <textarea
          rows={2}
          data-testid="launch-goal-input"
          value={goal}
          onChange={(e) => setGoal(e.target.value)}
          placeholder="例如：对比这些项目在断线重连、事务一致性与零进程泄漏上的真实实现"
          className="w-full rounded-xl border border-stone-300 bg-white px-3 py-2 text-xs text-stone-900 focus:border-teal-600 focus:outline-hidden dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
        />
      </label>

      {/* Benchmark Anchor */}
      {mode === "BENCHMARK" && (
        <div className="mb-3 rounded-xl border border-indigo-200/80 bg-indigo-50/40 p-3 dark:border-indigo-900/60 dark:bg-indigo-950/20">
          <div className="mb-2 flex items-center justify-between">
            <span className="text-xs font-semibold text-indigo-950 dark:text-indigo-200">
              自身基准项目（AnchorSnapshot）
            </span>
            <select
              data-testid="anchor-kind-select"
              value={anchorKind}
              onChange={(e) =>
                setAnchorKind(e.target.value as "GITHUB" | "LOCAL_COMMIT" | "LOCAL_SYNTHETIC")
              }
              className="rounded-lg border border-indigo-300 bg-white px-2 py-1 text-xs dark:border-indigo-800 dark:bg-zinc-900"
            >
              <option value="GITHUB">公开 GitHub 仓库</option>
              <option value="LOCAL_SYNTHETIC">本地工作目录（只读合成快照）</option>
              <option value="LOCAL_COMMIT">本地 Git 指定 Commit</option>
            </select>
          </div>
          {anchorKind === "GITHUB" ? (
            <div className="grid grid-cols-3 gap-2">
              <input
                type="text"
                value={anchorRepo}
                onChange={(e) => setAnchorRepo(e.target.value)}
                placeholder="owner/repo"
                className="col-span-2 rounded-lg border border-stone-300 bg-white px-2.5 py-1.5 text-xs dark:border-zinc-700 dark:bg-zinc-950"
              />
              <input
                type="text"
                value={anchorRef}
                onChange={(e) => setAnchorRef(e.target.value)}
                placeholder="分支或 SHA"
                className="rounded-lg border border-stone-300 bg-white px-2.5 py-1.5 text-xs dark:border-zinc-700 dark:bg-zinc-950"
              />
            </div>
          ) : (
            <div className="space-y-2">
              <input
                type="text"
                value={anchorPath}
                onChange={(e) => setAnchorPath(e.target.value)}
                placeholder="本地项目绝对路径（零写入只读导入）"
                className="w-full rounded-lg border border-stone-300 bg-white px-2.5 py-1.5 text-xs dark:border-zinc-700 dark:bg-zinc-950"
              />
              {anchorKind === "LOCAL_COMMIT" && (
                <input
                  type="text"
                  value={anchorSha}
                  onChange={(e) => setAnchorSha(e.target.value)}
                  placeholder="40 位完整 Commit SHA"
                  className="w-full rounded-lg border border-stone-300 bg-white px-2.5 py-1.5 font-mono text-xs dark:border-zinc-700 dark:bg-zinc-950"
                />
              )}
            </div>
          )}
        </div>
      )}

      {/* Specified Repositories vs Discovery Queries */}
      {mode === "SPECIFIED" ? (
        <div className="mb-3 space-y-2.5">
          <div>
            <div className="mb-1.5 flex items-center justify-between">
              <span className="text-xs font-medium text-stone-700 dark:text-zinc-300">
                候选仓库清单（owner/repo + 分支或 Commit SHA）
              </span>
              <button
                type="button"
                data-testid="add-repo-row"
                onClick={() =>
                  setRepositories((prev) => [
                    ...prev,
                    { repo_identity: "", ref: "main", depth: "DEEP" },
                  ])
                }
                className="inline-flex items-center gap-1 rounded-lg px-2 py-0.5 text-xs font-medium text-teal-700 hover:bg-teal-50 dark:text-teal-400 dark:hover:bg-teal-950/50"
              >
                <Plus className="h-3.5 w-3.5" /> 添加仓库
              </button>
            </div>
            <div className="space-y-1.5">
              {repositories.map((repo, idx) => (
                <div key={idx} className="flex items-center gap-1.5">
                  <input
                    type="text"
                    data-testid={`repo-identity-${idx}`}
                    value={repo.repo_identity}
                    onChange={(e) =>
                      setRepositories((prev) =>
                        prev.map((item, i) =>
                          i === idx ? { ...item, repo_identity: e.target.value } : item,
                        ),
                      )
                    }
                    placeholder="owner/repo"
                    className="min-w-0 flex-1 rounded-lg border border-stone-300 bg-white px-2.5 py-1.5 font-mono text-xs dark:border-zinc-700 dark:bg-zinc-950"
                  />
                  <input
                    type="text"
                    data-testid={`repo-ref-${idx}`}
                    value={repo.ref}
                    onChange={(e) =>
                      setRepositories((prev) =>
                        prev.map((item, i) => (i === idx ? { ...item, ref: e.target.value } : item)),
                      )
                    }
                    placeholder="main 或 40位SHA"
                    className="w-28 rounded-lg border border-stone-300 bg-white px-2 py-1.5 font-mono text-xs dark:border-zinc-700 dark:bg-zinc-950"
                  />
                  <select
                    data-testid={`repo-depth-${idx}`}
                    value={repo.depth || "DEEP"}
                    onChange={(e) =>
                      setRepositories((prev) =>
                        prev.map((item, i) =>
                          i === idx
                            ? { ...item, depth: e.target.value as "SKIM" | "DEEP" }
                            : item,
                        ),
                      )
                    }
                    className="rounded-lg border border-stone-300 bg-white px-2 py-1.5 text-xs dark:border-zinc-700 dark:bg-zinc-950"
                  >
                    <option value="DEEP">深挖 DEEP</option>
                    <option value="SKIM">仅速览 SKIM</option>
                  </select>
                  {repositories.length > 1 && (
                    <button
                      type="button"
                      aria-label="移除仓库"
                      onClick={() =>
                        setRepositories((prev) => prev.filter((_, i) => i !== idx))
                      }
                      className="rounded-lg p-1.5 text-stone-400 hover:bg-stone-100 hover:text-rose-600 dark:hover:bg-zinc-800"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  )}
                </div>
              ))}
            </div>
          </div>

          <div className="grid grid-cols-2 gap-2">
            <label className="block">
              <span className="mb-1 block text-xs font-medium text-stone-700 dark:text-zinc-300">
                对比维度（逗号分隔）
              </span>
              <input
                type="text"
                data-testid="specified-rubric-input"
                value={specifiedRubricText}
                onChange={(e) => setSpecifiedRubricText(e.target.value)}
                className="w-full rounded-lg border border-stone-300 bg-white px-2.5 py-1.5 text-xs dark:border-zinc-700 dark:bg-zinc-950"
              />
            </label>
            <label className="block">
              <span className="mb-1 block text-xs font-medium text-stone-700 dark:text-zinc-300">
                一票否决硬约束维度（可选）
              </span>
              <input
                type="text"
                data-testid="specified-hard-input"
                value={specifiedHardText}
                onChange={(e) => setSpecifiedHardText(e.target.value)}
                placeholder="需包含在对比维度中"
                className="w-full rounded-lg border border-stone-300 bg-white px-2.5 py-1.5 text-xs dark:border-zinc-700 dark:bg-zinc-950"
              />
            </label>
          </div>
        </div>
      ) : (
        <div className="mb-3 space-y-2.5">
          <label className="block">
            <span className="mb-1 block text-xs font-medium text-stone-700 dark:text-zinc-300">
              GitHub 检索关键词（逗号分隔，留空可由对话自动提炼）
            </span>
            <input
              type="text"
              data-testid="discovery-queries-input"
              value={queriesText}
              onChange={(e) => setQueriesText(e.target.value)}
              className="w-full rounded-lg border border-stone-300 bg-white px-2.5 py-1.5 text-xs dark:border-zinc-700 dark:bg-zinc-950"
            />
          </label>

          <div>
            <div className="mb-1 flex items-center justify-between">
              <span className="text-xs font-medium text-stone-700 dark:text-zinc-300">
                评估维度（对比项 / 硬约束）
              </span>
              <button
                type="button"
                onClick={() =>
                  setStructuredRubric((prev) => [
                    ...prev,
                    { id: `dim_${prev.length + 1}`, kind: "COMPARISON", description: "" },
                  ])
                }
                className="inline-flex items-center gap-1 text-xs font-medium text-teal-700 dark:text-teal-400"
              >
                <Plus className="h-3 w-3" /> 新增维度
              </button>
            </div>
            <div className="space-y-1.5">
              {structuredRubric.map((item, idx) => (
                <div key={idx} className="flex items-center gap-1.5">
                  <input
                    type="text"
                    value={item.id}
                    onChange={(e) =>
                      setStructuredRubric((prev) =>
                        prev.map((r, i) => (i === idx ? { ...r, id: e.target.value } : r)),
                      )
                    }
                    placeholder="维度标识"
                    className="w-28 rounded-lg border border-stone-300 bg-white px-2 py-1 text-xs dark:border-zinc-700 dark:bg-zinc-950"
                  />
                  <select
                    value={item.kind}
                    onChange={(e) =>
                      setStructuredRubric((prev) =>
                        prev.map((r, i) =>
                          i === idx
                            ? { ...r, kind: e.target.value as "COMPARISON" | "HARD_CONSTRAINT" }
                            : r,
                        ),
                      )
                    }
                    className="rounded-lg border border-stone-300 bg-white px-2 py-1 text-xs dark:border-zinc-700 dark:bg-zinc-950"
                  >
                    <option value="COMPARISON">对比项</option>
                    <option value="HARD_CONSTRAINT">硬约束</option>
                  </select>
                  <input
                    type="text"
                    value={item.description || ""}
                    onChange={(e) =>
                      setStructuredRubric((prev) =>
                        prev.map((r, i) =>
                          i === idx ? { ...r, description: e.target.value } : r,
                        ),
                      )
                    }
                    placeholder="考察说明"
                    className="min-w-0 flex-1 rounded-lg border border-stone-300 bg-white px-2 py-1 text-xs dark:border-zinc-700 dark:bg-zinc-950"
                  />
                </div>
              ))}
            </div>
          </div>

          <div className="grid grid-cols-2 gap-2">
            <label className="block">
              <span className="mb-1 block text-[11px] text-stone-600 dark:text-zinc-400">
                语言限制（可选）
              </span>
              <input
                type="text"
                value={languagesText}
                onChange={(e) => setLanguagesText(e.target.value)}
                className="w-full rounded-lg border border-stone-300 bg-white px-2 py-1 text-xs dark:border-zinc-700 dark:bg-zinc-950"
              />
            </label>
            <label className="block">
              <span className="mb-1 block text-[11px] text-stone-600 dark:text-zinc-400">
                许可证白名单（可选）
              </span>
              <input
                type="text"
                value={licensesText}
                onChange={(e) => setLicensesText(e.target.value)}
                className="w-full rounded-lg border border-stone-300 bg-white px-2 py-1 text-xs dark:border-zinc-700 dark:bg-zinc-950"
              />
            </label>
          </div>
          <label className="inline-flex items-center gap-2 text-xs text-stone-600 dark:text-zinc-400">
            <input
              type="checkbox"
              checked={allowArchived}
              onChange={(e) => setAllowArchived(e.target.checked)}
              className="rounded border-stone-300"
            />
            允许纳入已归档（Archived）仓库
          </label>
        </div>
      )}

      {/* Budget Summary Row */}
      <details className="mb-3 rounded-xl border border-stone-200/80 bg-stone-50/70 px-3 py-2 text-xs dark:border-zinc-800 dark:bg-zinc-950/60">
        <summary className="cursor-pointer font-medium text-stone-700 select-none dark:text-zinc-300">
          预算与保底额度设置（上限 {budgetMicro.toLocaleString("zh-CN")} 微元 /{" "}
          {tokenLimit.toLocaleString("zh-CN")} Tokens）
        </summary>
        <div className="mt-2.5 grid grid-cols-2 gap-2">
          <label>
            <span className="mb-0.5 block text-[11px] text-stone-500">总预算上限（微元）</span>
            <input
              type="number"
              min={100}
              data-testid="budget-micro-input"
              value={budgetMicro}
              onChange={(e) => setBudgetMicro(Number(e.target.value))}
              className="w-full rounded-lg border border-stone-300 bg-white px-2 py-1 text-xs dark:border-zinc-700 dark:bg-zinc-900"
            />
          </label>
          <label>
            <span className="mb-0.5 block text-[11px] text-stone-500">总 Token 上限</span>
            <input
              type="number"
              min={1000}
              data-testid="token-limit-input"
              value={tokenLimit}
              onChange={(e) => setTokenLimit(Number(e.target.value))}
              className="w-full rounded-lg border border-stone-300 bg-white px-2 py-1 text-xs dark:border-zinc-700 dark:bg-zinc-900"
            />
          </label>
          <label>
            <span className="mb-0.5 block text-[11px] text-stone-500">核验阶段保底（微元）</span>
            <input
              type="number"
              min={0}
              value={verifyFloorMicro}
              onChange={(e) => setVerifyFloorMicro(Number(e.target.value))}
              className="w-full rounded-lg border border-stone-300 bg-white px-2 py-1 text-xs dark:border-zinc-700 dark:bg-zinc-900"
            />
          </label>
          <label>
            <span className="mb-0.5 block text-[11px] text-stone-500">综合阶段保底（微元）</span>
            <input
              type="number"
              min={0}
              value={synthesizeFloorMicro}
              onChange={(e) => setSynthesizeFloorMicro(Number(e.target.value))}
              className="w-full rounded-lg border border-stone-300 bg-white px-2 py-1 text-xs dark:border-zinc-700 dark:bg-zinc-900"
            />
          </label>
        </div>
      </details>

      {formError && (
        <div className="mb-3 rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-800 dark:border-rose-900/70 dark:bg-rose-950/40 dark:text-rose-200">
          {formError}
        </div>
      )}

      <button
        type="submit"
        disabled={busy}
        data-testid="launch-submit-btn"
        className="w-full rounded-xl bg-teal-700 px-4 py-2 text-xs font-semibold text-white shadow-xs transition hover:bg-teal-800 disabled:cursor-not-allowed disabled:opacity-50 dark:bg-teal-600 dark:hover:bg-teal-500"
      >
        {busy ? "正在创建调研运行…" : `启动${MODE_LABELS[mode].title}并生成规格草案`}
      </button>
    </form>
  );
}
