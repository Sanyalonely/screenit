import { useId, useRef, useState } from 'react';
import { upload } from './api';

export default function UploadForm({ path, accept, label, hint, onUploaded, disabled = false }) {
  const id = useId();
  const input = useRef(null);
  const [file, setFile] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function submit(event) {
    event.preventDefault();
    if (!file || busy || disabled) return;
    setBusy(true);
    setError('');
    try {
      const result = await upload(path, file);
      onUploaded(result);
      setFile(null);
      input.current.value = '';
    } catch (failure) {
      setError(failure.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="upload-form" onSubmit={submit} aria-busy={busy}>
      <div><label htmlFor={id}>{label}</label><p className="muted small">{hint} · до 10 МіБ</p></div>
      <div className="upload-controls">
        <input ref={input} id={id} type="file" accept={accept} required disabled={busy || disabled} onChange={(event) => { setFile(event.target.files[0] || null); setError(''); }} />
        <button className="primary" type="submit" disabled={!file || busy || disabled}>{busy ? 'Завантаження…' : 'Завантажити'}</button>
      </div>
      {error && <p className="error" role="alert">{error}</p>}
    </form>
  );
}
