import { useState } from "react";
import { settingsAPI } from "@/api/client";
import { apiDate } from "@/lib/apiDate";
import type { AppSettings, ModelServerCheck } from "@/types/api";

const CODE_EXECUTION_TEXT = {
  configured: "Set up",
  unavailable: "Not set up. Tasks that run code or tests are refused.",
  disabled: "Turned off. Tasks do not run.",
};

const CHECK_TEXT: Record<ModelServerCheck["status"], string> = {
  model_offered: "The server answers and offers this model.",
  model_missing: "The server answers, but does not offer this model.",
  models_unknown: "The server answers, but does not list its models.",
  key_refused: "The server refused the key.",
  unreachable: "No usable answer from the server.",
  not_checked: "This backend cannot be checked here.",
  not_configured: "Not checked, because the configuration is not complete.",
};

/** What Tasks will really use, after .env and the saved settings are combined. */
export function RuntimeForTasks({ system }: { system: AppSettings["system"] }) {
  const execution = system.generated_code_execution;
  const [checks, setChecks] = useState<ModelServerCheck[] | null>(null);
  const [checkState, setCheckState] = useState<"idle" | "checking" | "failed">("idle");
  const check = async () => {
    setCheckState("checking");
    setChecks(null);
    try {
      setChecks((await settingsAPI.checkModelServers()).data.roles);
      setCheckState("idle");
    } catch {
      setCheckState("failed");
    }
  };
  const lastRun = execution.evidence?.last_observed_execution?.observed_at;
  return (
    <section className="rounded-lg border border-[color:var(--oc-border-soft)] bg-[color:var(--oc-surface)] p-6">
      <h2 className="text-sm font-semibold text-white">Used by your Tasks</h2>
      <p className="mt-1 text-xs text-slate-400">
        The saved configuration. Check servers asks each model server which
        models it offers. It does not run a model; only a small Task shows that
        everything works together.
      </p>
      <button
        type="button"
        onClick={() => void check()}
        disabled={checkState === "checking"}
        className="mt-3 rounded-md border border-[color:var(--oc-border-soft)] px-3 py-1.5 text-xs text-slate-200 hover:border-[color:var(--oc-border)] disabled:opacity-50"
      >
        {checkState === "checking" ? "Checking..." : "Check servers"}
      </button>
      {checkState === "failed" && (
        <p className="mt-2 text-xs text-red-300">The check could not be made.</p>
      )}
      <dl className="mt-4 space-y-3 text-sm">
        {system.runtime_roles.map((role) => (
          <div key={role.label} className="grid gap-1 md:grid-cols-[8rem_1fr]">
            <dt className="text-slate-400">{role.label}</dt>
            <dd className={role.configured ? "text-white" : "text-red-300"}>
              {role.configured
                ? [role.model, role.backend].filter(Boolean).join(" • ")
                : `Cannot run: ${role.problem || "the configuration is not valid"}`}
              {checks
                ?.filter((item) => item.label === role.label)
                .map((item) => (
                  <span
                    key={item.label}
                    className={`mt-1 block text-xs ${item.status === "model_offered" ? "text-emerald-300" : "text-amber-300"}`}
                  >
                    {CHECK_TEXT[item.status]}
                  </span>
                ))}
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
