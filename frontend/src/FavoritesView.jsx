import { useEffect, useState } from 'react';
import { api } from './api';
import CandidateCard from './CandidateCard';
import { useFavorites } from './FavoritesContext';

export default function FavoritesView() {
  const [candidates, setCandidates] = useState([]);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState('');
  const [refresh, setRefresh] = useState(0);
  const { states, revision, sync } = useFavorites();

  useEffect(() => {
    let active = true;
    setBusy(true);
    setError('');
    api('/api/candidates').then((result) => {
      if (!active) return;
      sync(result.candidates, revision);
      setCandidates(result.candidates);
    }).catch((failure) => { if (active) setError(failure.message); })
      .finally(() => { if (active) setBusy(false); });
    return () => { active = false; };
  }, [refresh, revision, sync]);

  const favorites = candidates.filter((candidate) => states[candidate.id]?.value ?? candidate.is_favorite);
  return <section aria-busy={busy}>
    <div className="section-heading"><div><p className="eyebrow">Збережені профілі</p><h1>Обране</h1><p className="muted">Позначені кандидати незалежно від їхнього статусу.</p></div><button className="secondary" disabled={busy} onClick={() => setRefresh((previous) => previous + 1)}>Оновити</button></div>
    {error && <p className="error" role="alert">{error}</p>}
    {busy ? <p className="muted" role="status">Завантаження обраного…</p> : !error && <>
      {!favorites.length && <p className="empty">Тут поки немає кандидатів. Позначте профіль зірочкою.</p>}
      <div className="card-grid">{favorites.map((candidate) => <div key={candidate.id}>
        <p className="small muted">{candidate.status === 'accepted' ? 'Прийнятий' : candidate.status === 'rejected' ? 'Відхилений' : 'Очікує на рішення'}</p>
        <CandidateCard candidate={candidate} />
      </div>)}</div>
    </>}
  </section>;
}
