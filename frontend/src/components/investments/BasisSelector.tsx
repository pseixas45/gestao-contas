'use client';

// Seletores segmentados compartilhados: Marcação (Mercado/Mista) e Imposto (Bruto/Líquido).
// Usa o estado persistido em useBasis — trocar aqui reflete em todas as telas.
import { useBasis, Marking, Tax } from '@/lib/basis';

interface Props {
  showTax?: boolean;   // oculta Bruto/Líquido onde não faz sentido (ex: posição individual)
  className?: string;
}

export default function BasisSelector({ showTax = true, className = '' }: Props) {
  const { marking, tax, setMarking, setTax } = useBasis();

  return (
    <div className={`flex flex-wrap items-center gap-2 ${className}`}>
      <div
        className="inline-flex rounded-lg border border-slate-200 bg-white p-0.5"
        title="Mista: renda fixa com taxa contratada é marcada na curva (buy & hold); o resto a mercado."
      >
        {(([['mixed', 'Mista'], ['market', 'Mercado']] as [Marking, string][])).map(([val, label]) => (
          <button
            key={val}
            onClick={() => setMarking(val)}
            className={`text-xs px-3 py-1.5 rounded-md font-medium transition-colors ${
              marking === val ? 'bg-primary-600 text-white' : 'text-slate-600 hover:bg-slate-100'
            }`}
          >
            {label}
          </button>
        ))}
      </div>
      {showTax && (
        <div
          className="inline-flex rounded-lg border border-slate-200 bg-white p-0.5"
          title="Líquido: desconta IR/IOF estimado sobre o ganho de cada posição."
        >
          {(([['gross', 'Bruto'], ['net', 'Líquido']] as [Tax, string][])).map(([val, label]) => (
            <button
              key={val}
              onClick={() => setTax(val)}
              className={`text-xs px-3 py-1.5 rounded-md font-medium transition-colors ${
                tax === val ? 'bg-primary-600 text-white' : 'text-slate-600 hover:bg-slate-100'
              }`}
            >
              {label}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
