/** Shown when a list couldn't be fetched. Without this, a failed request looked exactly like an empty
 *  library ("Your cookbook is empty"), which is alarming and wrong — the data is fine, the page just
 *  couldn't reach the app (it was restarting, the connection dropped, …). */
export default function LoadError({ what, onRetry }: { what: string; onRetry: () => void }) {
  return (
    <div className="card mt-6 p-10 text-center" role="alert">
      <p className="font-display text-lg">Couldn't load your {what}.</p>
      <p className="mt-2 text-sm text-muted">
        They're not gone. The page couldn't reach the app (it may be restarting). Give it a moment, then try again.
      </p>
      <button type="button" className="btn-primary mt-4" onClick={onRetry}>
        Try again
      </button>
    </div>
  );
}
