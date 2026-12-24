import { useEffect, useState } from 'react';
import { getStats } from './api';

const counters = [
  // StatsResult.found is cumulative (all api-source candidates ever saved), not the
  // per-search "Знайдено" counter, so the label must not look like a search result.
  ['found', 'Збережено знайдених'],
  ['accepted', 'Прийнято'],
  ['rejected', 'Відхилено'],
  ['favorites', 'В обраному'],
];

export default function MainMenu() {
  const [stats, setStats] = useState(null);
  const [error, setError] = useState('');
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let active = true;
    setStats(null);
    setError('');
    getStats().then((data) => { if (active) setStats(data); })
      .catch((failure) => { if (active) setError(failure.message); });
    return () => { active = false; };
  }, [attempt]);

  return <section aria-labelledby="main-menu-title">
    <div className="section-heading"><div><p className="eyebrow">Ваші кандидати</p><h1 id="main-menu-title">Головне меню</h1></div></div>
    {!stats && !error && <p className="muted" role="status">Завантаження статистики…</p>}
    {error && <><p className="error" role="alert">{error}</p><button className="secondary" onClick={() => setAttempt((previous) => previous + 1)}>Повторити</button></>}
    {stats && <dl className="stats-grid" aria-label="Статистика ваших кандидатів">
      {counters.map(([key, label]) => <div className="stat-card" key={key}><dt>{label}</dt><dd>{stats[key]}</dd></div>)}
    </dl>}
  </section>;
}
