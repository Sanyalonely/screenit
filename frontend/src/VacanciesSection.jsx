import { useEffect, useRef, useState } from 'react';
import { api } from './api';
import UploadForm from './UploadForm';
import CandidateQueue from './CandidateQueue';
import { Issues } from './CandidateCard';

const SELECTED_VACANCY = 'screening.selectedVacancy';

function savedSelection() {
  try {
    const id = Number(localStorage.getItem(SELECTED_VACANCY));
    return Number.isInteger(id) && id > 0 ? id : null;
  } catch {
    return null;
  }
}

// Same guard as CandidateCard: only an absolute http(s) link becomes an anchor, anything
// else (javascript:, relative path, missing value) renders no link at all.
function safeSource(value) {
  return typeof value === 'string' && /^https?:\/\//i.test(value) ? value : null;
}

function VacancyDetails({ vacancy }) {
  const source = safeSource(vacancy.source_url);
  const meta = [vacancy.company, vacancy.city_name].filter(Boolean);
  const skills = vacancy.required_skills || [];
  return <>
    {!!meta.length && <p className="small muted meta">{meta.join(' · ')}</p>}
    {!!skills.length && <div className="skills">{skills.map((skill, index) => <span className="tag" key={`${skill}-${index}`}>{skill}</span>)}</div>}
    {vacancy.description && <details><summary>Опис вакансії</summary><p className="description">{vacancy.description}</p></details>}
    {source && <p className="small"><a className="source-link" href={source} target="_blank" rel="noopener noreferrer">Переглянути джерело</a></p>}
  </>;
}

export default function VacanciesSection() {
  const [vacancies, setVacancies] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [activeId, setActiveId] = useState(null);
  const [busyId, setBusyId] = useState(null);
  const [results, setResults] = useState({});
  const [refresh, setRefresh] = useState(0);
  const [vacancyQuery, setVacancyQuery] = useState('');
  const [vacancySearch, setVacancySearch] = useState(null);
  const [vacancyBusy, setVacancyBusy] = useState(false);
  const [vacancyError, setVacancyError] = useState('');
  const decided = useRef(new Set());

  // The per-run counters are frozen here, from the RAW response queue and before the
  // decided-candidate filter, so accepting/rejecting a candidate (which rewrites result.queue)
  // never changes what this search reported. The backend `known` counts every processed item
  // that already existed, so it can be larger than the queue and takes priority; a response
  // without it falls back to the already_saved flags of the raw queue.
  function withRunCounts(result) {
    const raw = Array.isArray(result.queue) ? result.queue : [];
    const newCount = raw.filter((entry) => entry.already_saved !== true).length;
    const knownCount = Number.isFinite(result.known) ? result.known
      : raw.filter((entry) => entry.already_saved === true).length;
    return {
      ...result,
      queue: raw.filter((entry) => !decided.current.has(entry.candidate.id)),
      runCounts: { newCount, knownCount },
    };
  }

  useEffect(() => {
    let active = true;
    setLoading(true);
    setError('');
    async function load() {
      try {
        const data = await api('/api/vacancies');
        if (!active) return;
        setVacancies(data.vacancies);
        setLoading(false);
        const saved = refresh === 0 ? savedSelection() : null;
        if (saved && data.vacancies.some((vacancy) => vacancy.id === saved)) {
          setActiveId(saved);
          setBusyId(saved);
          // Restore from the idempotent server operation, never from stale local queue data.
          const result = await api(`/api/vacancies/${saved}/resume-search?max_results=5`, { method: 'POST' });
          if (active) setResults((previous) => ({ ...previous, [saved]: withRunCounts(result) }));
        }
      } catch (failure) {
        if (active) setError(failure.message);
      } finally {
        if (active) { setLoading(false); setBusyId(null); }
      }
    }
    load();
    return () => { active = false; };
  }, [refresh]);

  function onUploaded(result) {
    setMessage(result.message);
    setVacancies((previous) => [result.vacancy, ...previous.filter((vacancy) => vacancy.id !== result.vacancy.id)]);
    setRefresh((previous) => previous + 1);
  }

  // Apify vacancy search: fixed ceiling of 5, no candidate creation and no comparison side effects.
  function searchVacancies(event) {
    event.preventDefault();
    const query = vacancyQuery.trim();
    if (query.length < 2 || vacancyBusy) return;
    setVacancyBusy(true);
    setVacancyError('');
    api(`/api/vacancies/search?query=${encodeURIComponent(query)}&max_results=5`, { method: 'POST' })
      .then((result) => {
        setVacancySearch(result);
        setRefresh((previous) => previous + 1);
      })
      .catch((failure) => { setVacancySearch(null); setVacancyError(failure.message); })
      .finally(() => setVacancyBusy(false));
  }

  async function search(vacancyId) {
    if (busyId != null) return;
    setActiveId(vacancyId);
    setBusyId(vacancyId);
    setError('');
    try {
      const result = await api(`/api/vacancies/${vacancyId}/resume-search?max_results=5`, { method: 'POST' });
      setResults((previous) => ({ ...previous, [vacancyId]: withRunCounts(result) }));
      try { localStorage.setItem(SELECTED_VACANCY, String(vacancyId)); } catch { /* Storage can be unavailable; manual search still restores the queue. */ }
    } catch (failure) {
      setError(failure.message);
    } finally {
      setBusyId(null);
    }
  }

  function onDecided(candidateId) {
    decided.current.add(candidateId);
    // ...result carries runCounts along untouched: only the queue shrinks, never the counters.
    setResults((previous) => Object.fromEntries(Object.entries(previous).map(([id, result]) => [id, {
      ...result, queue: result.queue.filter((entry) => entry.candidate.id !== candidateId),
    }])));
  }

  return (
    <section>
      <div className="section-heading"><div><p className="eyebrow">Добір кандидатів на вакансію</p><h1>Вакансії</h1><p className="muted">Збережіть вакансію та сформуйте чергу відповідних кандидатів.</p></div></div>
      <UploadForm path="/api/vacancies/upload" accept=".pdf,.docx" label="Завантажити вакансію" hint="PDF або DOCX" onUploaded={onUploaded} disabled={loading || busyId != null} />
      {message && <p className="notice" role="status">{message} Пошук запускається окремо.</p>}
      {error && <p className="error" role="alert">{error}</p>}
      <form className="upload-form" onSubmit={searchVacancies} aria-busy={vacancyBusy}>
        <div><label htmlFor="vacancy-query">Пошук вакансій у джерелі</label><p className="muted small">мін. 2 символи · щонайбільше 5 вакансій</p></div>
        <div className="upload-controls">
          <input id="vacancy-query" type="text" value={vacancyQuery} minLength={2} disabled={vacancyBusy} placeholder="Пошук" onChange={(event) => setVacancyQuery(event.target.value)} />
          <button className="primary" type="submit" disabled={vacancyQuery.trim().length < 2 || vacancyBusy}>{vacancyBusy ? 'Пошук вакансій…' : 'Знайти вакансії'}</button>
        </div>
        {vacancyError && <p className="error" role="alert">{vacancyError}</p>}
      </form>
      {vacancySearch && <div className="content-block">
        <div className="section-heading"><h2>Результати пошуку вакансій</h2><span className="muted small">Знайдено: {vacancySearch.found} · нових: {vacancySearch.created.length}</span></div>
        <p className="notice" role="status">{vacancySearch.message}</p>
        {!vacancySearch.created.length && <p className="empty">Жодної вакансії не додано.</p>}
        <div className="vacancy-list">{vacancySearch.created.map((vacancy) => <article className="vacancy-card" key={vacancy.id}>
          <div className="card-heading"><div><h3>{vacancy.title}</h3><span className="muted small">Вакансія #{vacancy.id}</span></div></div>
          <VacancyDetails vacancy={vacancy} />
        </article>)}</div>
        <Issues title="Вже збережені" items={vacancySearch.skipped} />
        <Issues title="Не вдалося обробити" items={vacancySearch.failed} />
      </div>}
      <div className="content-block">
        <div className="section-heading"><h2>Збережені вакансії</h2><button className="secondary" disabled={loading || busyId != null} onClick={() => setRefresh((previous) => previous + 1)}>Оновити список</button></div>
        {loading && <p className="muted" role="status">Завантаження вакансій…</p>}
        {!loading && !vacancies.length && <p className="empty">Завантажте першу вакансію, щоб розпочати добір.</p>}
        <div className="vacancy-list">{vacancies.map((vacancy) => <article className={`vacancy-card ${activeId === vacancy.id ? 'selected' : ''}`} key={vacancy.id}>
          <div className="card-heading"><div><h3>{vacancy.title}</h3><span className="muted small">Вакансія #{vacancy.id}</span></div>
            <button className="secondary" disabled={busyId != null} onClick={() => search(vacancy.id)}>{busyId === vacancy.id ? 'Пошук…' : 'Знайти резюме'}</button>
          </div>
          <VacancyDetails vacancy={vacancy} />
        </article>)}</div>
      </div>
      {busyId != null && <p className="notice" role="status">Пошук резюме та відновлення збережених оцінок…</p>}
      {activeId != null && results[activeId] && <CandidateQueue key={activeId} result={results[activeId]} onDecided={onDecided} />}
    </section>
  );
}
