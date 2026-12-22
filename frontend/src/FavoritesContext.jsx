import { createContext, useCallback, useContext, useRef, useState } from 'react';
import { setFavorite } from './api';

const FavoritesContext = createContext(null);

export function FavoritesProvider({ children }) {
  const [states, setStates] = useState({});
  const [revision, setRevision] = useState(0);
  const version = useRef(0);
  const inFlight = useRef(new Set());

  async function toggle(candidate) {
    const id = candidate.id;
    if (inFlight.current.has(id)) return;
    const value = states[id]?.value ?? candidate.is_favorite;
    inFlight.current.add(id);
    setStates((previous) => ({ ...previous, [id]: { value, busy: true, error: '' } }));
    try {
      const saved = await setFavorite(id, !value);
      setStates((previous) => ({ ...previous, [id]: { value: saved.is_favorite, busy: false, error: '' } }));
      version.current += 1;
      setRevision(version.current);
    } catch (failure) {
      setStates((previous) => ({ ...previous, [id]: { value, busy: false, error: failure.message } }));
    } finally {
      inFlight.current.delete(id);
    }
  }

  const sync = useCallback((candidates, requestRevision) => {
    if (requestRevision !== version.current) return;
    setStates((previous) => {
      const next = { ...previous };
      for (const candidate of candidates) {
        if (!inFlight.current.has(candidate.id)) next[candidate.id] = { value: candidate.is_favorite, busy: false, error: '' };
      }
      return next;
    });
  }, []);

  return <FavoritesContext.Provider value={{ states, revision, toggle, sync }}>{children}</FavoritesContext.Provider>;
}

export function useFavorites() {
  return useContext(FavoritesContext);
}
