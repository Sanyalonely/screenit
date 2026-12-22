import { useEffect, useRef, useState } from 'react';

export default function Header({ view, onNavigate, theme, onToggleTheme, user, onLogout }) {
  const [menuOpen, setMenuOpen] = useState(false);
  const [emailOpen, setEmailOpen] = useState(false);
  const [error, setError] = useState('');
  const [loggingOut, setLoggingOut] = useState(false);
  const menuButton = useRef(null);
  const drawer = useRef(null);
  const avatar = useRef(null);

  function closeMenu() {
    setMenuOpen(false);
    menuButton.current?.focus();
  }

  useEffect(() => {
    if (!menuOpen) return;
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    drawer.current?.querySelector('button')?.focus();
    function keys(event) {
      if (event.key === 'Escape') { event.preventDefault(); closeMenu(); }
      if (event.key === 'Tab') {
        const controls = [menuButton.current, ...drawer.current.querySelectorAll('button')];
        const index = controls.indexOf(document.activeElement);
        const next = event.shiftKey ? (index - 1 + controls.length) % controls.length : (index + 1) % controls.length;
        event.preventDefault();
        controls[next].focus();
      }
    }
    document.addEventListener('keydown', keys);
    return () => {
      document.body.style.overflow = previousOverflow;
      document.removeEventListener('keydown', keys);
    };
  }, [menuOpen]);

  useEffect(() => {
    if (!emailOpen) return;
    setError('');
    function close(event) {
      if (event.key === 'Escape' || (event.type === 'pointerdown' && !avatar.current?.contains(event.target))) setEmailOpen(false);
    }
    document.addEventListener('pointerdown', close);
    document.addEventListener('keydown', close);
    return () => {
      document.removeEventListener('pointerdown', close);
      document.removeEventListener('keydown', close);
    };
  }, [emailOpen]);

  async function logout() {
    if (loggingOut) return;
    setLoggingOut(true);
    setError('');
    try { await onLogout(); }
    catch (failure) { setError(failure.message); }
    finally { setLoggingOut(false); }
  }

  function navigate(next) {
    onNavigate(next);
    closeMenu();
  }

  return <>
    <header className="header">
      <button ref={menuButton} className="icon-button menu-button" aria-label={menuOpen ? 'Закрити меню' : 'Відкрити меню'} aria-expanded={menuOpen} aria-controls="side-menu" onClick={() => menuOpen ? closeMenu() : setMenuOpen(true)}>
        <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" aria-hidden="true"><path d={menuOpen ? 'm6 6 12 12M6 18 18 6' : 'M4 6h16M4 12h16M4 18h16'} /></svg>
      </button>
      <div className="brand">
        <svg className="brand-mark" width="30" height="30" viewBox="0 0 30 30" role="img" aria-label="ScreenIT" focusable="false">
          <rect width="30" height="30" rx="8" fill="#fff" />
          <path d="M15 0h7a8 8 0 0 1 8 8v14a8 8 0 0 1-8 8h-7Z" fill="#000" />
          <path d="M21.7 8.5C20 6.8 17.9 6 15.2 6C11.1 6 8.5 8.2 8.5 11.5C8.5 14.6 10.9 16 14.7 16.8L16 17.1C18 17.6 18.7 18.1 18.7 19C18.7 20.2 17.5 20.9 15.4 20.9C13.1 20.9 11.3 20 9.7 18.5L7.4 21.1C9.4 23 12 24 15.3 24C19.7 24 22.4 21.9 22.4 18.6C22.4 15.5 20.2 14.1 16.3 13.2L14.8 12.9C12.9 12.4 12.2 11.9 12.2 11C12.2 9.9 13.3 9.2 15.2 9.2C17.1 9.2 18.7 9.8 20 11Z" fill="#000" stroke="#fff" strokeWidth="1.1" strokeLinejoin="round" paintOrder="stroke fill" />
          <rect x=".5" y=".5" width="29" height="29" rx="7.5" fill="none" stroke="var(--border)" />
        </svg>
        ScreenIT
      </div>
      <div className="toolbar">
        <nav aria-label="Розділи">
          <button className={view === 'main' ? 'nav-button active' : 'nav-button'} aria-pressed={view === 'main'} onClick={() => onNavigate('main')}>Головне меню</button>
          <button className={view === 'resumes' ? 'nav-button active' : 'nav-button'} aria-pressed={view === 'resumes'} onClick={() => onNavigate('resumes')}>Резюме</button>
          <button className={view === 'vacancies' ? 'nav-button active' : 'nav-button'} aria-pressed={view === 'vacancies'} onClick={() => onNavigate('vacancies')}>Вакансії</button>
        </nav>
        <button className="icon-button" aria-label={theme === 'dark' ? 'Увімкнути світлу тему' : 'Увімкнути темну тему'} aria-pressed={theme === 'dark'} onClick={onToggleTheme}>
          <svg width="21" height="21" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" aria-hidden="true">
            {theme === 'dark' ? <><circle cx="12" cy="12" r="4" /><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5" /></> : <path d="M20.5 14.1A8.5 8.5 0 0 1 9.9 3.5a8.5 8.5 0 1 0 10.6 10.6Z" />}
          </svg>
        </button>
      </div>
    </header>
    {menuOpen && <>
      <button className="drawer-backdrop" aria-label="Закрити меню натисканням поза панеллю" tabIndex={-1} onClick={closeMenu} />
      <aside id="side-menu" ref={drawer} className="drawer" aria-label="Меню кандидатів">
        <p className="eyebrow">Кандидати</p>
        <nav aria-label="Кандидати">
          <button className={view === 'favorites' ? 'drawer-link active' : 'drawer-link'} onClick={() => navigate('favorites')}>Обране</button>
          <button className={view === 'candidates' ? 'drawer-link active' : 'drawer-link'} onClick={() => navigate('candidates')}>Усі кандидати</button>
        </nav>
      </aside>
    </>}
    <div className="avatar-dock" ref={avatar}>
      <button className="icon-button avatar-button" aria-label="Електронна пошта користувача" aria-expanded={emailOpen} aria-controls="avatar-email" onClick={() => setEmailOpen(!emailOpen)}>
        <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" aria-hidden="true"><circle cx="12" cy="8" r="3.5" /><path d="M5 21v-2a7 7 0 0 1 14 0v2" /></svg>
      </button>
      {emailOpen && <div id="avatar-email" className="avatar-email">
        <div className="avatar-account"><span>{user.email}</span>
          <button className="icon-button" aria-label="Вийти з акаунта" disabled={loggingOut} onClick={logout}>
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" aria-hidden="true"><path d="M9 4H4v16h5M9 12h12m-4-4 4 4-4 4" /></svg>
          </button>
        </div>
        {error && <p className="error" role="alert">{error}</p>}
      </div>}
    </div>
  </>;
}
