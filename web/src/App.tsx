import {
  Activity,
  AlertCircle,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  FileSpreadsheet,
  GitPullRequestDraft,
  Loader2,
  Moon,
  Monitor,
  OctagonX,
  PlusCircle,
  Radio,
  StopCircle,
  Sun,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ApiError,
  cancelRun,
  createFollowUp,
  createRun,
  createSession,
  fetchTelemetry,
  getRun,
  getStoredCursor,
  listFollowUps,
  revisePlan,
  reviseSpec,
  stopRun,
  submitDecision,
  subscribeRunEvents,
} from "./api";
import { ApprovalCard } from "./components/ApprovalCard";
import { EvidenceDrawer } from "./components/EvidenceDrawer";
import { LaunchForm } from "./components/LaunchForm";
import { MatrixReportView } from "./components/MatrixReportView";
import { SealedRunActions } from "./components/SealedRunActions";
import { TelemetryPanel } from "./components/TelemetryPanel";
import { formatMicro, isTerminalPhase, MODE_LABELS, PHASE_LABELS } from "./format";
import type {
  ApprovalRecord,
  FollowUpRecord,
  RepositorySpec,
  ResearchMode,
  RunEvent,
  RunPhase,
  RunView,
  TelemetryResponse,
} from "./types";

type ThemeSetting = "system" | "light" | "dark";
type RightTab = "report" | "telemetry";
type MobilePane = "left" | "right";

interface PersistedSessionState {
  sessionId: string | null;
  sessionMode: ResearchMode;
  runIds: string[];
  activeRunId: string | null;
}

const SESSION_STATE_KEY = "repo_research_workbench_state_v1";
const EVENTS_KEY_PREFIX = "repo_research_events_v1:";
const THEME_STORAGE_KEY = "repo_research_theme_v1";

const ORDERED_PHASES: RunPhase[] = [
  "WAIT_SPEC",
  "DISCOVER",
  "SKIM",
  "WAIT_PLAN",
  "RESEARCH",
  "VERIFY",
  "SYNTHESIZE",
  "DONE",
];

function loadPersistedState(): PersistedSessionState {
  const params = new URLSearchParams(window.location.search);
  const urlRunId = params.get("run");
  try {
    const raw = window.sessionStorage.getItem(SESSION_STATE_KEY);
    if (raw) {
      const parsed = JSON.parse(raw) as PersistedSessionState;
      const runIds = Array.isArray(parsed.runIds) ? parsed.runIds : [];
      if (urlRunId && !runIds.includes(urlRunId)) {
        runIds.push(urlRunId);
      }
      return {
        sessionId: parsed.sessionId || null,
        sessionMode: parsed.sessionMode || "SPECIFIED",
        runIds,
        activeRunId: urlRunId || parsed.activeRunId || runIds[runIds.length - 1] || null,
      };
    }
  } catch {
    // ignore storage errors
  }
  return {
    sessionId: null,
    sessionMode: "SPECIFIED",
    runIds: urlRunId ? [urlRunId] : [],
    activeRunId: urlRunId || null,
  };
}

function savePersistedState(state: PersistedSessionState): void {
  try {
    window.sessionStorage.setItem(SESSION_STATE_KEY, JSON.stringify(state));
  } catch {
    // ignore storage errors
  }
}

function loadPersistedEvents(runId: string): RunEvent[] {
  try {
    const raw = window.sessionStorage.getItem(`${EVENTS_KEY_PREFIX}${runId}`);
    if (!raw) return [];
    const parsed = JSON.parse(raw) as RunEvent[];
    if (!Array.isArray(parsed)) return [];
    const seen = new Set<number>();
    return parsed
      .filter((item) => {
        if (typeof item?.seq !== "number" || seen.has(item.seq)) return false;
        seen.add(item.seq);
        return true;
      })
      .sort((a, b) => a.seq - b.seq);
  } catch {
    return [];
  }
}

function savePersistedEvents(runId: string, events: RunEvent[]): void {
  try {
    window.sessionStorage.setItem(
      `${EVENTS_KEY_PREFIX}${runId}`,
      JSON.stringify(events.slice(-300)),
    );
  } catch {
    // ignore storage errors
  }
}

function mergeApprovalsHistory(
  existing: ApprovalRecord[],
  run: RunView,
): ApprovalRecord[] {
  const byKey = new Map<string, ApprovalRecord>();
  const keyOf = (a: ApprovalRecord) => `${a.subject}:v${a.subject_version}`;

  for (const item of existing) {
    byKey.set(keyOf(item), item);
  }
  if (Array.isArray(run.approvals)) {
    for (const item of run.approvals) {
      byKey.set(keyOf(item), item);
    }
  }
  if (run.approval) {
    byKey.set(keyOf(run.approval), run.approval);
  }

  // Mark older versions of the same subject as SUPERSEDED if a newer version exists
  const maxVersionBySubject: Record<string, number> = {};
  for (const item of byKey.values()) {
    const prevMax = maxVersionBySubject[item.subject] || 0;
    if (item.subject_version > prevMax) {
      maxVersionBySubject[item.subject] = item.subject_version;
    }
  }

  const subjectOrder: Record<string, number> = {
    ResearchSpec: 1,
    ResearchPlan: 2,
  };

  return Array.from(byKey.values())
    .map((item) => {
      const latestVer = maxVersionBySubject[item.subject] || item.subject_version;
      if (item.subject_version < latestVer && item.status === "PENDING") {
        return { ...item, status: "SUPERSEDED" as const };
      }
      if (
        item.status === "PENDING" &&
        run.approval?.approval_id !== item.approval_id &&
        ((item.subject === "ResearchSpec" && run.state !== "WAIT_SPEC") ||
          (item.subject === "ResearchPlan" && run.state !== "WAIT_PLAN"))
      ) {
        return {
          ...item,
          status:
            item.subject_version === latestVer
              ? ("ACCEPTED" as const)
              : ("SUPERSEDED" as const),
        };
      }
      return item;
    })
    .sort((a, b) => {
      const orderDiff = (subjectOrder[a.subject] || 9) - (subjectOrder[b.subject] || 9);
      if (orderDiff !== 0) return orderDiff;
      return a.subject_version - b.subject_version;
    });
}

export function App() {
  const initial = useMemo(() => loadPersistedState(), []);

  const [theme, setTheme] = useState<ThemeSetting>(() => {
    try {
      const saved = window.localStorage.getItem(THEME_STORAGE_KEY) as ThemeSetting | null;
      if (saved === "light" || saved === "dark" || saved === "system") return saved;
    } catch {
      // ignore
    }
    return "system";
  });

  const [sessionId, setSessionId] = useState<string | null>(initial.sessionId);
  const [sessionMode, setSessionMode] = useState<ResearchMode>(initial.sessionMode);
  const [runIds, setRunIds] = useState<string[]>(initial.runIds);
  const [activeRunId, setActiveRunId] = useState<string | null>(initial.activeRunId);
  const [runsById, setRunsById] = useState<Record<string, RunView>>({});
  const [approvalsByRun, setApprovalsByRun] = useState<Record<string, ApprovalRecord[]>>({});
  const [eventsByRun, setEventsByRun] = useState<Record<string, RunEvent[]>>(() => {
    const map: Record<string, RunEvent[]> = {};
    for (const id of initial.runIds) {
      map[id] = loadPersistedEvents(id);
    }
    return map;
  });
  const [followUpsByRun, setFollowUpsByRun] = useState<Record<string, FollowUpRecord[]>>({});
  const [telemetryByRun, setTelemetryByRun] = useState<Record<string, TelemetryResponse>>({});

  const [launchOpen, setLaunchOpen] = useState<boolean>(initial.runIds.length === 0);
  const [rightTab, setRightTab] = useState<RightTab>("report");
  const [mobilePane, setMobilePane] = useState<MobilePane>("left");
  const [activeEvidenceId, setActiveEvidenceId] = useState<string | null>(null);

  const [busy, setBusy] = useState(false);
  const [telemetryLoading, setTelemetryLoading] = useState(false);
  const [sseConnected, setSseConnected] = useState(false);
  const [globalError, setGlobalError] = useState<string | null>(null);
  const [conflictByRun, setConflictByRun] = useState<Record<string, string | null>>({});

  const refreshTimerRef = useRef<number | null>(null);
  const latestProjection = useRef(new Map<string, number>());

  // Theme application (system / light / dark)
  useEffect(() => {
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, theme);
    } catch {
      // ignore
    }
    const root = document.documentElement;
    const media = window.matchMedia("(prefers-color-scheme: dark)");

    const apply = () => {
      const shouldDark = theme === "dark" || (theme === "system" && media.matches);
      root.classList.toggle("dark", shouldDark);
    };
    apply();
    media.addEventListener("change", apply);
    return () => media.removeEventListener("change", apply);
  }, [theme]);

  // Persist session & URL query param
  useEffect(() => {
    savePersistedState({ sessionId, sessionMode, runIds, activeRunId });
    const url = new URL(window.location.href);
    if (activeRunId) {
      url.searchParams.set("run", activeRunId);
    } else {
      url.searchParams.delete("run");
    }
    window.history.replaceState(null, "", url.toString());
  }, [sessionId, sessionMode, runIds, activeRunId]);

  const ingestRunView = useCallback((view: RunView) => {
    if (view.last_event_seq !== undefined) {
      const previous = latestProjection.current.get(view.run_id) ?? 0;
      if (view.last_event_seq < previous) return;
      latestProjection.current.set(view.run_id, view.last_event_seq);
    }
    setRunsById((prev) => ({ ...prev, [view.run_id]: view }));
    setApprovalsByRun((prev) => ({
      ...prev,
      [view.run_id]: mergeApprovalsHistory(prev[view.run_id] || [], view),
    }));
    if (Array.isArray(view.followups)) {
      setFollowUpsByRun((prev) => ({ ...prev, [view.run_id]: view.followups || [] }));
    }
    setSessionId((prev) => prev || view.session_id);
    setSessionMode(view.mode);
    setRunIds((prev) => (prev.includes(view.run_id) ? prev : [...prev, view.run_id]));
  }, []);

  const refreshTelemetry = useCallback(async (runId: string) => {
    setTelemetryLoading(true);
    try {
      const data = await fetchTelemetry(runId);
      setTelemetryByRun((prev) => ({ ...prev, [runId]: data }));
    } catch {
      // Telemetry endpoint might not be ready on very old snapshots; fallback uses SSE events
    } finally {
      setTelemetryLoading(false);
    }
  }, []);

  const refreshFollowUps = useCallback(async (runId: string) => {
    try {
      const items = await listFollowUps(runId);
      setFollowUpsByRun((prev) => ({ ...prev, [runId]: items }));
    } catch {
      // optional until run is sealed or endpoint available
    }
  }, []);

  const refreshRun = useCallback(
    async (runId: string) => {
      try {
        const view = await getRun(runId);
        ingestRunView(view);
        if (isTerminalPhase(view.state)) {
          void refreshFollowUps(runId);
        }
        return view;
      } catch (err) {
        if (err instanceof Error) {
          setGlobalError(err.message);
        }
        return null;
      }
    },
    [ingestRunView, refreshFollowUps],
  );

  // Restore persisted runs on mount (e.g. after browser refresh)
  useEffect(() => {
    if (initial.runIds.length === 0) return;
    for (const id of initial.runIds) {
      void refreshRun(id);
    }
    if (initial.activeRunId) {
      void refreshTelemetry(initial.activeRunId);
    }
  }, [initial.activeRunId, initial.runIds, refreshRun, refreshTelemetry]);

  // Gapless SSE subscription for activeRunId using Last-Event-ID & strict seq deduplication
  useEffect(() => {
    if (!activeRunId) {
      setSseConnected(false);
      return;
    }

    const existingEvents = loadPersistedEvents(activeRunId);
    const maxLocalSeq = existingEvents.reduce((acc, item) => Math.max(acc, item.seq), 0);
    const initialCursor = Math.max(maxLocalSeq, getStoredCursor(activeRunId));

    const scheduleRefresh = () => {
      if (refreshTimerRef.current !== null) return;
      refreshTimerRef.current = window.setTimeout(() => {
        refreshTimerRef.current = null;
        void refreshRun(activeRunId);
        void refreshTelemetry(activeRunId);
      }, 120);
    };

    const unsubscribe = subscribeRunEvents(activeRunId, initialCursor, {
      onStatusChange: (connected) => setSseConnected(connected),
      onEvent: (event) => {
        setEventsByRun((prev) => {
          const current = prev[activeRunId] || [];
          if (current.some((item) => item.seq === event.seq)) {
            return prev;
          }
          const next = [...current, event].sort((a, b) => a.seq - b.seq);
          savePersistedEvents(activeRunId, next);
          return { ...prev, [activeRunId]: next };
        });
        scheduleRefresh();
      },
    });

    void refreshTelemetry(activeRunId);

    return () => {
      if (refreshTimerRef.current !== null) {
        window.clearTimeout(refreshTimerRef.current);
        refreshTimerRef.current = null;
      }
      unsubscribe();
    };
  }, [activeRunId, refreshRun, refreshTelemetry]);

  const activeRun = activeRunId ? runsById[activeRunId] || null : null;
  const activeApprovals = activeRunId ? approvalsByRun[activeRunId] || [] : [];
  const activeEvents = activeRunId ? eventsByRun[activeRunId] || [] : [];
  const activeFollowUps = activeRunId ? followUpsByRun[activeRunId] || [] : [];
  const activeTelemetry = activeRunId ? telemetryByRun[activeRunId] || null : null;
  const activeConflict = activeRunId ? conflictByRun[activeRunId] || null : null;
  const maxSeenSeq = activeEvents.reduce((acc, e) => Math.max(acc, e.seq), 0);

  // Handlers
  const handleLaunchRun = async (mode: ResearchMode, payload: Record<string, unknown>) => {
    setBusy(true);
    setGlobalError(null);
    try {
      let targetSessionId = sessionId;
      if (!targetSessionId || sessionMode !== mode) {
        const createdSession = await createSession(mode);
        targetSessionId = createdSession.session_id;
        setSessionId(targetSessionId);
        setSessionMode(mode);
      }
      const createdRun = await createRun(targetSessionId, payload);
      ingestRunView(createdRun);
      setActiveRunId(createdRun.run_id);
      setLaunchOpen(false);
      setConflictByRun((prev) => ({ ...prev, [createdRun.run_id]: null }));
      void refreshTelemetry(createdRun.run_id);
    } catch (err) {
      setGlobalError(err instanceof Error ? err.message : "创建调研运行失败");
    } finally {
      setBusy(false);
    }
  };

  const handleReviseSpec = async (payload: {
    subject_version: number;
    draft?: Record<string, unknown>;
    message?: string;
  }) => {
    if (!activeRun) return;
    setBusy(true);
    setGlobalError(null);
    try {
      const updated = await reviseSpec(activeRun.run_id, payload);
      setConflictByRun((prev) => ({ ...prev, [activeRun.run_id]: null }));
      ingestRunView(updated);
      void refreshTelemetry(activeRun.run_id);
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setConflictByRun((prev) => ({
          ...prev,
          [activeRun.run_id]: `旧版草案已失效并被拦截（409：${err.detail}），已自动同步最新待确认版本。`,
        }));
        await refreshRun(activeRun.run_id);
      } else {
        setGlobalError(err instanceof Error ? err.message : "更新规格草案失败");
      }
    } finally {
      setBusy(false);
    }
  };

  const handleRevisePlan = async (payload: {
    subject_version: number;
    draft?: Record<string, unknown>;
    message?: string;
  }) => {
    if (!activeRun) return;
    setBusy(true);
    setGlobalError(null);
    try {
      const updated = await revisePlan(activeRun.run_id, payload);
      setConflictByRun((prev) => ({ ...prev, [activeRun.run_id]: null }));
      ingestRunView(updated);
      void refreshTelemetry(activeRun.run_id);
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setConflictByRun((prev) => ({
          ...prev,
          [activeRun.run_id]: `旧版计划已失效并被拦截（409：${err.detail}），已自动同步最新待确认计划。`,
        }));
        await refreshRun(activeRun.run_id);
      } else {
        setGlobalError(err instanceof Error ? err.message : "更新取证计划失败");
      }
    } finally {
      setBusy(false);
    }
  };

  const handleConfirmApproval = async (decision: {
    approval_id: string;
    subject_version: number;
    subject_hash: string;
    decision_id: string;
  }) => {
    if (!activeRun) return;
    setBusy(true);
    setGlobalError(null);
    try {
      await submitDecision(activeRun.run_id, {
        ...decision,
        background: true,
      });
      setConflictByRun((prev) => ({ ...prev, [activeRun.run_id]: null }));
      await refreshRun(activeRun.run_id);
      void refreshTelemetry(activeRun.run_id);
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setConflictByRun((prev) => ({
          ...prev,
          [activeRun.run_id]: `审批提交被幂等守卫拒绝（409：${err.detail}）。旧版本已失效，请在最新卡片上确认。`,
        }));
        await refreshRun(activeRun.run_id);
      } else {
        setGlobalError(err instanceof Error ? err.message : "提交审批确认失败");
      }
    } finally {
      setBusy(false);
    }
  };

  const handleStopRun = async () => {
    if (!activeRun) return;
    setBusy(true);
    setGlobalError(null);
    try {
      await stopRun(activeRun.run_id);
      await refreshRun(activeRun.run_id);
      void refreshTelemetry(activeRun.run_id);
    } catch (err) {
      setGlobalError(err instanceof Error ? err.message : "提前收束请求失败");
    } finally {
      setBusy(false);
    }
  };

  const handleCancelRun = async () => {
    if (!activeRun) return;
    setBusy(true);
    setGlobalError(null);
    try {
      await cancelRun(activeRun.run_id);
      await refreshRun(activeRun.run_id);
      void refreshTelemetry(activeRun.run_id);
    } catch (err) {
      setGlobalError(err instanceof Error ? err.message : "取消运行请求失败");
    } finally {
      setBusy(false);
    }
  };

  const handleAskFollowUp = async (question: string) => {
    if (!activeRun) return;
    setBusy(true);
    setGlobalError(null);
    try {
      const created = await createFollowUp(activeRun.run_id, question);
      setFollowUpsByRun((prev) => {
        const list = prev[activeRun.run_id] || [];
        if (list.some((f) => f.followup_id === created.followup_id)) return prev;
        return { ...prev, [activeRun.run_id]: [...list, created] };
      });
      void refreshTelemetry(activeRun.run_id);
    } catch (err) {
      setGlobalError(err instanceof Error ? err.message : "封板追问请求失败");
    } finally {
      setBusy(false);
    }
  };

  const handleDeriveCrossCommitRun = async (repositories: RepositorySpec[]) => {
    if (!activeRun || !sessionId) return;
    setBusy(true);
    setGlobalError(null);
    try {
      const derived = await createRun(sessionId, {
        mode: activeRun.mode,
        baseline_run_id: activeRun.run_id,
        repositories,
        budget_micro: activeRun.budget.budget_micro,
        verify_floor_micro: activeRun.budget.verify_floor_micro,
        synthesize_floor_micro: activeRun.budget.synthesize_floor_micro,
        token_limit: activeRun.budget.token_limit,
      });
      ingestRunView(derived);
      setActiveRunId(derived.run_id);
      setMobilePane("left");
      void refreshTelemetry(derived.run_id);
    } catch (err) {
      setGlobalError(err instanceof Error ? err.message : "创建跨版本复核运行失败");
    } finally {
      setBusy(false);
    }
  };

  const handleOpenEvidence = (evidenceId: string) => {
    setActiveEvidenceId(evidenceId);
  };

  return (
    <div className="min-h-screen bg-stone-100/80 text-stone-900 transition-colors dark:bg-zinc-950 dark:text-zinc-100">
      {/* Top Navigation Bar */}
      <header className="sticky top-0 z-30 border-b border-stone-200/90 bg-white/95 backdrop-blur-xs dark:border-zinc-800 dark:bg-zinc-900/95">
        <div className="mx-auto flex max-w-[1600px] flex-wrap items-center justify-between gap-3 px-4 py-2.5 sm:px-6">
          <div className="flex items-center gap-3">
            <div className="flex h-8 w-8 items-center justify-center rounded-xl bg-teal-700 font-mono text-xs font-bold text-white shadow-xs dark:bg-teal-600">
              RR
            </div>
            <div>
              <div className="flex items-center gap-2">
                <h1 className="text-sm font-bold tracking-tight text-stone-900 dark:text-zinc-100">
                  开源仓库证据驱动调研工作台
                </h1>
                {sessionId && (
                  <span
                    data-testid="session-badge"
                    className="rounded-md border border-stone-200 bg-stone-50 px-2 py-0.5 font-mono text-[11px] text-stone-600 dark:border-zinc-800 dark:bg-zinc-950 dark:text-zinc-400"
                  >
                    Session {sessionId.slice(0, 8)} · {MODE_LABELS[sessionMode].title}
                  </span>
                )}
              </div>
              <p className="hidden text-[11px] text-stone-500 sm:block dark:text-zinc-400">
                裸仓固定 Commit 零代码执行 · 机械与语义双阶核验 · 整数微元精确计量
              </p>
            </div>
          </div>

          {/* Right Header Controls: Run Switcher + SSE Status + Theme Switcher */}
          <div className="flex flex-wrap items-center gap-2">
            {runIds.length > 0 && (
              <div
                className="flex flex-wrap items-center gap-1 rounded-xl border border-stone-200 bg-stone-50 p-1 dark:border-zinc-800 dark:bg-zinc-950"
                aria-label="会话内运行记录切换"
              >
                {runIds.map((id, idx) => {
                  const r = runsById[id];
                  const selected = id === activeRunId;
                  return (
                    <button
                      key={id}
                      type="button"
                      data-testid={`run-pill-${idx}`}
                      onClick={() => setActiveRunId(id)}
                      className={`inline-flex items-center gap-1 rounded-lg px-2.5 py-1 font-mono text-[11px] font-medium transition ${
                        selected
                          ? "bg-teal-700 text-white shadow-xs dark:bg-teal-600"
                          : "text-stone-600 hover:bg-stone-200/70 dark:text-zinc-400 dark:hover:bg-zinc-800"
                      }`}
                    >
                      <span>Run #{idx + 1}</span>
                      {r?.baseline_run_id && (
                        <GitPullRequestDraft className="h-3 w-3 opacity-85" />
                      )}
                      {r && (
                        <span className="opacity-85">· {PHASE_LABELS[r.state] || r.state}</span>
                      )}
                    </button>
                  );
                })}
              </div>
            )}

            {activeRunId && (
              <div
                data-testid="sse-connection-indicator"
                data-max-seq={maxSeenSeq}
                className="inline-flex items-center gap-1.5 rounded-xl border border-stone-200 bg-stone-50 px-2.5 py-1 text-[11px] text-stone-600 dark:border-zinc-800 dark:bg-zinc-950 dark:text-zinc-400"
              >
                <Radio
                  className={`h-3 w-3 ${
                    sseConnected ? "text-emerald-600 dark:text-emerald-400" : "text-amber-500"
                  }`}
                />
                <span>{sseConnected ? "事件流在线" : "断线重连待命"}</span>
                <span className="font-mono font-semibold" data-testid="sse-seq-counter">
                  seq #{maxSeenSeq}
                </span>
              </div>
            )}

            {/* Theme Switcher */}
            <div
              role="group"
              aria-label="主题外观切换"
              data-testid="theme-switcher"
              className="inline-flex items-center rounded-xl border border-stone-200 bg-stone-50 p-0.5 text-xs dark:border-zinc-800 dark:bg-zinc-950"
            >
              <button
                type="button"
                data-testid="theme-btn-light"
                aria-label="浅色主题"
                onClick={() => setTheme("light")}
                className={`inline-flex items-center gap-1 rounded-lg px-2 py-1 text-[11px] font-medium transition ${
                  theme === "light"
                    ? "bg-white text-stone-900 shadow-2xs dark:bg-zinc-800 dark:text-zinc-100"
                    : "text-stone-500 hover:text-stone-800 dark:text-zinc-400"
                }`}
              >
                <Sun className="h-3.5 w-3.5" />
                <span className="hidden sm:inline">浅色</span>
              </button>
              <button
                type="button"
                data-testid="theme-btn-dark"
                aria-label="深色主题"
                onClick={() => setTheme("dark")}
                className={`inline-flex items-center gap-1 rounded-lg px-2 py-1 text-[11px] font-medium transition ${
                  theme === "dark"
                    ? "bg-white text-stone-900 shadow-2xs dark:bg-zinc-800 dark:text-zinc-100"
                    : "text-stone-500 hover:text-stone-800 dark:text-zinc-400"
                }`}
              >
                <Moon className="h-3.5 w-3.5" />
                <span className="hidden sm:inline">深色</span>
              </button>
              <button
                type="button"
                data-testid="theme-btn-system"
                aria-label="跟随系统主题"
                onClick={() => setTheme("system")}
                className={`inline-flex items-center gap-1 rounded-lg px-2 py-1 text-[11px] font-medium transition ${
                  theme === "system"
                    ? "bg-white text-stone-900 shadow-2xs dark:bg-zinc-800 dark:text-zinc-100"
                    : "text-stone-500 hover:text-stone-800 dark:text-zinc-400"
                }`}
              >
                <Monitor className="h-3.5 w-3.5" />
                <span className="hidden sm:inline">系统</span>
              </button>
            </div>
          </div>
        </div>

        {/* Narrow-screen Two-Column Collapsible Switcher (< lg) */}
        <div
          data-testid="mobile-pane-switcher"
          className="grid grid-cols-2 border-t border-stone-200 bg-stone-50/90 px-4 py-1.5 lg:hidden dark:border-zinc-800 dark:bg-zinc-950/90"
        >
          <button
            type="button"
            data-testid="mobile-tab-left"
            onClick={() => setMobilePane("left")}
            className={`rounded-lg py-1.5 text-xs font-semibold transition ${
              mobilePane === "left"
                ? "bg-teal-700 text-white shadow-2xs dark:bg-teal-600"
                : "text-stone-600 dark:text-zinc-400"
            }`}
          >
            会话与确认流
          </button>
          <button
            type="button"
            data-testid="mobile-tab-right"
            onClick={() => setMobilePane("right")}
            className={`rounded-lg py-1.5 text-xs font-semibold transition ${
              mobilePane === "right"
                ? "bg-teal-700 text-white shadow-2xs dark:bg-teal-600"
                : "text-stone-600 dark:text-zinc-400"
            }`}
          >
            对比报告与遥测
          </button>
        </div>
      </header>

      {/* Global Error Banner */}
      {globalError && (
        <div className="mx-auto mt-3 max-w-[1600px] px-4 sm:px-6">
          <div
            data-testid="global-error-banner"
            className="flex items-center justify-between gap-3 rounded-2xl border border-rose-300 bg-rose-50 px-4 py-2.5 text-xs text-rose-900 dark:border-rose-900 dark:bg-rose-950/50 dark:text-rose-200"
          >
            <div className="flex items-center gap-2">
              <AlertCircle className="h-4 w-4 shrink-0 text-rose-600" />
              <span>{globalError}</span>
            </div>
            <button
              type="button"
              onClick={() => setGlobalError(null)}
              className="rounded-lg px-2 py-0.5 text-[11px] font-medium hover:bg-rose-100 dark:hover:bg-rose-900/50"
            >
              关闭
            </button>
          </div>
        </div>
      )}

      {/* Main Two-Column Responsive Grid */}
      <main className="mx-auto grid max-w-[1600px] grid-cols-1 gap-5 px-4 py-5 sm:px-6 lg:grid-cols-12">
        {/* LEFT COLUMN: Continuous Session Interaction Stream */}
        <section
          aria-label="会话审批与进度交互栏"
          data-testid="left-session-column"
          className={`space-y-4 lg:col-span-5 ${
            mobilePane === "left" ? "block" : "hidden lg:block"
          }`}
        >
          {/* New Research Collapsible Launcher */}
          {runIds.length > 0 && (
            <div className="flex items-center justify-between rounded-2xl border border-stone-200 bg-white px-4 py-2.5 shadow-2xs dark:border-zinc-800 dark:bg-zinc-900">
              <span className="text-xs font-medium text-stone-700 dark:text-zinc-300">
                当前会话共 {runIds.length} 次调研运行
              </span>
              <button
                type="button"
                data-testid="toggle-launch-form-btn"
                onClick={() => setLaunchOpen((prev) => !prev)}
                className="inline-flex items-center gap-1.5 rounded-xl border border-stone-300 bg-stone-50 px-3 py-1 text-xs font-semibold text-stone-800 hover:bg-stone-100 dark:border-zinc-700 dark:bg-zinc-800 dark:text-zinc-100"
              >
                <PlusCircle className="h-3.5 w-3.5 text-teal-600" />
                <span>{launchOpen ? "收起新建表单" : "发起新一轮调研"}</span>
                {launchOpen ? (
                  <ChevronUp className="h-3.5 w-3.5" />
                ) : (
                  <ChevronDown className="h-3.5 w-3.5" />
                )}
              </button>
            </div>
          )}

          {launchOpen && <LaunchForm busy={busy} onLaunch={handleLaunchRun} />}

          {/* Active Run Status, Phase Stepper & Two-Tier Active Controls */}
          {activeRun && (
            <div
              data-testid="active-run-status-card"
              data-run-state={activeRun.state}
              className="rounded-2xl border border-stone-200 bg-white p-4 shadow-xs dark:border-zinc-800 dark:bg-zinc-900"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-mono text-xs font-bold text-stone-900 dark:text-zinc-100">
                    Run {activeRun.run_id.slice(0, 10)}
                  </span>
                  <span className="rounded-md bg-stone-100 px-2 py-0.5 text-[11px] font-medium text-stone-700 dark:bg-zinc-800 dark:text-zinc-300">
                    {MODE_LABELS[activeRun.mode].title}
                  </span>
                  {typeof activeRun.revision === "number" && (
                    <span
                      data-testid="run-revision-badge"
                      className="rounded-md border border-stone-200 px-1.5 py-0.5 font-mono text-[11px] text-stone-500 dark:border-zinc-700 dark:text-zinc-400"
                    >
                      rev #{activeRun.revision}
                    </span>
                  )}
                  {activeRun.baseline_run_id && (
                    <span
                      data-testid="baseline-run-badge"
                      className="rounded-md bg-indigo-100 px-2 py-0.5 font-mono text-[11px] font-medium text-indigo-900 dark:bg-indigo-950/70 dark:text-indigo-300"
                    >
                      派生自 {activeRun.baseline_run_id.slice(0, 8)}
                    </span>
                  )}
                </div>

                <span
                  data-testid="run-phase-badge"
                  className={`inline-flex items-center gap-1.5 rounded-full px-3 py-0.5 text-xs font-semibold ${
                    activeRun.state === "DONE"
                      ? "bg-emerald-100 text-emerald-900 dark:bg-emerald-950 dark:text-emerald-300"
                      : activeRun.state === "PARTIAL"
                        ? "bg-amber-100 text-amber-900 dark:bg-amber-950 dark:text-amber-300"
                        : activeRun.state === "FAILED"
                          ? "bg-rose-100 text-rose-900 dark:bg-rose-950 dark:text-rose-300"
                          : "bg-teal-100 text-teal-900 dark:bg-teal-950 dark:text-teal-300"
                  }`}
                >
                  {!isTerminalPhase(activeRun.state) &&
                    activeRun.state !== "WAIT_SPEC" &&
                    activeRun.state !== "WAIT_PLAN" && (
                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                    )}
                  {activeRun.state === "DONE" && <CheckCircle2 className="h-3.5 w-3.5" />}
                  <span>{PHASE_LABELS[activeRun.state] || activeRun.state}</span>
                </span>
              </div>

              {/* Phase Progress Pills */}
              <div className="mt-3 flex flex-wrap gap-1">
                {ORDERED_PHASES.map((phase) => {
                  const displayPhase =
                    phase === "DONE" && isTerminalPhase(activeRun.state)
                      ? activeRun.state
                      : phase;
                  const currentIdx = isTerminalPhase(activeRun.state)
                    ? ORDERED_PHASES.length - 1
                    : ORDERED_PHASES.indexOf(activeRun.state);
                  const stepIdx = ORDERED_PHASES.indexOf(phase);
                  const isCurrent = stepIdx === currentIdx;
                  const isPassed = stepIdx < currentIdx;

                  return (
                    <span
                      key={phase}
                      className={`rounded-md px-2 py-0.5 text-[10px] font-medium ${
                        isCurrent
                          ? displayPhase === "FAILED"
                            ? "bg-rose-600 text-white"
                            : displayPhase === "PARTIAL"
                              ? "bg-amber-500 text-stone-950"
                              : "bg-teal-700 text-white dark:bg-teal-600"
                          : isPassed
                            ? "bg-teal-50 text-teal-800 dark:bg-teal-950/50 dark:text-teal-300"
                            : "bg-stone-100 text-stone-400 dark:bg-zinc-800/70 dark:text-zinc-500"
                      }`}
                    >
                      {PHASE_LABELS[displayPhase] || displayPhase}
                    </span>
                  );
                })}
              </div>

              {/* Quick Budget Strip */}
              <div className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-xl bg-stone-50 px-3 py-2 text-[11px] text-stone-600 dark:bg-zinc-950 dark:text-zinc-400">
                <span>
                  已花费 <strong className="font-mono">{formatMicro(activeRun.budget.spent_micro)}</strong>
                </span>
                <span>
                  上限{" "}
                  <span className="font-mono">
                    {activeRun.budget.budget_micro.toLocaleString("zh-CN")} 微元
                  </span>
                </span>
              </div>

              {/* Two-Tier Active Controls during RESEARCH */}
              {activeRun.state === "RESEARCH" && (
                <div
                  data-testid="research-active-controls"
                  className="mt-3 flex flex-wrap items-center gap-2 rounded-xl border border-amber-200 bg-amber-50/60 p-3 dark:border-amber-900/60 dark:bg-amber-950/25"
                >
                  <button
                    type="button"
                    disabled={busy}
                    data-testid="stop-run-btn"
                    onClick={handleStopRun}
                    className="inline-flex flex-1 items-center justify-center gap-1.5 rounded-xl bg-amber-600 px-3 py-2 text-xs font-semibold text-white shadow-2xs transition hover:bg-amber-700 disabled:opacity-50"
                  >
                    <StopCircle className="h-4 w-4" />
                    <span>停止剩余探索并立即出报告</span>
                  </button>
                  <button
                    type="button"
                    disabled={busy}
                    data-testid="cancel-run-btn"
                    onClick={handleCancelRun}
                    className="inline-flex items-center justify-center gap-1.5 rounded-xl border border-rose-300 bg-white px-3 py-2 text-xs font-semibold text-rose-700 transition hover:bg-rose-50 disabled:opacity-50 dark:border-rose-800 dark:bg-zinc-900 dark:text-rose-300"
                  >
                    <OctagonX className="h-4 w-4" />
                    <span>取消运行</span>
                  </button>
                </div>
              )}

              {(activeRun.state === "DISCOVER" || activeRun.state === "SKIM") && (
                <div className="mt-3 flex justify-end">
                  <button
                    type="button"
                    disabled={busy}
                    data-testid="cancel-run-btn"
                    onClick={handleCancelRun}
                    className="inline-flex items-center gap-1.5 rounded-xl border border-rose-300 bg-white px-3 py-1.5 text-xs font-medium text-rose-700 hover:bg-rose-50 disabled:opacity-50 dark:border-rose-800 dark:bg-zinc-900 dark:text-rose-300"
                  >
                    <OctagonX className="h-3.5 w-3.5" />
                    <span>取消运行</span>
                  </button>
                </div>
              )}
            </div>
          )}

          {/* Approval Cards Stream (including grayed-out SUPERSEDED cards + active PENDING card) */}
          {activeRun &&
            activeApprovals.map((approval) => (
              <ApprovalCard
                key={`${approval.approval_id}-v${approval.subject_version}-${approval.status}`}
                mode={activeRun.mode}
                budget={activeRun.budget}
                approval={approval}
                busy={busy}
                conflictNotice={approval.status === "PENDING" ? activeConflict : null}
                onReviseSpec={handleReviseSpec}
                onRevisePlan={handleRevisePlan}
                onConfirm={handleConfirmApproval}
              />
            ))}

          {/* Sealed Run FollowUp & Cross-Commit Derived Run Controls */}
          {activeRun && (activeRun.state === "DONE" || activeRun.state === "PARTIAL") && (
            <SealedRunActions
              run={activeRun}
              followUps={activeFollowUps}
              busy={busy}
              onAskFollowUp={handleAskFollowUp}
              onDeriveCrossCommitRun={handleDeriveCrossCommitRun}
              onOpenEvidence={handleOpenEvidence}
            />
          )}

          {/* Compact Monotonic Event Timeline Digest */}
          {activeRun && activeEvents.length > 0 && (
            <details className="rounded-2xl border border-stone-200 bg-white px-4 py-3 text-xs shadow-2xs dark:border-zinc-800 dark:bg-zinc-900">
              <summary className="cursor-pointer font-semibold text-stone-700 select-none dark:text-zinc-300">
                实时事件流轨迹（共 {activeEvents.length} 条单调 seq 记录，最新 #{maxSeenSeq}）
              </summary>
              <div
                data-testid="event-stream-log"
                className="mt-2.5 max-h-52 space-y-1 overflow-y-auto font-mono text-[11px]"
              >
                {activeEvents.slice(-40).map((ev) => (
                  <div
                    key={ev.seq}
                    data-testid={`sse-event-row-${ev.seq}`}
                    className="flex items-center justify-between gap-2 rounded-lg bg-stone-50 px-2.5 py-1 text-stone-600 dark:bg-zinc-950 dark:text-zinc-400"
                  >
                    <span className="truncate">
                      <strong className="text-teal-700 dark:text-teal-400">#{ev.seq}</strong>{" "}
                      {ev.type}
                      {ev.phase ? ` → ${String(ev.phase)}` : ""}
                      {ev.state ? ` (${String(ev.state)})` : ""}
                    </span>
                    {typeof ev.spent_micro === "number" && (
                      <span className="shrink-0 text-[10px]">+{ev.spent_micro} 微元</span>
                    )}
                  </div>
                ))}
              </div>
            </details>
          )}
        </section>

        {/* RIGHT COLUMN: Report (Matrix -> Verdicts) & Telemetry Tabs */}
        <section
          aria-label="结构化对比报告与运行遥测栏"
          data-testid="right-report-column"
          className={`space-y-4 lg:col-span-7 ${
            mobilePane === "right" ? "block" : "hidden lg:block"
          }`}
        >
          {/* Right Pane Tab Bar */}
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-2xl border border-stone-200 bg-white p-2 shadow-2xs dark:border-zinc-800 dark:bg-zinc-900">
            <div className="flex items-center gap-1.5" role="tablist" aria-label="右栏视图切换">
              <button
                type="button"
                role="tab"
                aria-selected={rightTab === "report"}
                data-testid="tab-btn-report"
                onClick={() => setRightTab("report")}
                className={`inline-flex items-center gap-1.5 rounded-xl px-3.5 py-1.5 text-xs font-semibold transition ${
                  rightTab === "report"
                    ? "bg-teal-700 text-white shadow-2xs dark:bg-teal-600"
                    : "text-stone-600 hover:bg-stone-100 dark:text-zinc-400 dark:hover:bg-zinc-800"
                }`}
              >
                <FileSpreadsheet className="h-3.5 w-3.5" />
                <span>结构化对比报告</span>
              </button>

              <button
                type="button"
                role="tab"
                aria-selected={rightTab === "telemetry"}
                data-testid="tab-btn-telemetry"
                onClick={() => {
                  setRightTab("telemetry");
                  if (activeRunId) void refreshTelemetry(activeRunId);
                }}
                className={`inline-flex items-center gap-1.5 rounded-xl px-3.5 py-1.5 text-xs font-semibold transition ${
                  rightTab === "telemetry"
                    ? "bg-teal-700 text-white shadow-2xs dark:bg-teal-600"
                    : "text-stone-600 hover:bg-stone-100 dark:text-zinc-400 dark:hover:bg-zinc-800"
                }`}
              >
                <Activity className="h-3.5 w-3.5" />
                <span>运行遥测面板</span>
              </button>
            </div>

            {activeRun?.report && (
              <span
                data-testid="report-seal-badge"
                className={`rounded-full px-2.5 py-0.5 text-[11px] font-semibold ${
                  activeRun.report.state === "DONE"
                    ? "bg-emerald-100 text-emerald-900 dark:bg-emerald-950 dark:text-emerald-300"
                    : "bg-amber-100 text-amber-900 dark:bg-amber-950 dark:text-amber-300"
                }`}
              >
                {activeRun.report.state === "DONE"
                  ? "完整封板报告 (DONE)"
                  : "部分收束封板报告 (PARTIAL)"}
              </span>
            )}
          </div>

          {/* Right Pane Content */}
          {!activeRun ? (
            <div
              data-testid="empty-workbench-placeholder"
              className="flex min-h-[420px] flex-col items-center justify-center rounded-2xl border border-dashed border-stone-300 bg-white/70 p-8 text-center dark:border-zinc-800 dark:bg-zinc-900/50"
            >
              <FileSpreadsheet className="h-10 w-10 text-stone-400 dark:text-zinc-600" />
              <h2 className="mt-3 text-sm font-semibold text-stone-800 dark:text-zinc-200">
                在左栏启动调研后，此处将实时呈现对比矩阵、跨仓裁决与微元遥测
              </h2>
              <p className="mt-1 max-w-md text-xs leading-relaxed text-stone-500 dark:text-zinc-400">
                每一条结论均绑定目标仓库固定 Commit 的原始文件、行号与字节 SHA-256，点击任意证据编号即可展开上下 20 行只读源码现场核对。
              </p>
            </div>
          ) : rightTab === "telemetry" ? (
            <TelemetryPanel
              budget={activeRun.budget}
              priceBook={activeRun.price_book}
              telemetry={activeTelemetry}
              events={activeEvents}
              loading={telemetryLoading}
              onRefresh={() => void refreshTelemetry(activeRun.run_id)}
            />
          ) : activeRun.report ? (
            <MatrixReportView report={activeRun.report} onOpenEvidence={handleOpenEvidence} />
          ) : activeRun.state === "FAILED" ? (
            <div
              data-testid="failed-run-placeholder"
              className="rounded-2xl border border-rose-200 bg-white p-8 text-center dark:border-rose-900/60 dark:bg-zinc-900"
            >
              <OctagonX className="mx-auto h-9 w-9 text-rose-500" />
              <h3 className="mt-2.5 text-sm font-semibold text-stone-900 dark:text-zinc-100">
                本次运行已终止封板（FAILED）
              </h3>
              <p className="mt-1 text-xs text-stone-500 dark:text-zinc-400">
                运行已被主动取消或因无可推进快照终止，可切换至「运行遥测面板」查看已结算的微元账单明细。
              </p>
            </div>
          ) : (
            <div
              data-testid="pending-report-placeholder"
              className="flex min-h-[380px] flex-col items-center justify-center rounded-2xl border border-stone-200 bg-white p-8 text-center shadow-2xs dark:border-zinc-800 dark:bg-zinc-900"
            >
              <Loader2 className="h-8 w-8 animate-spin text-teal-600" />
              <h3 className="mt-3 text-sm font-semibold text-stone-900 dark:text-zinc-100">
                当前阶段：{PHASE_LABELS[activeRun.state] || activeRun.state}
              </h3>
              <p className="mt-1 max-w-md text-xs leading-relaxed text-stone-500 dark:text-zinc-400">
                {activeRun.state === "WAIT_SPEC" || activeRun.state === "WAIT_PLAN"
                  ? "请在左栏核对并确认当前待批草案，确认后系统将自动推进并生成对比矩阵。"
                  : "正在固定 Commit 裸仓快照上只读取证与双阶核验，您也可随时切换到上方「运行遥测面板」查看实时预算消耗。"}
              </p>
            </div>
          )}
        </section>
      </main>

      {/* Slide-over Read-Only Source Evidence Drawer */}
      {activeRun && (
        <EvidenceDrawer
          runId={activeRun.run_id}
          evidenceId={activeEvidenceId}
          onClose={() => setActiveEvidenceId(null)}
        />
      )}
    </div>
  );
}
export default App;
