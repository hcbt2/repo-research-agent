import { Check, Copy, Expand, FileCode2, Minimize2, ShieldAlert, X } from "lucide-react";
import { useEffect, useState } from "react";
import { fetchEvidenceContext } from "../api";
import { shortEvidenceTag } from "../format";
import type { ClaimRecord, EvidenceContextResponse } from "../types";

interface EvidenceDrawerProps {
  runId: string;
  claims: ClaimRecord[];
  onTrace: (id: string) => void;
  evidenceId: string | null;
  onClose: () => void;
}

export function EvidenceDrawer({ claims, onTrace, runId, evidenceId, onClose }: EvidenceDrawerProps) {
  const [beforeCount, setBeforeCount] = useState(0);
  const [afterCount, setAfterCount] = useState(0);
  const [data, setData] = useState<EvidenceContextResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    setBeforeCount(0);
    setAfterCount(0);
    setCopied(false);
  }, [runId, evidenceId]);

  useEffect(() => {
    if (!evidenceId) {
      setData(null);
      setError(null);
      return;
    }
    let cancelled = false;
    setLoading(true);
    setError(null);
    fetchEvidenceContext(runId, evidenceId, beforeCount, afterCount)
      .then((res) => {
        if (!cancelled) {
          setData(res);
          setLoading(false);
        }
      })
      .catch((err: unknown) => {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "源码切片加载失败");
          setLoading(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [runId, evidenceId, beforeCount, afterCount]);

  useEffect(() => {
    if (!evidenceId) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [evidenceId, onClose]);

  if (!evidenceId) return null;

  const handleCopyRepoSha = async () => {
    if (!data?.repo_at_sha) return;
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(data.repo_at_sha);
      } else {
        throw new Error("clipboard unavailable");
      }
    } catch {
      const textarea = document.createElement("textarea");
      textarea.value = data.repo_at_sha;
      textarea.style.position = "fixed";
      textarea.style.opacity = "0";
      document.body.appendChild(textarea);
      textarea.select();
      document.execCommand("copy");
      document.body.removeChild(textarea);
    }
    setCopied(true);
    window.setTimeout(() => setCopied(false), 2000);
  };

  const hasTruncatedLine =
    Boolean(data?.truncated) ||
    Boolean(data?.before.some((l) => l.truncated)) ||
    Boolean(data?.target.some((l) => l.truncated)) ||
    Boolean(data?.after.some((l) => l.truncated));

  return (
    <div
      className="fixed inset-0 z-50 flex justify-end bg-black/40 backdrop-blur-[1px]"
      data-testid="evidence-drawer-backdrop"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <aside
        role="dialog"
        aria-label="只读源码证据抽屉"
        data-testid="evidence-drawer"
        className="flex h-full w-full max-w-2xl flex-col border-l border-stone-200 bg-white shadow-2xl dark:border-zinc-800 dark:bg-zinc-900"
      >
        <div className="flex flex-wrap gap-2 px-5 pt-4 text-xs">
          {claims.filter(c => c.evidence_ids.includes(evidenceId)).map(c =>
            <span key={c.claim_id}>{c.verification?.method ?? "历史核验记录不完整"} {c.verification?.version}
              {c.inherited_from_claim_id && " · 继承后复查"}</span>)}
          <button className="text-teal-700 underline" onClick={() => onTrace(evidenceId)}>查看执行轨迹</button>
        </div>
        <div className="flex items-start justify-between gap-3 border-b border-stone-200 px-5 py-4 dark:border-zinc-800">
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-2">
              <span className="inline-flex items-center gap-1 rounded-md bg-teal-100 px-2 py-0.5 font-mono text-xs font-semibold text-teal-900 dark:bg-teal-950/70 dark:text-teal-300">
                <FileCode2 className="h-3.5 w-3.5" />[{shortEvidenceTag(evidenceId)}]
              </span>
              <span className="rounded-md border border-stone-200 bg-stone-50 px-2 py-0.5 text-[11px] text-stone-600 dark:border-zinc-700 dark:bg-zinc-800 dark:text-zinc-300">
                只读裸仓字节校验
              </span>
              {hasTruncatedLine && (
                <span
                  data-testid="evidence-truncated-badge"
                  className="inline-flex items-center gap-1 rounded-md border border-amber-300 bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-900 dark:border-amber-800 dark:bg-amber-950/60 dark:text-amber-300"
                >
                  <ShieldAlert className="h-3 w-3" /> 超长行已按 4 KB 字节截断展示
                </span>
              )}
            </div>

            {data && (
              <>
                <h3
                  data-testid="evidence-file-path"
                  className="mt-2 truncate font-mono text-sm font-semibold text-stone-900 dark:text-zinc-100"
                >
                  {data.path}
                </h3>
                <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-stone-500 dark:text-zinc-400">
                  <span data-testid="evidence-repo-sha" className="font-mono">
                    {data.repo_at_sha}
                  </span>
                  <button
                    type="button"
                    data-testid="copy-repo-sha-btn"
                    onClick={handleCopyRepoSha}
                    className="inline-flex items-center gap-1 rounded-md border border-stone-300 bg-stone-50 px-2 py-0.5 text-[11px] font-medium text-stone-700 transition hover:bg-stone-100 dark:border-zinc-700 dark:bg-zinc-800 dark:text-zinc-200 dark:hover:bg-zinc-700"
                  >
                    {copied ? (
                      <>
                        <Check className="h-3 w-3 text-emerald-600" />
                        <span>已复制 repo@sha</span>
                      </>
                    ) : (
                      <>
                        <Copy className="h-3 w-3" />
                        <span>复制 repo@sha</span>
                      </>
                    )}
                  </button>
                </div>
                <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 font-mono text-[11px] text-stone-500 dark:text-zinc-400">
                  <span data-testid="evidence-blob-oid">blob {data.blob_oid.slice(0, 12)}</span>
                  <span data-testid="evidence-line-range">
                    行 L{data.start_line}–L{data.end_line}
                  </span>
                  <span>
                    字节 {data.byte_start}..{data.byte_end}
                  </span>
                  <span>sha256 {data.sha256.slice(0, 12)}</span>
                </div>
              </>
            )}
          </div>

          <button
            type="button"
            aria-label="关闭源码抽屉"
            data-testid="close-evidence-drawer"
            onClick={onClose}
            className="rounded-xl p-1.5 text-stone-500 hover:bg-stone-100 hover:text-stone-900 dark:text-zinc-400 dark:hover:bg-zinc-800 dark:hover:text-zinc-100"
          >
            <X className="h-5 w-5" />
          </button>
        </div>

        {/* Body */}
        <div className="flex-1 overflow-y-auto p-4">
          {loading && !data && (
            <div className="py-12 text-center text-xs text-stone-500 dark:text-zinc-400">
              正在从本地裸仓快照回读原始字节切片…
            </div>
          )}

          {error && (
            <div className="rounded-xl border border-rose-200 bg-rose-50 p-4 text-xs text-rose-800 dark:border-rose-900 dark:bg-rose-950/50 dark:text-rose-200">
              {error}
            </div>
          )}

          {data && (
            <div className="space-y-2">
              {/* Expand Before */}
              <div className="flex items-center justify-between">
                <button
                  type="button"
                  data-testid="toggle-before-context-btn"
                  disabled={data.start_line <= 1}
                  onClick={() => setBeforeCount((prev) => (prev === 0 ? 20 : 0))}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-stone-200 bg-stone-50 px-3 py-1 text-xs font-medium text-stone-700 hover:bg-stone-100 disabled:cursor-not-allowed disabled:opacity-40 dark:border-zinc-800 dark:bg-zinc-800/70 dark:text-zinc-300"
                >
                  {beforeCount > 0 ? (
                    <>
                      <Minimize2 className="h-3.5 w-3.5" /> 收起上文上下文
                    </>
                  ) : (
                    <>
                      <Expand className="h-3.5 w-3.5" /> 向上展开 20 行上下文
                    </>
                  )}
                </button>
                {loading && (
                  <span className="text-[11px] text-stone-400">正在同步上下文…</span>
                )}
              </div>

              {/* Code Lines (Pure escaped JSX text, zero HTML injection) */}
              <div className="overflow-x-auto rounded-xl border border-stone-200 bg-stone-50/70 font-mono text-xs dark:border-zinc-800 dark:bg-zinc-950">
                <table className="w-full border-collapse">
                  <tbody>
                    {beforeCount > 0 &&
                      data.before.map((line) => (
                        <tr
                          key={`before-${line.line}`}
                          data-testid={`context-before-line-${line.line}`}
                          className="text-stone-500 dark:text-zinc-500"
                        >
                          <td className="w-14 border-r border-stone-200/80 px-2.5 py-0.5 text-right select-none dark:border-zinc-800">
                            {line.line}
                          </td>
                          <td className="px-3 py-0.5 whitespace-pre">
                            <span>{line.text.replace(/\r?\n$/, "")}</span>
                            {line.truncated && (
                              <span className="ml-2 rounded bg-amber-200/80 px-1.5 py-0.5 text-[10px] font-semibold text-amber-950 dark:bg-amber-900/70 dark:text-amber-200">
                                [该行超 4KB 已截断]
                              </span>
                            )}
                          </td>
                        </tr>
                      ))}

                    {data.target.map((line) => (
                      <tr
                        key={`target-${line.line}`}
                        data-testid={`target-highlight-line-${line.line}`}
                        className="bg-amber-100/75 text-stone-950 dark:bg-teal-950/60 dark:text-teal-50"
                      >
                        <td className="w-14 border-r border-amber-300/80 px-2.5 py-0.5 text-right font-semibold text-amber-900 select-none dark:border-teal-800 dark:text-teal-300">
                          {line.line}
                        </td>
                        <td className="px-3 py-0.5 whitespace-pre">
                          <span>{line.text.replace(/\r?\n$/, "")}</span>
                          {line.truncated && (
                            <span
                              data-testid={`line-truncated-tag-${line.line}`}
                              className="ml-2 rounded bg-amber-300 px-1.5 py-0.5 text-[10px] font-semibold text-amber-950 dark:bg-amber-800 dark:text-amber-100"
                            >
                              [该行超 4KB 已截断]
                            </span>
                          )}
                        </td>
                      </tr>
                    ))}

                    {afterCount > 0 &&
                      data.after.map((line) => (
                        <tr
                          key={`after-${line.line}`}
                          data-testid={`context-after-line-${line.line}`}
                          className="text-stone-500 dark:text-zinc-500"
                        >
                          <td className="w-14 border-r border-stone-200/80 px-2.5 py-0.5 text-right select-none dark:border-zinc-800">
                            {line.line}
                          </td>
                          <td className="px-3 py-0.5 whitespace-pre">
                            <span>{line.text.replace(/\r?\n$/, "")}</span>
                            {line.truncated && (
                              <span className="ml-2 rounded bg-amber-200/80 px-1.5 py-0.5 text-[10px] font-semibold text-amber-950 dark:bg-amber-900/70 dark:text-amber-200">
                                [该行超 4KB 已截断]
                              </span>
                            )}
                          </td>
                        </tr>
                      ))}
                  </tbody>
                </table>
              </div>

              {/* Expand After */}
              <div className="flex items-center justify-between">
                <button
                  type="button"
                  data-testid="toggle-after-context-btn"
                  onClick={() => setAfterCount((prev) => (prev === 0 ? 20 : 0))}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-stone-200 bg-stone-50 px-3 py-1 text-xs font-medium text-stone-700 hover:bg-stone-100 dark:border-zinc-800 dark:bg-zinc-800/70 dark:text-zinc-300"
                >
                  {afterCount > 0 ? (
                    <>
                      <Minimize2 className="h-3.5 w-3.5" /> 收起下文上下文
                    </>
                  ) : (
                    <>
                      <Expand className="h-3.5 w-3.5" /> 向下展开 20 行上下文
                    </>
                  )}
                </button>
              </div>
            </div>
          )}
        </div>
      </aside>
    </div>
  );
}
