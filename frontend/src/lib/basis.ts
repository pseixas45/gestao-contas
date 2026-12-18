'use client';

// Estado compartilhado de "basis" das telas de investimento:
// - marking: 'mixed' (curva p/ RF com taxa + mercado p/ o resto) | 'market'
// - tax: 'gross' (bruto) | 'net' (líquido de IR/IOF estimado)
// Persistido em localStorage e sincronizado entre componentes/telas via evento.
import { useState, useEffect, useCallback } from 'react';

export type Marking = 'mixed' | 'market';
export type Tax = 'gross' | 'net';

const KEY = 'inv-basis';
const EVT = 'inv-basis-change';

function read(): { marking: Marking; tax: Tax } {
  if (typeof window === 'undefined') return { marking: 'mixed', tax: 'gross' };
  try {
    const raw = window.localStorage.getItem(KEY);
    if (raw) {
      const p = JSON.parse(raw);
      return {
        marking: p.marking === 'market' ? 'market' : 'mixed',
        tax: p.tax === 'net' ? 'net' : 'gross',
      };
    }
  } catch {
    /* ignore */
  }
  return { marking: 'mixed', tax: 'gross' };
}

export function useBasis() {
  // Inicia no padrão (evita mismatch de hidratação); lê o localStorage após montar.
  const [state, setState] = useState<{ marking: Marking; tax: Tax }>({ marking: 'mixed', tax: 'gross' });

  useEffect(() => {
    setState(read());
    const sync = () => setState(read());
    window.addEventListener(EVT, sync);
    window.addEventListener('storage', sync);
    return () => {
      window.removeEventListener(EVT, sync);
      window.removeEventListener('storage', sync);
    };
  }, []);

  const persist = useCallback((next: { marking: Marking; tax: Tax }) => {
    try {
      window.localStorage.setItem(KEY, JSON.stringify(next));
    } catch {
      /* ignore */
    }
    window.dispatchEvent(new Event(EVT));
  }, []);

  const setMarking = useCallback((marking: Marking) => persist({ ...read(), marking }), [persist]);
  const setTax = useCallback((tax: Tax) => persist({ ...read(), tax }), [persist]);

  return { marking: state.marking, tax: state.tax, setMarking, setTax };
}
