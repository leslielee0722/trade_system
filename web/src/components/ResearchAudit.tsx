import { useState } from "react";
import { Download } from "lucide-react";
import { api, type ResearchPayload } from "../api";

const reasons: Record<string, string> = {
  prices: "行情不同",
  source: "来源变更",
  missing: "缺失或不可读",
};

interface Props {
  report: ResearchPayload;
  disabled?: boolean;
}

export function ResearchAudit({ report, disabled = false }: Props) {
  const [checking, setChecking] = useState(false);
  const [result, setResult] = useState<Awaited<ReturnType<typeof api.checkInputs>> | null>(null);
  const [error, setError] = useState("");
  const inputs = report.inputs;
  const id = report.experiment_record?.run_id;

  if (!inputs?.series || !id || !report.experiment_record?.replay) {
    return (
      <div className="warn-box">
        当前缓存为旧版回测结果，未记录冻结行情清单与独立 run_id。点击上方「重算研究批次」后可核对缓存并下载复现包。
      </div>
    );
  }

  const series = Object.entries(inputs.series);
  const unknown = series.filter(([, s]) => s.sources.unknown).length;

  const check = async () => {
    setChecking(true);
    setResult(null);
    setError("");
    try {
      const state = await api.checkInputs(id);
      if (state.data_hash !== inputs.data_hash) {
        throw new Error("服务端报告批次已发生变化，请刷新或重新加载当前批次");
      }
      setResult(state);
    } catch (err) {
      setError(err instanceof Error ? err.message : "核对失败");
    } finally {
      setChecking(false);
    }
  };

  return (
    <div className="record-card">
      <div className="between">
        <div>
          <strong>
            行情复现与输入血缘核验 · 批次 <span className="mono">{id}</span>
          </strong>
          <div className="muted" style={{ fontSize: 12.5 }}>
            数据指纹 <span className="mono">{inputs.data_hash?.slice(0, 14) || "—"}</span> · 共载入{" "}
            {series.length} 组序列（含基准与预热数据）
            {unknown > 0 ? `，其中 ${unknown} 组含来源未记录的旧缓存` : ""}。
          </div>
        </div>
        <div className="row" style={{ gap: 8 }}>
          <button
            type="button"
            className="btn btn-sm"
            disabled={checking || disabled}
            onClick={() => void check()}
          >
            {checking ? "核对中…" : "核对本批缓存一致性"}
          </button>
          {!disabled && (
            <a className="btn btn-sm" href={`/api/research/replay.zip?run_id=${encodeURIComponent(id)}`}>
              <Download size={13} /> 下载本批复现包 ({id.slice(0, 10)})
            </a>
          )}
        </div>
      </div>

      <div aria-live="polite">
        {error && <p className="red">{error}</p>}
        {result &&
          (result.changed.length ? (
            <p className="red">
              发现 {result.changed.length} 组本地缓存与本批次有差异：
              {result.changed.map((x) => `${x.key} (${reasons[x.reason] || x.reason})`).join("，")}
            </p>
          ) : (
            <p className="green">已核实 {result.checked} 组本地行情序列与批次 {id} 完全一致。</p>
          ))}
      </div>

      <details>
        <summary>展开 {series.length} 组行情来源与 SHA256 校验值</summary>
        <div className="table-wrap" style={{ marginTop: 8 }}>
          <table className="resp-table">
            <thead>
              <tr>
                <th>市场 / 标的 / 周期</th>
                <th>来源及根数</th>
                <th>末根时间</th>
                <th style={{ textAlign: "right" }}>SHA256</th>
              </tr>
            </thead>
            <tbody>
              {series.map(([key, s]) => (
                <tr key={key}>
                  <td className="mono">{key}</td>
                  <td data-label="来源及根数">
                    {Object.entries(s.sources)
                      .map(([source, count]) => `${source === "unknown" ? "未记录" : source} × ${count}`)
                      .join(" · ")}
                  </td>
                  <td data-label="末根时间" className="mono">
                    {s.last}
                  </td>
                  <td data-label="SHA256" className="mono" title={s.sha256}>
                    {s.sha256.slice(0, 16)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </div>
  );
}
