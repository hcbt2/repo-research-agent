import { useEffect, useState } from "react";
import { fetchEvents } from "../api";
import type { RunEvent } from "../types";

function ids(e: RunEvent) {
  return [e.claim_id, e.evidence_id, e.verdict_id, ...Array.isArray(e.links) ? e.links : [],
    ...Array.isArray(e.evidence_ids) ? e.evidence_ids : []].filter(Boolean);
}

export function TraceHistory({ runId, focus, live, onEvidence, onClear }: {
  runId: string; focus: string; live: RunEvent[]; onEvidence: (id: string) => void; onClear: () => void;
}) {
  const [past, setPast] = useState<RunEvent[]>([]);
  const [failed, setFailed] = useState(false);
  const [error, setError] = useState(false);
  useEffect(() => {
    let active = true;
    async function load() {
      const rows: RunEvent[] = [];
      while (active) {
        const page = await fetchEvents(runId, rows.at(-1)?.seq ?? 0, 250);
        rows.push(...page);
        if (page.length < 250) break;
      }
      if (active) setPast(rows);
    }
    void load().catch(() => active && setError(true));
    return () => { active = false; };
  }, [runId]);
  const rows = [...new Map([...past, ...live].map(e => [e.seq, e])).values()].sort((a,b) => a.seq-b.seq);
  const byTask = focus.startsWith("task:");
  const direct = rows.filter(e => byTask
    ? Array.isArray(e.task_ids) && e.task_ids.includes(focus.slice(5))
    : ids(e).includes(focus));
  const related = new Set(direct.flatMap(ids));
  const linked = new Set([...direct, ...rows.filter(e => ids(e).some(k => related.has(k)))]);
  const attempts = new Set([...linked].map(e => e.attempt_id).filter(Boolean));
  const selected = rows.filter(e => linked.has(e) || attempts.has(e.attempt_id));
  const workers = new Set(selected.flatMap(e => [e.worker_id, e.snapshot_id]).filter(Boolean));
  const parents = new Set(selected.map(e => e.parent_span_id).filter(Boolean));
  const visible = rows.filter(e => (!focus || linked.has(e) || attempts.has(e.attempt_id)
    || parents.has(e.span_id) || (e.type === "CONTEXT_RESET" && workers.has(e.worker_id))
    || (e.type === "RUN_RESUMED" && Array.isArray(e.worker_ids) && e.worker_ids.some(id => workers.has(id)))) &&
    (!failed || /ERROR|FAILED|UNKNOWN|DENIED|BLOCKED|CONTRADICTED|INSUFFICIENT|INTERRUPTED|DOWNGRADED|UNANSWERED|UNVERIFIED/.test(
      [e.type, e.status, e.state].join(" "))));
  const origin = Number(rows[0]?.created_ms || 0);
  const duration = Math.max(1, Number(rows.at(-1)?.created_ms) - origin);
  return <section className="rounded-xl border border-stone-200 p-4 text-xs dark:border-zinc-800" data-testid="trace-history">
    <div className="mb-3 flex flex-wrap justify-between gap-3">
      <strong>{byTask ? "任务轨迹" : focus ? "结论与来源" : "执行时间线"} · {visible.length}</strong>
      {focus && <button className="underline" onClick={onClear}>全部轨迹</button>}
      <label><input type="checkbox" checked={failed} onChange={e => setFailed(e.target.checked)} /> 仅失败或受阻</label>
    </div>
    {(error || rows.some(e => !e.trace_id)) && <p>历史轨迹不完整</p>}
    {focus && visible.length > 0 && <p className="mb-2">最后记录 · {visible.at(-1)?.type}
      {" "}{String(visible.at(-1)?.reason_code ?? visible.at(-1)?.status ?? "")}</p>}
    <div className="max-h-80 space-y-1 overflow-auto">
      {visible.map(e => {
        const end = Number(e.created_ms) - origin;
        const ms = Number(e.duration_ms || 0);
        const sources = Array.isArray(e.evidence_ids) ? e.evidence_ids : e.evidence_id ? [e.evidence_id] : [];
        return <details key={e.seq} className="rounded bg-stone-50 p-2 dark:bg-zinc-950">
          <summary className="cursor-pointer break-all">
            #{e.seq} {String(e.phase ?? "")} {e.type} {String(e.tool ?? e.method ?? e.purpose ?? "")}
            {" "}{String(e.reason_code ?? e.status ?? e.state ?? "")} {String(e.snapshot_id ?? e.worker_id ?? "").slice(0,8)}
            {ms > 0 && <span> · {ms} ms</span>}
            {origin > 0 && <div className="mt-1 h-1 rounded bg-teal-600"
              style={{ marginLeft: Math.max(0, (end-ms)/duration*99)+"%", width: Math.max(0.5,ms/duration*99)+"%" }} />}
          </summary>
          {sources.map(id => <button key={id} className="mr-2 text-teal-700 underline"
            onClick={() => onEvidence(String(id))}>源码 {String(id).slice(0,8)}</button>)}
          <pre className="overflow-auto pt-2">{JSON.stringify(e, null, 2)}</pre>
        </details>;
      })}
    </div>
  </section>;
}
