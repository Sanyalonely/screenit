import { useState } from 'react';
import CandidateCard, { Issues } from './CandidateCard';
import { setStatus } from './api';

export default function CandidateQueue({ result, onDecided }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const entry = result.queue[0];
  // Counted from the API fields, never from result.message: already_saved says whether the
  // candidate existed before this run, found says how many actor items were processed.
  // VacanciesSection freezes both counters in runCounts when the response arrives, so they
  // keep describing this run even after the user starts deciding (which shrinks the queue).
  // A result without frozen counters falls back to the current queue, so any other or older
  // result object still renders.
  const run = result.runCounts;
  const frozen = run && Number.isFinite(run.newCount) && Number.isFinite(run.knownCount) ? run : null;
  const known = frozen ? frozen.knownCount : result.queue.filter((item) => item.already_saved === true).length;
  const fresh = frozen ? frozen.newCount : result.queue.length - known;
  // found is the backend's own count of processed window items; without a usable one the
  // frozen pair (or, with no frozen pair, exactly the current queue length) is the fallback,
  // so the heading can never show undefined or NaN.
  const processed = Number.isFinite(result.found) ? result.found : fresh + known;

  async function decide(status) {
    if (!entry || busy) return;
    setBusy(true);
    setError('');
    try {
      const candidate = await setStatus(entry.candidate.id, status);
      onDecided(candidate.id);
    } catch (failure) {
      setError(failure.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="queue" aria-label="Черга кандидатів" aria-busy={busy}>
      <div className="section-heading"><h2>Черга кандидатів</h2><span className="muted small">Знайдено: {processed} · нових: {fresh} · вже збережених: {known} · залишилося: {result.queue.length}</span></div>
      <p className="notice" role="status">{result.message}</p>
      {error && <p className="error" role="alert">{error}</p>}
      {entry ? <CandidateCard key={entry.candidate.id} candidate={entry.candidate} score={entry.match_score} summary={entry.ai_summary}
        matched={entry.matched} missing={entry.missing} matchPercent={entry.match_percent} requiredTotal={entry.required_total}>
        {entry.already_saved && <span className="muted small">Вже збережений раніше</span>}
        <button className="primary" disabled={busy} onClick={() => decide('accepted')}>Прийняти</button>
        <button className="danger" disabled={busy} onClick={() => decide('rejected')}>Відхилити</button>
        {busy && <span className="muted small" role="status">Збереження рішення…</span>}
      </CandidateCard> : <p className="empty">У черзі немає кандидатів, які очікують на розгляд.</p>}
      <Issues title="Не вдалося обробити" items={result.failed} />
      {!!result.failed_candidate_ids.length && <p className="small error">Не вдалося порівняти кандидатів: {result.failed_candidate_ids.join(', ')}</p>}
    </section>
  );
}
