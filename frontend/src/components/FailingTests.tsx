import type { AttemptFacts } from '@/types/api';

const SHOWN = 5;

/** What the last check observed. Whether a test or the change is wrong stays the user's decision. */
export function FailingTests({ failing }: { failing: NonNullable<AttemptFacts['failing_tests']> }) {
  const more = failing.tests.length - SHOWN;
  return (
    <div className="mt-3 text-sm text-slate-300">
      <p>Failing in the last check:</p>
      <ul className="mt-1 list-disc pl-5 font-mono text-xs">
        {failing.tests.slice(0, SHOWN).map((test) => (
          <li key={test} className="break-all">{test}</li>
        ))}
        {more > 0 && <li>and {more} more</li>}
      </ul>
      {failing.check_passed_before && (
        <p className="mt-2 text-xs text-slate-400">
          The same check passed before the change. If your Task is meant to change what such a
          test expects, say so in Request Changes and name the test. Original tests are not
          changed without your instruction.
        </p>
      )}
    </div>
  );
}
