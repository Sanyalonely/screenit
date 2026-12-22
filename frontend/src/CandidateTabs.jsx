import { useEffect, useState } from 'react';
import { api } from './api';
import CandidateCard from './CandidateCard';

export default function CandidateTabs() {
  const [status, setStatus] = useState('accepted');
  const [candidates, setCandidates] = useState([]);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState('');
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    let active = true;
    setBusy(true);
    setError('');
    api(`/api/candidates?status=${status}`)
      .then((result) => { if (active) setCandidates(result.candidates); })
      .catch((failure) => { if (active) setError(failure.message); })
      .finally(() => { if (active) setBusy(false); });
    return () => { active = false; };
  }, [status, refresh]);

  return (
    <section>
      <div className="section-heading"><div><p className="eyebrow">Рішення рекрутера</p><h1>Кандидати</h1></div><button className="secondary" onClick={() => setRefresh(refresh + 1)} disabled={busy}>Оновити</button></div>
      <div className="tabs" role="tablist" aria-label="Статуси кандидатів" onKeyDown={(event) => {
        if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
        event.preventDefault();
        const next = event.key === 'Home' ? 'accepted' : event.key === 'End' ? 'rejected' : status === 'accepted' ? 'rejected' : 'accepted';
        setStatus(next);
        document.getElementById(`${next}-tab`).focus();
      }}>
        <button role="tab" id="accepted-tab" aria-controls="candidate-list" aria-selected={status === 'accepted'} tabIndex={status === 'accepted' ? 0 : -1} onClick={() => setStatus('accepted')}>Прийняті</button>
        <button role="tab" id="rejected-tab" aria-controls="candidate-list" aria-selected={status === 'rejected'} tabIndex={status === 'rejected' ? 0 : -1} onClick={() => setStatus('rejected')}>Відхилені</button>
      </div>
      <div id="candidate-list" role="tabpanel" aria-labelledby={`${status}-tab`} aria-busy={busy}>
        {error && <p className="error" role="alert">{error}</p>}
        {busy ? <p className="muted" role="status">Завантаження кандидатів…</p> : !error && <>
          {!candidates.length && <p className="empty">На цій вкладці поки немає кандидатів.</p>}
          <div className="card-grid">{candidates.map((candidate) => <CandidateCard key={candidate.id} candidate={candidate} />)}</div>
        </>}
      </div>
    </section>
  );
}
