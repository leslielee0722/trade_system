import { useState } from "react";
import { Download } from "lucide-react";
import { api, type ResearchPayload } from "../api";

const reasons: Record<string, string> = { prices: "行情不同", source: "来源变更", missing: "缺失或不可读" };
const phases: Record<string, string> = { gap: "开盘", before_stop: "止损前", failed_stop: "止损失效" };

export function ResearchAudit({ report }: { report: ResearchPayload }) {
  const [checking, setChecking] = useState(false);
  const [result, setResult] = useState<Awaited<ReturnType<typeof api.checkInputs>> | null>(null);
  const [error, setError] = useState("");
  const inputs = report.inputs;
  const id = report.experiment_record?.run_id;
  if (!inputs?.series || !id || !report.experiment_record?.replay) {
    return <div className="card card-warn">旧报告没有冻结行情或保证金压力测试。重新运行后可下载复现包。</div>;
  }
  const series = Object.entries(inputs.series);
  const unknown = series.filter(([, s]) => s.sources.unknown).length;
  const check = async () => {
    setChecking(true);
    setResult(null);
    setError("");
    try {
      const state = await api.checkInputs(id);
      if (state.data_hash !== inputs.data_hash) throw new Error("报告批次发生变化，请刷新");
      setResult(state);
    } catch (err) {
      setError(err instanceof Error ? err.message : "核对失败");
    } finally {
      setChecking(false);
    }
  };
  return <>
    <section className="card">
      <div className="card-header" style={{ flexWrap: "wrap", gap: 10 }}>
        <div>
          <div className="card-title">行情复现 <span className="badge badge-neutral mono" title={inputs.data_hash}>{inputs.data_hash?.slice(0, 12)}</span></div>
          <div className="card-subtitle">{series.length} 组行情，含基准与预热数据。{unknown > 0 && `其中 ${unknown} 组含来源未记录的旧数据。`}</div>
        </div>
        <div style={{display:"flex", gap:8, flexWrap:"wrap"}}>
          <button className="btn" disabled={checking} onClick={check}>{checking ? "核对中…" : "核对当前缓存"}</button>
          <a className="btn" href={`/api/research/replay.zip?run_id=${id}`}><Download size={13}/>下载复现包</a>
        </div>
      </div>
      <div aria-live="polite">
        {error && <p className="neg">{error}</p>}
        {result && (result.changed.length
          ? <p className="neg">{result.changed.length} 组有差异 · {result.changed.map(x=>x.key+" "+reasons[x.reason]).join("，")}</p>
          : <p className="pos">{result.checked} 组行情与报告一致</p>)}
      </div>
      <details><summary>展开行情来源与校验值</summary>
        <div className="table-wrap"><table>
          <thead><tr><th>市场 / 标的 / 周期</th><th>来源及根数</th><th>最后一根</th><th>行情 SHA256</th></tr></thead>
          <tbody>{series.map(([key,s])=><tr key={key}>
            <td>{key}</td>
            <td>{Object.entries(s.sources).map(([source,count])=>(source==="unknown"?"未记录":source)+" × "+count).join(" · ")}</td>
            <td>{s.last}</td><td className="mono" title={s.sha256}>{s.sha256.slice(0,16)}</td>
          </tr>)}</tbody>
        </table></div>
      </details>
    </section>
    {report.margin_stress?.length ? <section className="card">
      <div className="card-title">保证金压力测试</div>
      <div className="card-subtitle">统计触及维持保证金线的检查点。同一持仓可多次触线，不能当作实际强平笔数。负余量表示保证金不足。</div>
      <div className="table-wrap"><table>
        <thead><tr><th>假设</th><th className="num">检查点</th><th className="num">开盘触线</th><th className="num">止损前或成交时</th><th className="num">仅止损失效时</th><th className="num">最低余量</th><th>最不利时点</th></tr></thead>
        <tbody>{report.margin_stress.map(s => <tr key={s.mode+String(s.leverage)}>
          <td>{s.mode==="cross"?"分市场全仓":s.leverage?`逐仓 ${s.leverage}×`:"逐仓 · 原分配"}</td>
          <td className="num">{s.samples}{s.incomplete>0 && <span className="neg"> · 缺 {s.incomplete}</span>}</td>
          {[s.gap,s.before_stop,s.failed_stop].map((v,i)=><td key={i} className={v?"num neg":"num"}>{s.samples?v:"—"}</td>)}
          <td className={(s.minimum_buffer_pct??1)<=0?"num neg":"num"}>{s.minimum_buffer_pct==null?"—":s.minimum_buffer_pct.toFixed(2)+"%"}</td>
          <td>{s.worst ? `${s.worst.time.slice(0,16)} · ${s.worst.symbols.join(" / ")} · ${phases[s.worst.phase]}` : "无样本"}</td>
        </tr>)}</tbody>
      </table></div>
      <div className="card-subtitle">分市场全仓使用各自现金与持仓，逐仓按标的合并加仓。固定杠杆仅改变假设保证金，持仓数量不变。余量按入场名义金额计算。使用行情极值与固定维持保证金率，未重建 OKX 标记价、分档减仓或实际成交顺序。压力结果不回写收益曲线。</div>
    </section> : null}
  </>;
}
