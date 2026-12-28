import type { AttemptFacts, Session } from '@/types/api';

/** The recorded resource use of one attempt, in words. Unknown values are left out. */
export function describeAttemptUsage(attempt?: AttemptFacts | null): string[] {
  if (!attempt) return [];
  const parts: string[] = [];
  if (attempt.duration_seconds != null) {
    const total = Math.round(attempt.duration_seconds);
    const minutes = Math.floor(total / 60);
    parts.push(minutes > 0 ? `${minutes} min ${total % 60} s` : `${total} s`);
  }
  if (attempt.model_requests != null) {
    parts.push(`${attempt.model_requests} model request${attempt.model_requests === 1 ? '' : 's'}`);
  }
  if (attempt.tokens_in != null || attempt.tokens_out != null) {
    const count = (value?: number | null) => (value == null ? 'unknown' : value.toLocaleString());
    parts.push(`${count(attempt.tokens_in)} tokens sent, ${count(attempt.tokens_out)} received`);
  }
  return parts;
}

/** The runtime a Session was created with. */
export function describeSessionRuntime(
  session: Pick<Session, 'model_lane_label' | 'model_lane_metadata'>
): string {
  const label = session.model_lane_label || session.model_lane_metadata?.label;
  if (!label) return 'Runtime not recorded';
  const model = session.model_lane_metadata?.model_family;
  return [label.replace(/_/g, ' '), model].filter(Boolean).join(' • ');
}
