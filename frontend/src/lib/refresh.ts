/** While something can change without the user. */
export const LIVE_REFRESH_MS = 5_000;

/**
 * Repeats `load` while the page is visible, and at once when it is shown again.
 * A slow answer is waited for. Returns the function that ends it.
 */
export function refreshWhileVisible(load: () => Promise<unknown>, ms: number): () => void {
  let busy = false;
  const tick = async () => {
    if (busy || document.hidden) return;
    busy = true;
    try {
      await load();
    } finally {
      busy = false;
    }
  };
  const timer = window.setInterval(tick, ms);
  document.addEventListener('visibilitychange', tick);
  return () => {
    window.clearInterval(timer);
    document.removeEventListener('visibilitychange', tick);
  };
}
