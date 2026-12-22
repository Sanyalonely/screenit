import { useState } from 'react';
import { api } from './api';

export default function AuthForm({ onAuthenticated }) {
  const [mode, setMode] = useState('register');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const registering = mode === 'register';

  async function submit(event) {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      const user = await api(`/api/auth/${mode}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email, password }),
      });
      setPassword('');
      onAuthenticated(user);
    } catch (failure) {
      setError(failure.message);
    } finally {
      setBusy(false);
    }
  }

  return <section className="auth-card" aria-labelledby="auth-title">
    <p className="eyebrow">ScreenIT</p>
    <h1 id="auth-title">{registering ? 'Реєстрація' : 'Вхід'}</h1>
    <form className="auth-form" onSubmit={submit} aria-busy={busy}>
      <label htmlFor="auth-email">Електронна пошта</label>
      <input id="auth-email" name="email" type="email" autoComplete="email" required maxLength={254} value={email} disabled={busy} onChange={(event) => setEmail(event.target.value)} />
      <label htmlFor="auth-password">Пароль</label>
      <input id="auth-password" name="password" type="password" autoComplete={registering ? 'new-password' : 'current-password'} required minLength={registering ? 8 : 1} maxLength={1024} value={password} disabled={busy} aria-describedby={registering ? 'password-hint' : undefined} onChange={(event) => setPassword(event.target.value)} />
      {registering && <p id="password-hint" className="muted small">Щонайменше 8 символів.</p>}
      {error && <p className="error" role="alert">{error}</p>}
      <button className="primary" type="submit" disabled={busy}>{busy ? 'Зачекайте…' : registering ? 'Створити акаунт' : 'Увійти'}</button>
    </form>
    <p className="auth-switch small"><a href={registering ? '#login' : '#register'} aria-disabled={busy} tabIndex={busy ? -1 : undefined} onClick={(event) => {
      event.preventDefault();
      if (busy) return;
      setMode(registering ? 'login' : 'register');
      setPassword('');
      setError('');
    }}>{registering ? 'Вже є акаунт? Увійти' : 'Немає акаунта? Зареєструватися'}</a></p>
  </section>;
}
