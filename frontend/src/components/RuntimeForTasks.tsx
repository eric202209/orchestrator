import { apiDate } from "@/lib/apiDate";
import type { AppSettings } from "@/types/api";

const CODE_EXECUTION_TEXT = {
  configured: "Set up",
  unavailable: "Not set up. Tasks that run code or tests are refused.",
  disabled: "Turned off. Tasks do not run.",
};

/** What Tasks will really use, after .env and the saved settings are combined. */
export function RuntimeForTasks({ system }: { system: AppSettings["system"] }) {
  const execution = system.generated_code_execution;
  const lastRun = execution.evidence?.last_observed_execution?.observed_at;
  return (
    <section className="rounded-lg border border-[color:var(--oc-border-soft)] bg-[color:var(--oc-surface)] p-6">
      <h2 className="text-sm font-semibold text-white">Used by your Tasks</h2>
      <p className="mt-1 text-xs text-slate-400">
        The present configuration. The model server is not contacted here, so
        run one small Task to confirm that it answers.
      </p>
      <dl className="mt-4 space-y-3 text-sm">
        {system.runtime_roles.map((role) => (
          <div key={role.label} className="grid gap-1 md:grid-cols-[8rem_1fr]">
            <dt className="text-slate-400">{role.label}</dt>
            <dd className={role.configured ? "text-white" : "text-red-300"}>
              {role.configured
                ? [role.model, role.backend].filter(Boolean).join(" • ")
                : `Cannot run: ${role.problem || "the configuration is not valid"}`}
            </dd>
          </div>
        ))}
        <div className="grid gap-1 md:grid-cols-[8rem_1fr]">
          <dt className="text-slate-400">Running code</dt>
          <dd
            className={
              execution.status === "configured" ? "text-white" : "text-red-300"
            }
          >
            {CODE_EXECUTION_TEXT[execution.status]}
            {execution.status === "configured" &&
              (lastRun
                ? `, last used ${apiDate(lastRun).toLocaleString()}`
                : ", not used by a recent Task yet")}
            {execution.status !== "configured" && (
              <span className="mt-1 block text-xs text-slate-400">
                {execution.action}
              </span>
            )}
          </dd>
        </div>
      </dl>
    </section>
  );
}
