'use client';

// Estado compartilhado de "basis" das telas de investimento:
// - marking: 'mixed' (curva p/ RF com taxa + mercado p/ o resto) | 'market'
//   → PERSISTE em localStorage (lembra a última escolha entre sessões).
// - tax: 'gross' (bruto) | 'net' (líquido de IR/IOF estimado)
//   → NÃO persiste: sempre ABRE EM BRUTO. Trocar p/ Líquido vale só na sessão
//     (sincroniza entre telas via evento), e volta a Bruto ao recarregar.
import { useState, useEffect, useCallback } from 'react';

export type Marking = 'mixed' | 'market';
export type Tax = 'gross' | 'net';

const MKEY = 'inv-marking';
const EVT = 'inv-basis-change';

// Imposto só na sessão (reseta p/ Bruto no reload). Mantido em módulo p/
// persistir na navegação client-side e sincronizar entre componentes.
let _tax: Tax = 'gross';

function readMarking(): Marking {
  if (typeof window === 'undefined') return 'mixed';
  try {
    const m = window.localStorage.getItem(MKEY);
    if (m === 'market' || m === 'mixed') return m;
  } catch {
    /* ignore */
  }
  return 'mixed';
}

export function useBasis() {
  // Inicia no padrão (evita mismatch de hidratação); lê o estado após montar.
  const [state, setState] = useState<{ marking: Marking; tax: Tax }>({ marking: 'mixed', tax: 'gross' });

  useEffect(() => {
    const sync = () => setState({ marking: readMarking(), tax: _tax });
    sync();
    window.addEventListener(EVT, sync);
    window.addEventListener('storage', sync);
    return () => {
      window.removeEventListener(EVT, sync);
      window.removeEventListener('storage', sync);
    };
  }, []);

  const setMarking = useCallback((marking: Marking) => {
    try {
      window.localStorage.setItem(MKEY, marking);
    } catch {
      /* ignore */
    }
    window.dispatchEvent(new Event(EVT));
  }, []);

  const setTax = useCallback((tax: Tax) => {
    _tax = tax;
    window.dispatchEvent(new Event(EVT));
  }, []);

  return { marking: state.marking, tax: state.tax, setMarking, setTax };
}
