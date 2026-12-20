import type { ImportFailure, PlanSnapshot, ResearchMode, RunPhase } from "./types";

export const MODE_LABELS: Record<ResearchMode, { title: string; subtitle: string }> = {
  DISCOVERY: {
    title: "想法发现",
    subtitle: "输入工程需求，对话收敛规格后从 GitHub 自动发现候选仓库",
  },
  BENCHMARK: {
    title: "自身项目对标",
    subtitle: "指定现有项目作为基准快照，自动寻找同类开源方案做差距分析",
  },
  SPECIFIED: {
    title: "指定仓库横评",
    subtitle: "提交明确的候选仓库与版本清单，按锁定维度横向取证对比",
  },
};

export const PHASE_LABELS: Record<RunPhase, string> = {
  WAIT_SPEC: "待确认规格",
  DISCOVER: "候选发现中",
  SKIM: "目录与文档速览中",
  WAIT_PLAN: "待确认计划",
  RESEARCH: "源码并发取证中",
  VERIFY: "机械与语义核验中",
  SYNTHESIZE: "跨仓综合裁决中",
  DONE: "已完成封板",
  PARTIAL: "部分交付封板",
  FAILED: "已终止封板",
};

export function isTerminalPhase(phase: RunPhase): boolean {
  return phase === "DONE" || phase === "PARTIAL" || phase === "FAILED";
}

export function formatMicro(micro: number | undefined | null): string {
  if (typeof micro !== "number" || !Number.isFinite(micro)) return "0 微元";
  const usd = (micro / 1_000_000).toFixed(6).replace(/0+$/, "").replace(/\.$/, "");
  return `${micro.toLocaleString("zh-CN")} 微元 ($${usd || "0"})`;
}

export function shortEvidenceTag(evidenceId: string): string {
  return `E-${evidenceId.slice(0, 6)}`;
}

export function makeDecisionId(approvalId: string, version: number, hash: string): string {
  return `dec-${approvalId.slice(0, 12)}-v${version}-${hash.slice(0, 10)}`;
}

export type CoverageBadgeKind =
  | "UNRESOLVED"
  | "EVIDENCED"
  | "SKIM_ONLY"
  | "BUDGET_EXHAUSTED"
  | "ACQUISITION_FAILED";

export function resolveCoverageBadge(
  item: Pick<PlanSnapshot, "status" | "depth" | "coverage_status" | "coverage_label"> | ImportFailure,
): { kind: CoverageBadgeKind; label: string; className: string } {
  const raw = (item.coverage_status || item.status || "").toUpperCase();
  if (
    raw === "IMPORT_FAILED" ||
    raw === "ACQUISITION_FAILED" ||
    raw === "SKIM_FAILED" ||
    raw === "DEEP_FAILED" ||
    "reason" in item && !("snapshot_id" in item)
  ) {
    return {
      kind: "ACQUISITION_FAILED",
      label: "获取失败",
      className:
        "bg-rose-100 text-rose-800 border-rose-200 dark:bg-rose-950/60 dark:text-rose-300 dark:border-rose-800/70",
    };
  }
  if (raw === "BUDGET_EXHAUSTED") {
    return {
      kind: "BUDGET_EXHAUSTED",
      label: "预算不足",
      className:
        "bg-amber-100 text-amber-900 border-amber-200 dark:bg-amber-950/60 dark:text-amber-300 dark:border-amber-800/70",
    };
  }
  if (raw === "UNRESOLVED") {
    return {kind: "UNRESOLVED", label: "待补证", className: "bg-amber-50 text-amber-800"};
  }
  if (raw === "DEEP_COMPLETE" || raw === "EVIDENCED") {
    return {
      kind: "EVIDENCED",
      label: "已取证",
      className:
        "bg-emerald-100 text-emerald-900 border-emerald-200 dark:bg-emerald-950/60 dark:text-emerald-300 dark:border-emerald-800/70",
    };
  }
  return {
    kind: "SKIM_ONLY",
    label: "仅速览",
    className:
      "bg-sky-100 text-sky-900 border-sky-200 dark:bg-sky-950/60 dark:text-sky-300 dark:border-sky-800/70",
  };
}
