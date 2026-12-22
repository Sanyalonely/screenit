import { useId, useState } from 'react';
import { useFavorites } from './FavoritesContext';

function formatBirth(value) {
  const match = typeof value === 'string' && value.match(/^(\d{4})-(\d{2})-(\d{2})/);
  return match ? `${match[3]}.${match[2]}.${match[1]}` : null;
}

function CardPhoto({ url }) {
  const [failed, setFailed] = useState(false);
  const safe = typeof url === 'string' && /^https?:\/\//i.test(url);
  if (!safe || failed) return <span className="card-photo is-empty" aria-hidden="true" />;
  return <img className="card-photo" src={url} alt="Фото кандидата" onError={() => setFailed(true)} />;
}

export default function CandidateCard({ candidate, score, summary, matched, missing, matchPercent, requiredTotal, children }) {
  const { states, toggle } = useFavorites();
  const favorite = states[candidate.id];
  const marked = favorite?.value ?? candidate.is_favorite;
  const [detailsOpen, setDetailsOpen] = useState(false);
  const panelId = useId();
  const hasComparison = matched != null || missing != null || matchPercent != null || requiredTotal != null;
  const hasDetails = (matched?.length || 0) + (missing?.length || 0) > 0;
  const safeSource = typeof candidate.source_url === 'string' && /^https?:\/\//i.test(candidate.source_url) ? candidate.source_url : null;
  const salary = candidate.salary_expected != null
    ? `${candidate.salary_expected}${candidate.salary_currency ? ` ${candidate.salary_currency}` : ''}` : null;
  const meta = [candidate.city_name, salary].filter(Boolean);
  return (
    <article className="candidate-card">
      <div className="card-heading">
        <div className="card-identity">
          <CardPhoto url={candidate.photo_url} />
          <div>
            <h3>{candidate.full_name || 'Ім’я не вказано'}</h3>
            {candidate.birth_date && <p className="small muted birth">Дата народження: {formatBirth(candidate.birth_date)}</p>}
            <span className="muted small">Кандидат #{candidate.id}</span>
          </div>
        </div>
        <div className="card-tools">
          {score != null && <strong className="score" aria-label={`Оцінка відповідності ${score} зі 100`}>{score}<span>/100</span></strong>}
          <button className={`icon-button favorite-button ${marked ? 'marked' : ''}`} aria-label={`${marked ? 'Вилучити з обраного' : 'Додати до обраного'}: кандидат #${candidate.id}`} aria-pressed={!!marked} disabled={favorite?.busy} onClick={() => toggle(candidate)}>
            <svg width="20" height="20" viewBox="0 0 24 24" fill={marked ? 'currentColor' : 'none'} stroke="currentColor" strokeWidth="1.7" aria-hidden="true"><path d="m12 3 2.8 5.7 6.3.9-4.6 4.5 1.1 6.3L12 17.4l-5.6 3 1.1-6.3L3 9.6l6.2-.9Z" /></svg>
          </button>
        </div>
      </div>
      <div className="skills">{candidate.skills.map((skill, index) => <span className="tag" key={`${skill}-${index}`}>{skill}</span>)}</div>
      <p className="small muted">Досвід: {candidate.experience_years == null ? 'не вказано' : `${candidate.experience_years} р.`}</p>
      {!!meta.length && <p className="small muted meta">{meta.join(' · ')}</p>}
      {(candidate.email || candidate.phone) && <p className="small contact">{[candidate.email, candidate.phone].filter(Boolean).join(' · ')}</p>}
      {safeSource && <p className="small"><a className="source-link" href={safeSource} target="_blank" rel="noopener noreferrer">Переглянути джерело</a></p>}
      {summary && <p className="review">{summary}</p>}
      {favorite?.error && <p className="error" role="alert">{favorite.error}</p>}
      {children && <div className="card-actions">{children}</div>}
      {hasComparison && <div className="card-footer">
        <div className="match-block">
          {matchPercent != null ? <>
            <p className="match-label">Відповідність {matchPercent}%</p>
            <div className="match-track" role="progressbar" aria-valuenow={matchPercent} aria-valuemin={0} aria-valuemax={100} aria-label={`Відповідність ${matchPercent}%`}>
              <div className="match-fill" style={{ width: `${Math.max(0, Math.min(100, matchPercent))}%` }} />
            </div>
            {requiredTotal > 0 && <p className="muted small match-count">{(matched || []).length} з {requiredTotal} вимог</p>}
          </> : <p className="muted small match-none">Вимоги не вказані</p>}
        </div>
        {hasDetails && <>
          <button className="details-toggle" aria-expanded={detailsOpen} aria-controls={panelId} onClick={() => setDetailsOpen((previous) => !previous)}>
            {detailsOpen ? 'Згорнути' : 'Детальніше'}
          </button>
          <div id={panelId} className="match-details" hidden={!detailsOpen}>
            <p><strong>Є:</strong></p>
            {matched?.length
              ? <div className="chips">{matched.map((skill, index) => <span className="tag" key={`${skill}-${index}`}>{skill}</span>)}</div>
              : <p className="muted small">Жодна вимога не знайдена.</p>}
            <p><strong>Бракує:</strong></p>
            {missing?.length
              ? <div className="chips">{missing.map((skill, index) => <span className="tag absent" key={`${skill}-${index}`}>{skill}</span>)}</div>
              : <p className="muted small">Знайдено всі вимоги.</p>}
          </div>
        </>}
      </div>}
    </article>
  );
}

export function Issues({ title, items }) {
  if (!items?.length) return null;
  return <div className="issues"><h3>{title} ({items.length})</h3><ul>{items.map((issue, index) => <li key={`${issue.external_id}-${index}`}>{issue.external_id && <strong>{issue.external_id}: </strong>}{issue.detail}</li>)}</ul></div>;
}
