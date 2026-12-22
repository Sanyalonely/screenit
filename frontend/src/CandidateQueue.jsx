import { useState } from 'react';
import CandidateCard, { Issues } from './CandidateCard';
import { setStatus } from './api';

export default function CandidateQueue({ result, onDecided }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const entry = result.queue[0];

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
      <div className="section-heading"><h2>Черга кандидатів</h2><span className="muted small">Залишилося: {result.queue.length}</span></div>
      <p className="notice" role="status">{result.message}</p>
      {error && <p className="error" role="alert">{error}</p>}
      {entry ? <CandidateCard key={entry.candidate.id} candidate={entry.candidate} score={entry.match_score} summary={entry.ai_summary}
        matched={entry.matched} missing={entry.missing} matchPercent={entry.match_percent} requiredTotal={entry.required_total}>
        <button className="primary" disabled={busy} onClick={() => decide('accepted')}>Прийняти</button>
        <button className="danger" disabled={busy} onClick={() => decide('rejected')}>Відхилити</button>
        {busy && <span className="muted small" role="status">Збереження рішення…</span>}
      </CandidateCard> : <p className="empty">У черзі немає кандидатів, які очікують на розгляд.</p>}
      <Issues title="Не вдалося обробити" items={result.failed} />
      {!!result.failed_candidate_ids.length && <p className="small error">Не вдалося порівняти кандидатів: {result.failed_candidate_ids.join(', ')}</p>}
    </section>
  );
}
