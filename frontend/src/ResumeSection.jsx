import { useState } from 'react';
import { api, setStatus } from './api';
import UploadForm from './UploadForm';
import CandidateCard, { Issues } from './CandidateCard';

export default function ResumeSection() {
  const [uploaded, setUploaded] = useState(null);
  const [search, setSearch] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [comparisons, setComparisons] = useState({});
  // Recruiter decisions for the candidates of the current search result only, keyed by candidate id.
  const [decisions, setDecisions] = useState({});

  function onUploaded(result) {
    setUploaded(result);
    setSearch(null);
    setComparisons({});
    setDecisions({});
    setError('');
  }

  async function findSimilar() {
    if (!uploaded || busy) return;
    setBusy(true);
    setError('');
    try {
      const result = await api(`/api/resumes/${uploaded.candidate.id}/similar-search?max_results=5`, { method: 'POST' });
      setSearch(result);
      setDecisions({});
    } catch (failure) {
      setError(failure.message);
    } finally {
      setBusy(false);
    }
  }

  async function decide(candidateId, status) {
    const current = decisions[candidateId];
    if (current?.busy || current?.status) return;
    setDecisions((previous) => ({ ...previous, [candidateId]: { busy: true } }));
    try {
      const candidate = await setStatus(candidateId, status);
      setDecisions((previous) => ({ ...previous, [candidateId]: { status: candidate.status, busy: false } }));
    } catch (failure) {
      setDecisions((previous) => ({ ...previous, [candidateId]: { status: null, busy: false, error: failure.message } }));
    }
  }

  async function compare(candidateId) {
    if (comparisons[candidateId]?.busy) return;
    const sourceId = uploaded.candidate.id;
    setComparisons((previous) => ({ ...previous, [candidateId]: { busy: true } }));
    try {
      const result = await api(`/api/resumes/${sourceId}/compare/${candidateId}`, { method: 'POST' });
      setComparisons((previous) => ({ ...previous, [candidateId]: { ...result, busy: false } }));
    } catch (failure) {
      setComparisons((previous) => ({ ...previous, [candidateId]: { busy: false, error: failure.message } }));
    }
  }

  return (
    <section>
      <div className="section-heading"><div><p className="eyebrow">Пошук і порівняння</p><h1>Резюме</h1><p className="muted">Завантажте резюме, знайдіть схожі профілі та порівняйте їх.</p></div></div>
      <UploadForm path="/api/resumes/upload" accept=".pdf,.docx" label="Завантажити резюме" hint="PDF або DOCX" onUploaded={onUploaded} disabled={busy || Object.values(comparisons).some((result) => result.busy)} />
      {uploaded && <div className="content-block">
        <p className="notice" role="status">{uploaded.message}</p>
        <CandidateCard candidate={uploaded.candidate} />
        <button className="primary" onClick={findSimilar} disabled={busy}>{busy ? 'Пошук…' : 'Знайти схожі резюме'}</button>
      </div>}
      {error && <p className="error" role="alert">{error}</p>}
      {search && <div className="content-block" aria-busy={busy}>
        <div className="section-heading"><h2>Результати пошуку</h2><span className="muted small">Нових резюме: {search.created.length}</span></div>
        <p className="notice" role="status">{search.message}</p>
        <div className="card-grid">{search.created.map((candidate) => {
          const result = comparisons[candidate.id];
          const decision = decisions[candidate.id];
          const decided = !!decision?.status;
          return <CandidateCard key={candidate.id} candidate={candidate} score={result?.screening?.match_score} summary={result?.screening?.ai_summary}
            matched={result?.screening?.matched} missing={result?.screening?.missing} matchPercent={result?.screening?.match_percent} requiredTotal={result?.screening?.required_total}>
            <button className="secondary" onClick={() => compare(candidate.id)} disabled={result?.busy}>{result?.busy ? 'Порівняння…' : 'Порівняти'}</button>
            {result?.reused && <span className="muted small">Збережене порівняння</span>}
            {result?.error && <p className="error" role="alert">{result.error}</p>}
            <button className="primary" onClick={() => decide(candidate.id, 'accepted')} disabled={decision?.busy || decided}>Прийняти</button>
            <button className="danger" onClick={() => decide(candidate.id, 'rejected')} disabled={decision?.busy || decided}>Відхилити</button>
            {decision?.busy && <span className="muted small" role="status">Збереження рішення…</span>}
            {decided && <p className="notice" role="status">{decision.status === 'accepted' ? 'Рішення: прийнято — кандидат тепер у вкладці «Прийняті».' : 'Рішення: відхилено — кандидат тепер у вкладці «Відхилені».'}</p>}
            {decision?.error && <p className="error" role="alert">{decision.error}</p>}
          </CandidateCard>;
        })}</div>
        <Issues title="Вже збережені" items={search.skipped} />
        <Issues title="Не вдалося обробити" items={search.failed} />
      </div>}
    </section>
  );
}
