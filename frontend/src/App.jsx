import { useEffect, useState } from 'react';
import Header from './Header';
import MainMenu from './MainMenu';
import ResumeSection from './ResumeSection';
import VacanciesSection from './VacanciesSection';
import CandidateTabs from './CandidateTabs';
import FavoritesView from './FavoritesView';
import { FavoritesProvider } from './FavoritesContext';
import AuthForm from './AuthForm';
import { api } from './api';

export default function App() {
  const [view, setView] = useState('main');
  const [theme, setTheme] = useState(() => document.documentElement.dataset.theme === 'dark' ? 'dark' : 'light');
  const [user, setUser] = useState(null);
  const [checking, setChecking] = useState(true);
  const [authError, setAuthError] = useState('');
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    function unauthorized() {
      setUser(null);
      setAuthError('');
      setView('main');
    }
    window.addEventListener('screening:unauthorized', unauthorized);
    return () => window.removeEventListener('screening:unauthorized', unauthorized);
  }, []);
  useEffect(() => {
    let active = true;
    setChecking(true);
    setAuthError('');
    api('/api/me').then((data) => { if (active) setUser(data); })
      .catch((failure) => { if (active) { setUser(null); if (failure.status !== 401) setAuthError(failure.message); } })
      .finally(() => { if (active) setChecking(false); });
    return () => { active = false; };
  }, [attempt]);
  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    try { localStorage.setItem('screening.theme', theme); } catch { /* The current theme still works when storage is unavailable. */ }
  }, [theme]);
  function toggleTheme() { setTheme((previous) => previous === 'dark' ? 'light' : 'dark'); }
  async function logout() {
    await api('/api/auth/logout', { method: 'POST' });
    setUser(null);
    setView('main');
  }
  if (checking || !user) return <main className="auth-page">
    {checking ? <p className="muted" role="status">Перевірка сесії…</p> : authError ? <div className="auth-card"><p className="error" role="alert">{authError}</p><button className="secondary" onClick={() => setAttempt((previous) => previous + 1)}>Повторити</button></div> : <AuthForm onAuthenticated={setUser} />}
  </main>;
  return (
    <FavoritesProvider>
      <Header view={view} onNavigate={setView} theme={theme} onToggleTheme={toggleTheme} user={user} onLogout={logout} />
      <main className="page">
        {view === 'main' && <MainMenu />}
        <div hidden={view !== 'resumes'}><ResumeSection /></div>
        <div hidden={view !== 'vacancies'}><VacanciesSection /></div>
        {view === 'candidates' && <CandidateTabs />}
        {view === 'favorites' && <FavoritesView />}
      </main>
      <footer>ScreenIT · підбір та оцінка резюме</footer>
    </FavoritesProvider>
  );
}
