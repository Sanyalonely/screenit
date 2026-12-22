// Optional backend origin for split hosting (cloud VITE_API_URL). Empty => same-origin relative paths.
const API_BASE = String(import.meta.env.VITE_API_URL ?? '').trim().replace(/\/+$/, '');

export async function api(path, options = {}) {
  let response;
  const url = API_BASE ? `${API_BASE}${path.startsWith('/') ? '' : '/'}${path}` : path;
  try {
    response = await fetch(url, {
      ...options,
      credentials: API_BASE ? 'include' : 'same-origin',
    });
  } catch {
    throw new Error('Не вдалося зв’язатися із сервером. Спробуйте ще раз.');
  }
  if (response.status === 401 && path.startsWith('/api/') && path !== '/api/me' && !path.startsWith('/api/auth/') && typeof window !== 'undefined') {
    window.dispatchEvent(new Event('screening:unauthorized'));
  }
  let body;
  try {
    body = await response.json();
  } catch {
    throw new Error(`Сервер повернув некоректну відповідь (${response.status}).`);
  }
  if (!response.ok) {
    const detail = body.detail;
    const message = typeof body.error === 'string' ? body.error : typeof detail === 'string' ? detail
      : Array.isArray(detail) ? detail.map((entry) => entry.msg).filter(Boolean).join('; ') : '';
    const failure = new Error(message || `Не вдалося виконати запит (${response.status}).`);
    failure.status = response.status;
    throw failure;
  }
  return body;
}

export function getStats() {
  return api('/api/stats', { cache: 'no-store' });
}

export function upload(path, file) {
  const body = new FormData();
  body.append('file', file);
  return api(path, { method: 'POST', body });
}

export function setFavorite(candidateId, isFavorite) {
  return api(`/api/candidates/${candidateId}/favorite`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ is_favorite: isFavorite }),
  });
}

export function setStatus(candidateId, status) {
  return api(`/api/candidates/${candidateId}/status`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ status }),
  });
}
