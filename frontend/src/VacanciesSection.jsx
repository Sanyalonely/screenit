import { useEffect, useRef, useState } from 'react';
import { api } from './api';
import UploadForm from './UploadForm';
import CandidateQueue from './CandidateQueue';

const SELECTED_VACANCY = 'screening.selectedVacancy';

function savedSelection() {
  try {
    const id = Number(localStorage.getItem(SELECTED_VACANCY));
    return Number.isInteger(id) && id > 0 ? id : null;
  } catch {
    return null;
  }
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
  const decided = useRef(new Set());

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
          if (active) setResults((previous) => ({ ...previous, [saved]: { ...result, queue: result.queue.filter((entry) => !decided.current.has(entry.candidate.id)) } }));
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

  async function search(vacancyId) {
    if (busyId != null) return;
    setActiveId(vacancyId);
    setBusyId(vacancyId);
    setError('');
    try {
      const result = await api(`/api/vacancies/${vacancyId}/resume-search?max_results=5`, { method: 'POST' });
      setResults((previous) => ({ ...previous, [vacancyId]: { ...result, queue: result.queue.filter((entry) => !decided.current.has(entry.candidate.id)) } }));
      try { localStorage.setItem(SELECTED_VACANCY, String(vacancyId)); } catch { /* Storage can be unavailable; manual search still restores the queue. */ }
    } catch (failure) {
      setError(failure.message);
    } finally {
      setBusyId(null);
    }
  }

  function onDecided(candidateId) {
    decided.current.add(candidateId);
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
      <div className="content-block">
        <div className="section-heading"><h2>Збережені вакансії</h2><button className="secondary" disabled={loading || busyId != null} onClick={() => setRefresh((previous) => previous + 1)}>Оновити список</button></div>
        {loading && <p className="muted" role="status">Завантаження вакансій…</p>}
        {!loading && !vacancies.length && <p className="empty">Завантажте першу вакансію, щоб розпочати добір.</p>}
        <div className="vacancy-list">{vacancies.map((vacancy) => <article className={`vacancy-card ${activeId === vacancy.id ? 'selected' : ''}`} key={vacancy.id}>
          <div className="card-heading"><div><h3>{vacancy.title}</h3><span className="muted small">Вакансія #{vacancy.id}</span></div>
            <button className="secondary" disabled={busyId != null} onClick={() => search(vacancy.id)}>{busyId === vacancy.id ? 'Пошук…' : 'Знайти резюме'}</button>
          </div>
          <div className="skills">{vacancy.required_skills.map((skill, index) => <span className="tag" key={`${skill}-${index}`}>{skill}</span>)}</div>
          {vacancy.description && <details><summary>Опис вакансії</summary><p className="description">{vacancy.description}</p></details>}
        </article>)}</div>
      </div>
      {busyId != null && <p className="notice" role="status">Пошук резюме та відновлення збережених оцінок…</p>}
      {activeId != null && results[activeId] && <CandidateQueue key={activeId} result={results[activeId]} onDecided={onDecided} />}
    </section>
  );
}
