import { useCallback, useEffect, useRef, useState } from "react";
import { api, type DashboardPayload } from "../api";
import type { SnapshotLoadState } from "../types/navigation";

const INTERVAL = 30_000;
const OFFLINE = "网络已断开，联网后将自动核对账户快照。";

interface Snapshot {
  data: DashboardPayload | null;
  snapshotState: SnapshotLoadState;
  lastSuccessAt: string | null;
  snapshotError: string;
}

export function useSnapshot(onLost: () => void) {
  const [snapshot, setSnapshot] = useState<Snapshot>({
    data: null,
    snapshotState: "LOADING",
    lastSuccessAt: null,
    snapshotError: "",
  });
  const [retryingSnapshot, setRetryingSnapshot] = useState(false);
  const pending = useRef<AbortController | null>(null);
  const lastReceiveMs = useRef(0);

  const markLost = useCallback(
    (message: string) => {
      pending.current?.abort();
      pending.current = null;
      setRetryingSnapshot(false);
      onLost();
      setSnapshot((prev) => ({
        ...prev,
        snapshotState: prev.data ? "STALE_LOST" : "INITIAL_ERROR",
        snapshotError: message,
      }));
    },
    [onLost],
  );

  // This controller belongs only to the snapshot GET. It never cancels or repeats a write.
  const loadSnapshot = useCallback(
    async (refreshOkx = false, manual = false) => {
      if (!navigator.onLine) {
        markLost(OFFLINE);
        return null;
      }
      pending.current?.abort();
      const controller = new AbortController();
      pending.current = controller;
      setRetryingSnapshot(manual);
      const timeout = window.setTimeout(
        () => {
          if (pending.current === controller) markLost("读取状态超时，请检查网络后重试。");
        },
        refreshOkx ? 60_000 : 15_000,
      );
      try {
        const data = await api.getSnapshot(refreshOkx, controller.signal);
        if (controller.signal.aborted || pending.current !== controller) return null;
        lastReceiveMs.current = Date.now();
        setSnapshot({ data, snapshotState: "READY", snapshotError: "", lastSuccessAt: new Date().toISOString() });
        return data;
      } catch (error) {
        if (pending.current === controller) {
          markLost(error instanceof Error ? error.message : "无法获取只读状态快照");
        }
        return null;
      } finally {
        window.clearTimeout(timeout);
        if (pending.current === controller) {
          pending.current = null;
          setRetryingSnapshot(false);
        }
      }
    },
    [markLost],
  );

  useEffect(() => {
    const refreshIfIdle = () => {
      if (!document.hidden && navigator.onLine && !pending.current) void loadSnapshot();
    };
    const resume = () => {
      if (document.hidden) return;
      const age = Date.now() - lastReceiveMs.current;
      if (lastReceiveMs.current && age >= 2 * INTERVAL && !pending.current) {
        markLost("已离开页面较久，正在重新核对账户状态。");
      }
      if (age >= INTERVAL) refreshIfIdle();
    };
    const onOffline = () => markLost(OFFLINE);
    const restore = (event: PageTransitionEvent) => {
      if (event.persisted) {
        markLost("已从浏览器历史恢复，正在核对账户状态。");
        refreshIfIdle();
      }
    };
    void loadSnapshot();
    const timer = window.setInterval(refreshIfIdle, INTERVAL);
    window.addEventListener("offline", onOffline);
    window.addEventListener("online", refreshIfIdle);
    window.addEventListener("pageshow", restore);
    document.addEventListener("visibilitychange", resume);
    return () => {
      pending.current?.abort();
      pending.current = null;
      window.clearInterval(timer);
      window.removeEventListener("offline", onOffline);
      window.removeEventListener("online", refreshIfIdle);
      window.removeEventListener("pageshow", restore);
      document.removeEventListener("visibilitychange", resume);
    };
  }, [loadSnapshot, markLost]);

  return { ...snapshot, loadSnapshot, retryingSnapshot };
}
