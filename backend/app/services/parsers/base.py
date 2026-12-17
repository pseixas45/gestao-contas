"""Helpers compartilhados e tipos para parsers de investimentos."""
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, TypedDict

from app.models.investment import AssetClassCode, RateIndex, RateType


class ParsedPosition(TypedDict, total=False):
    """Posição parseada de um extrato."""
    name: str
    name_normalized: str
    asset_class: AssetClassCode
    value: Decimal
    value_invested: Optional[Decimal]
    value_gross: Optional[Decimal]
    value_net: Optional[Decimal]
    quantity: Optional[Decimal]
    allocation_pct: Optional[Decimal]
    yield_net_pct: Optional[Decimal]
    yield_gross_pct: Optional[Decimal]
    yield_value: Optional[Decimal]
    yield_month_value: Optional[Decimal]
    maturity_date: Optional[date]
    contracted_rate: Optional[str]
    rate_index: Optional[RateIndex]
    rate_spread: Optional[Decimal]
    rate_type: Optional[RateType]
    application_date: Optional[date]


class ParsedSnapshot(TypedDict, total=False):
    """Resultado completo do parse de um extrato."""
    snapshot_date: date
    total_value: Optional[Decimal]
    total_invested: Optional[Decimal]
    available_balance: Decimal
    total_gross: Optional[Decimal]
    total_net: Optional[Decimal]
    yield_month_value: Optional[Decimal]
    positions: List[ParsedPosition]


# ============================================================
# Helpers de parsing
# ============================================================

def parse_money(value: Any) -> Optional[Decimal]:
    """'R$ 154.250,73' -> Decimal('154250.73'). Aceita float/int."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    s = str(value).strip()
    if not s:
        return None
    s = s.replace("R$", "").replace("R\\$", "").strip()
    # Remover espaços no meio (ex: "154 250,73")
    s = s.replace("\xa0", "").replace(" ", "")
    # Detectar negativo
    negative = False
    if s.endswith("-") or s.startswith("-"):
        negative = True
        s = s.strip("-")
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        val = Decimal(s)
        return -val if negative else val
    except (InvalidOperation, ValueError):
        return None


def parse_pct(value: Any) -> Optional[Decimal]:
    """'9,18%' -> Decimal('9.18')."""
    if value is None or value == "":
        return None
    s = str(value).strip().replace("%", "").strip()
    if not s or s == "-":
        return None
    negative = False
    if s.startswith("-"):
        negative = True
        s = s[1:]
    s = s.replace(",", ".")
    try:
        val = Decimal(s)
        return -val if negative else val
    except (InvalidOperation, ValueError):
        return None


def parse_date_br(value: Any) -> Optional[date]:
    """'31/12/2025' -> date(2025,12,31). Aceita datetime/date."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value).strip()
    if s == "-" or s == "--":
        return None
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    # Ano com 2 dígitos
    m = re.match(r"(\d{2})/(\d{2})/(\d{2})$", s)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        y = 2000 + y if y < 50 else 1900 + y
        try:
            return date(y, mo, d)
        except ValueError:
            pass
    return None


def normalize_name(name: str) -> str:
    """Normaliza nome de ativo para matching entre snapshots."""
    if not name:
        return ""
    s = str(name).strip().upper()
    s = re.sub(r"\s+", " ", s)
    # Tratar mojibake (latin-1 → utf-8)
    try:
        s = s.encode("latin-1").decode("utf-8").upper()
    except (UnicodeDecodeError, UnicodeEncodeError):
        pass
    return s


# Mapeamento de subcategorias → AssetClassCode
SUBCATEGORY_MAP = {
    "alternativos": AssetClassCode.ALTERNATIVOS,
    "inflacao": AssetClassCode.INFLACAO,
    "inflação": AssetClassCode.INFLACAO,
    "pre-fixado": AssetClassCode.PRE_FIXADO,
    "prefixado": AssetClassCode.PRE_FIXADO,
    "prefixada": AssetClassCode.PRE_FIXADO,
    "pré-fixado": AssetClassCode.PRE_FIXADO,
    "pos-fixado": AssetClassCode.POS_FIXADO,
    "pós-fixado": AssetClassCode.POS_FIXADO,
    "pos-fixada": AssetClassCode.POS_FIXADO,
    "pós-fixada": AssetClassCode.POS_FIXADO,
    "fundos listados": AssetClassCode.FII,
    "fii": AssetClassCode.FII,
    "fundos imobiliarios": AssetClassCode.FII,
    "fundos imobiliários": AssetClassCode.FII,
    "renda variavel": AssetClassCode.RENDA_VARIAVEL,
    "renda variável": AssetClassCode.RENDA_VARIAVEL,
    "acoes": AssetClassCode.RENDA_VARIAVEL,
    "ações": AssetClassCode.RENDA_VARIAVEL,
    "multimercado": AssetClassCode.MULTIMERCADO,
    "multimercados": AssetClassCode.MULTIMERCADO,
    "cripto": AssetClassCode.CRIPTO,
    "crypto": AssetClassCode.CRIPTO,
    "bitcoin": AssetClassCode.CRIPTO,
    "cambial": AssetClassCode.CAMBIAL,
    "previdencia": AssetClassCode.PREVIDENCIA,
    "previdência": AssetClassCode.PREVIDENCIA,
    "vgbl": AssetClassCode.PREVIDENCIA,
    "pgbl": AssetClassCode.PREVIDENCIA,
}


def detect_asset_class(label: str) -> Optional[AssetClassCode]:
    """Detecta classe do ativo a partir de um label/nome de seção."""
    if not label:
        return None
    # Tratar mojibake
    try:
        label = label.encode("latin-1").decode("utf-8")
    except (UnicodeDecodeError, UnicodeEncodeError):
        pass
    s = str(label).lower().strip()
    # Padrão "X% | Subcategoria"
    parts = s.split("|")
    if len(parts) > 1:
        s = parts[-1].strip()
    for k, v in SUBCATEGORY_MAP.items():
        if k in s:
            return v
    return None


# ============================================================
# Identidade canônica de títulos do Tesouro Direto
# ------------------------------------------------------------
# A XP reescreve o nome do título a cada mês ("NTN-B Principal - MAI/2035
# IPCA+7,05" -> "NTN-B Principal - MAI/2035" -> "NTN-B Principal - IPC-A +").
# Matching por nome cria asset novo a cada renomeação (over-split) ou funde
# títulos diferentes quando o nome perde o detalhe (over-merge). A identidade
# ESTÁVEL de um título do Tesouro é (tipo + vencimento + taxa contratada).
# ============================================================

_MESES_PT = ["JAN", "FEV", "MAR", "ABR", "MAI", "JUN",
             "JUL", "AGO", "SET", "OUT", "NOV", "DEZ"]


def parse_rate_spec(*texts: Any):
    """Extrai (RateIndex, spread Decimal, RateType) de rótulos de taxa.

    Aceita 'IPCA+7,05', 'IPC-A + 7,05%', 'IPCA + 7,5', '100% CDI', 'CDI+2'.
    Retorna (None, None, None) se não reconhecer.
    """
    for t in texts:
        if not t:
            continue
        s = str(t).upper()
        s = s.replace("IPC-A", "IPCA").replace("IGP-M", "IGPM")
        s = s.replace(" ", "").replace("%", "")
        # Índices de inflação / aditivos: IPCA+7,05, IGPM+5
        m = re.search(r"(IPCA|IGPM)\+?(\d+(?:[.,]\d+)?)", s)
        if m:
            idx = RateIndex.IPCA if m.group(1) == "IPCA" else RateIndex.IGPM
            return idx, Decimal(m.group(2).replace(",", ".")), RateType.SPREAD
        # Percentual do CDI: 100%CDI / 100CDI
        m = re.search(r"(\d+(?:[.,]\d+)?)CDI", s)
        if m:
            return RateIndex.CDI, Decimal(m.group(1).replace(",", ".")), RateType.PERCENTAGE
        # CDI + spread: CDI+2
        m = re.search(r"CDI\+(\d+(?:[.,]\d+)?)", s)
        if m:
            return RateIndex.CDI, Decimal(m.group(1).replace(",", ".")), RateType.SPREAD
        # Prefixado: PRE 12,5 / 12,5% a.a.
        m = re.search(r"PRE\D*(\d+(?:[.,]\d+)?)", s)
        if m:
            return RateIndex.PRE, Decimal(m.group(1).replace(",", ".")), RateType.SPREAD
    return None, None, None


def tesouro_type(name: str) -> Optional[str]:
    """Classifica um título do Tesouro pelo nome (tolerante a variações).

    'NTN-B Principal - MAI/2035' / 'NTNB PRINC mai/2035' -> 'NTN-B Principal'
    'NTN-B - AGO/2040' (com juros) -> 'NTN-B'
    Retorna None se não for Tesouro Direto (debênture, CRI, ação, fundo...).
    """
    if not name:
        return None
    s = normalize_name(name)
    if re.search(r"NTN-?B\s*PRINC", s):
        return "NTN-B Principal"
    if re.search(r"NTN-?B", s):
        return "NTN-B"
    if re.search(r"NTN-?F", s):
        return "NTN-F"
    if re.search(r"\bLTN\b", s):
        return "LTN"
    if re.search(r"\bLFT\b", s):
        return "LFT"
    return None


def canonical_tesouro_name(ttype: str, maturity: date,
                           index: Optional[RateIndex], spread: Optional[Decimal]) -> str:
    """Nome canônico estável: 'NTN-B Principal MAI/2035 (IPCA+7,05%)'."""
    mlabel = f"{_MESES_PT[maturity.month - 1]}/{maturity.year}"
    if index is not None and spread is not None:
        rate = f"{index.value}+{spread:.2f}".replace(".", ",") + "%"
        return f"{ttype} {mlabel} ({rate})"
    return f"{ttype} {mlabel}"


_PREV_RE = re.compile(r"\b(VGBL|PGBL|FLEXPREV)\b")


def prev_rotating_canonical(name: str) -> Optional[str]:
    """Identidade estável de fundo de previdência Itaú com sufixo numérico rotativo.

    O Itaú rotaciona o número final do nome do fundo a cada mês (ex: "Itau Person
    Kinea Acoes Vgbl 6" -> "...Vgbl 2" -> "...Vgbl 4"), o que faz o matching por
    nome criar um asset novo por mês. A identidade estável é o nome SEM o sufixo
    numérico final. Retorna esse nome; None se não for previdência c/ sufixo.
    """
    if not name:
        return None
    s = name.strip()
    if not re.search(r"\s\d+$", s):          # sem número solto no fim
        return None
    if not _PREV_RE.search(normalize_name(s)):  # precisa ser previdência
        return None
    return re.sub(r"\s+\d+\s*$", "", s).strip()


def tesouro_identity(name: str, maturity: Optional[date],
                     spread: Optional[Decimal]) -> Optional[tuple]:
    """Chave de identidade estável do título, ou None se não aplicável.

    Só retorna chave quando há tipo de Tesouro + vencimento + taxa — os três
    campos necessários para distinguir lotes (ex: dois MAI/2035 a 7,05% e 7,50%).
    """
    ttype = tesouro_type(name)
    if ttype and maturity is not None and spread is not None:
        return (ttype, maturity, round(float(spread), 2))
    return None
