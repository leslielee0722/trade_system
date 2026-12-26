import { Component, type ReactNode } from "react";
import { RefreshCw } from "lucide-react";

export function LoadingPanel({ message }: { message: string }) {
  return (
    <section className="panel loading-panel" aria-busy="true" role="status">
      <span>{message}</span>
      <div className="loading-bars" aria-hidden="true">
        <i />
        <i />
        <i />
      </div>
    </section>
  );
}

// A missing release chunk or bad optional panel must not make the navigation disappear.
export class LoadBoundary extends Component<{ children: ReactNode; label: string; dismiss?: () => void }> {
  state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  render() {
    if (!this.state.failed) return this.props.children;
    return (
      <section role="alert" className="warn-box between load-failure">
        <div>
          <strong>{this.props.label}暂时无法显示</strong>
          <p>请重新加载页面。若刚提交过操作，请先核对结果，避免重复提交。</p>
        </div>
        <div className="row">
          {this.props.dismiss && (
            <button className="btn" onClick={this.props.dismiss}>
              关闭
            </button>
          )}
          <button className="btn" onClick={() => window.location.reload()}>
            <RefreshCw size={14} />
            重新加载页面
          </button>
        </div>
      </section>
    );
  }
}
