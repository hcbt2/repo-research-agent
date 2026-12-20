import { useState } from "react";
import { requestJson } from "../api";

export function RunSettings() {
  const [value, setValue] = useState("");
  const [message, setMessage] = useState("");
  const [ready, setReady] = useState(false);
  return <details className="relative text-xs" onToggle={async e => {
    if (!e.currentTarget.open) return;
    setReady(false);
    setMessage("");
    try {
      const data = await requestJson<{budget_micro:number|null}>("/settings");
      setValue(data.budget_micro === null ? "" : String(data.budget_micro / 1e6));
      setReady(true);
    } catch { setMessage("读取失败"); }
  }}>
    <summary className="cursor-pointer">全局设置</summary>
    <form className="absolute right-0 mt-2 w-60 space-y-3 rounded-xl bg-white p-4 shadow-lg dark:bg-zinc-900"
      onSubmit={async e => {
        e.preventDefault();
        try {
          await requestJson("/settings", {method: "PUT", body: JSON.stringify({
            budget_micro: value === "" ? null : Math.round(Number(value) * 1e6),
          })});
          setMessage("已保存，仅影响后续运行");
        } catch { setMessage("保存失败"); }
      }}>
      <label>单次调研费用上限（美元）
        <input className="mt-2 w-full rounded border p-2" type="number" min="0" step="0.000001"
          disabled={!ready} placeholder="使用服务端默认值" value={value} onChange={e => setValue(e.target.value)} />
      </label>
      <button disabled={!ready} className="mt-2 font-semibold">保存</button>
      <p role="status">{message}</p>
    </form>
  </details>;
}
