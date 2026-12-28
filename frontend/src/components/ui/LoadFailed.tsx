import { Alert } from './Alert';

/** Shown in place of an empty state when the data could not be loaded. */
export function LoadFailed({ what, onRetry }: { what: string; onRetry: () => void }) {
  return (
    <Alert
      variant="destructive"
      title={`${what} could not be loaded`}
      description="The server did not answer as expected. Nothing was changed or removed."
    >
      <button type="button" onClick={onRetry} className="mt-2 text-sm underline">
        Try again
      </button>
    </Alert>
  );
}
