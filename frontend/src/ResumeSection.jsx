import { useEffect, useState } from 'react';
import { api, setStatus } from './api';
import UploadForm from './UploadForm';
import CandidateCard, { Issues } from './CandidateCard';

const SELECTED_RESUME = 'screening.selectedResume';
// Uploads are stored as {sha256[:16]}_{uuid32}_{stem}{ext} (see backend/services/file_utils.py),
// so the readable part of the name is whatever follows that prefix.
const FILE_PREFIX = /^[0-9a-f]{16}_[0-9a-f]{32}_/;

function savedSelection() {
  try {
    const id = Number(localStorage.getItem(SELECTED_RESUME));
    return Number.isInteger(id) && id > 0 ? id : null;
  } catch {
    return null;
  }
}

function resumeLabel(candidate) {
  const base = String(candidate.resume_file_url || '').split(/[\\/]/).pop() || '';
  return base.replace(FILE_PREFIX, '') || `Резюме #${candidate.id}`;
}

export default function ResumeSection() {
  const [resumes, setResumes] = useState([]);
  const [loading, setLoading] = useState(true);
  const [selectedId, setSelectedId] = useState(null);
  const [message, setMessage] = useState('');
  const [search, setSearch] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [comparisons, setComparisons] = useState({});
  // Recruiter decisions for the candidates of the current search result only, keyed by candidate id.
  const [decisions, setDecisions] = useState({});
  const selected = resumes.find((candidate) => candidate.id === selectedId) || null;

  // The search runs against a stored resume, so the picker list is loaded first. A resume
  // restored from localStorage is adopted only when it really is in this user's own list.
  useEffect(() => {
    let active = true;
    api('/api/candidates?source=upload')
      .then((data) => {
        if (!active) return;
        setResumes(data.candidates);
        const stored = savedSelection();
        if (data.candidates.some((candidate) => candidate.id === stored)) setSelectedId(stored);
      })
      .catch((failure) => { if (active) setError(failure.message); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, []);

  function remember(candidateId) {
    try { localStorage.setItem(SELECTED_RESUME, String(candidateId)); } catch { /* Storage can be unavailable; the selection still works in this session. */ }
  }

  function onUploaded(result) {
    const candidate = result.candidate;
    setMessage(result.message);
    setResumes((previous) => [candidate, ...previous.filter((resume) => resume.id !== candidate.id)]);
    setSelectedId(candidate.id);
    remember(candidate.id);
    setSearch(null);
    setComparisons({});
    setDecisions({});
    setError('');
  }

  // Choosing another resume drops the whole search context: results, comparisons and
  // decisions were all produced against the previously selected resume.
  function choose(candidateId) {
    if (busy || candidateId === selectedId) return;
    setSelectedId(candidateId);
    setMessage('');
    setSearch(null);
    setComparisons({});
    setDecisions({});
    setError('');
    remember(candidateId);
  }

  async function findSimilar() {
    if (!selectedId || busy) return;
    setBusy(true);
    setError('');
    try {
      const result = await api(`/api/resumes/${selectedId}/similar-search?max_results=5`, { method: 'POST' });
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
    const sourceId = selectedId;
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
      {message && <p className="notice" role="status">{message}</p>}
      {error && <p className="error" role="alert">{error}</p>}
      <div className="content-block">
        <div className="section-heading"><h2>Мої завантажені резюме</h2><span className="muted small">Для пошуку: {selected ? resumeLabel(selected) : '—'}</span></div>
        {loading && <p className="muted" role="status">Завантаження резюме…</p>}
        {!loading && !resumes.length && <p className="empty">Завантажте резюме, щоб знайти схожі профілі.</p>}
        {!!resumes.length && <div className="vacancy-list">{resumes.map((candidate) => <article className={`vacancy-card ${candidate.id === selectedId ? 'selected' : ''}`} key={candidate.id}>
          <div className="card-heading"><div><h3>{resumeLabel(candidate)}</h3><span className="muted small">Резюме #{candidate.id}</span></div>
            {candidate.id === selectedId
              ? <span className="muted small" role="status">Використовується для пошуку</span>
              : <button className="secondary" disabled={busy} onClick={() => choose(candidate.id)}>Вибрати</button>}
          </div>
        </article>)}</div>}
      </div>
      {selected && <div className="content-block">
        <CandidateCard candidate={selected} />
        <button className="primary" onClick={findSimilar} disabled={busy}>{busy ? 'Пошук…' : 'Знайти схожі резюме'}</button>
      </div>}
      {search && <div className="content-block" aria-busy={busy}>
        <div className="section-heading"><h2>Результати пошуку</h2><span className="muted small">Знайдено: {search.found} · нових: {search.created.length}</span></div>
        <p className="notice" role="status">{search.message}</p>
        {!search.created.length && search.found > 0 && <p className="empty" role="status">Нових резюме немає — усі знайдені вже збережені.</p>}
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
