"""
Adaptadores Pluggy -> pipeline interno.

PluggyTransactionAdapter converte transações do Pluggy (contas correntes e cartões)
no mesmo "dict de linha" que os parsers de arquivo produzem, para reuso total de
`ImportService.ingest_rows` (multi-moeda, parcelas, dedup hash+fuzzy+id, categorização).

Convenção de sinal (confirmar no sandbox, flag `invert_sign` se necessário):
  Usamos o campo `type` do Pluggy (DEBIT/CREDIT) como fonte de verdade do sinal, com
  fallback para o sinal de `amount`. O resultado é o "delta ao saldo" da conta:
    - DEBIT  -> delta negativo  (conta corrente: saída; cartão: compra aumenta a dívida)
    - CREDIT -> delta positivo  (conta corrente: entrada; cartão: pagamento reduz dívida)
  Emitimos esse delta como colunas separadas entrada/saída (valores absolutos), o que
  faz o ImportService NÃO aplicar a auto-inversão de cartão (ela só roda com coluna
  única de valor) — então o sinal fica exatamente como calculamos aqui.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from datetime import date

from app.models.external_connection import ConnectionKind
from app.models.investment import AssetClassCode
from app.schemas.import_file import ColumnMapping
from app.services.parsers.base import normalize_name


# Mapeamento fixo de colunas das linhas sintéticas do Pluggy
PLUGGY_COLUMN_MAPPING = ColumnMapping(
    date_column="data",
    description_column="descricao",
    credit_column="entrada",
    debit_column="saida",
    installment_column="parcela",
)


def classify_kind(pluggy_account: Dict[str, Any]) -> ConnectionKind:
    """Deduz a rota de ingestão a partir do type/subtype da conta Pluggy."""
    acc_type = str(pluggy_account.get("type") or "").upper()
    subtype = str(pluggy_account.get("subtype") or "").upper()
    if acc_type == "CREDIT" or "CREDIT_CARD" in subtype:
        return ConnectionKind.CREDIT_CARD
    # BANK / CHECKING / SAVINGS -> conta corrente
    return ConnectionKind.CHECKING


def _as_decimal(value: Any) -> Decimal:
    if value is None:
        return Decimal("0")
    try:
        return Decimal(str(value))
    except Exception:
        return Decimal("0")


def _signed_delta(txn: Dict[str, Any], invert_sign: bool = False) -> Decimal:
    """Delta ao saldo da conta (positivo = entrada/pagamento, negativo = saída/compra).

    IMPORTANTE (confirmado no sandbox): o campo `amount` do Pluggy JÁ vem com o sinal
    correto do ponto de vista do saldo, em AMBOS os tipos de conta:
      - conta corrente: -100 (saída), +8500 (entrada)
      - cartão: -21,90 (compra, aumenta a dívida), +X (pagamento/estorno reduz)
    O campo `type` NÃO é confiável p/ cartão (uma compra vem como type=CREDIT com
    amount negativo). Por isso usamos o `amount` cru e ignoramos `type`.
    """
    delta = _as_decimal(txn.get("amount"))
    return -delta if invert_sign else delta


def _installment_label(txn: Dict[str, Any]) -> str:
    """Extrai 'N de M' do creditCardMetadata, se houver."""
    meta = txn.get("creditCardMetadata") or {}
    n = meta.get("installmentNumber")
    m = meta.get("totalInstallments")
    if n and m:
        return f"{int(n)} de {int(m)}"
    return ""


class PluggyTransactionAdapter:
    """Converte transações Pluggy de uma conta em linhas para ImportService.ingest_rows."""

    def __init__(self, invert_sign: bool = False):
        # invert_sign permite corrigir a convenção caso o sandbox mostre o contrário.
        self.invert_sign = invert_sign

    def build_rows(self, pluggy_txns: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        for txn in pluggy_txns:
            date_raw = str(txn.get("date") or "")[:10]
            merchant = txn.get("merchant") if isinstance(txn.get("merchant"), dict) else {}
            description = (
                txn.get("description")
                or txn.get("descriptionRaw")
                or merchant.get("name")
                or merchant.get("businessName")
                or "Lançamento Pluggy"
            )
            delta = _signed_delta(txn, self.invert_sign)
            entrada = str(delta) if delta >= 0 else ""
            saida = str(abs(delta)) if delta < 0 else ""
            rows.append({
                "data": date_raw,
                "descricao": str(description).strip(),
                "entrada": entrada,
                "saida": saida,
                "parcela": _installment_label(txn),
                "__pluggy_id": txn.get("id"),
            })
        return rows

    @property
    def column_mapping(self) -> ColumnMapping:
        return PLUGGY_COLUMN_MAPPING


def extract_card_due_date(pluggy_account: Dict[str, Any]) -> Optional[str]:
    """Data de vencimento da fatura atual (creditData.balanceDueDate), p/ card_payment_date."""
    credit = pluggy_account.get("creditData") or {}
    due = credit.get("balanceDueDate")
    if due:
        return str(due)[:10]
    return None


# --------------------------------------------------------------------------
# Investimentos
# --------------------------------------------------------------------------

# Pluggy investment.type / subtype -> AssetClassCode do nosso domínio.
# Confirmar cobertura no sandbox; desconhecidos caem em MULTIMERCADO (recategorizável).
_INVEST_TYPE_MAP = {
    "FIXED_INCOME": AssetClassCode.RENDA_FIXA,
    "MUTUAL_FUND": AssetClassCode.MULTIMERCADO,
    "EQUITY": AssetClassCode.RENDA_VARIAVEL,
    "ETF": AssetClassCode.RENDA_VARIAVEL,
    "SECURITY": AssetClassCode.RENDA_VARIAVEL,
    "REAL_ESTATE_FUND": AssetClassCode.FII,
    "COE": AssetClassCode.ALTERNATIVOS,
    "PENSION": AssetClassCode.PREVIDENCIA,
    "RETIREMENT": AssetClassCode.PREVIDENCIA,
    "CRYPTO": AssetClassCode.CRIPTO,
}


def _map_asset_class(inv: Dict[str, Any]) -> AssetClassCode:
    for key in (inv.get("type"), inv.get("subtype")):
        code = _INVEST_TYPE_MAP.get(str(key or "").upper())
        if code:
            return code
    return AssetClassCode.MULTIMERCADO


def _market_value(inv: Dict[str, Any]) -> Decimal:
    """Valor a mercado BRUTO da posição (antes de IR), p/ bater com o app/relatórios.

    No Open Finance de renda fixa, `amount` é o valor bruto e `balance` é o líquido
    (pós-IR): amount − taxes = balance. Usamos o BRUTO (`amount`) quando ele existe e é
    >= o líquido (`balance`); caso contrário caímos no balance/net worth/qtd×preço.
    """
    amount = inv.get("amount")
    balance = inv.get("balance")
    amount_d = _as_decimal(amount) if amount is not None else None
    balance_d = _as_decimal(balance) if balance is not None else None
    if amount_d is not None and (balance_d is None or amount_d >= balance_d):
        return amount_d
    if balance_d is not None:
        return balance_d
    for key in ("netWorth", "marketValue"):
        v = inv.get(key)
        if v is not None:
            return _as_decimal(v)
    value = inv.get("value")
    quantity = inv.get("quantity")
    if value is not None and quantity is not None:
        return _as_decimal(value) * _as_decimal(quantity)
    return amount_d if amount_d is not None else Decimal("0")


class PluggyInvestmentAdapter:
    """Converte /investments de um item Pluggy num ParsedSnapshot (reaproveita
    InvestmentImportService.save_snapshot — upsert idempotente por account+data)."""

    def build_snapshot(
        self, pluggy_investments: List[Dict[str, Any]], snapshot_date: date
    ) -> Dict[str, Any]:
        positions: List[Dict[str, Any]] = []
        total = Decimal("0")
        for inv in pluggy_investments:
            name = (inv.get("name") or inv.get("code") or "Ativo Pluggy").strip()
            value = _market_value(inv)
            total += value
            # value_invested: amount só quando NÃO foi usado como fallback do valor a mercado
            # value_invested = capital aplicado (amountOriginal), quando disponível
            invested = _as_decimal(inv.get("amountOriginal")) if inv.get("amountOriginal") is not None else None
            gross = _as_decimal(inv.get("amount")) if inv.get("amount") is not None else value
            net = _as_decimal(inv.get("balance")) if inv.get("balance") is not None else None
            positions.append({
                "name": name,
                "name_normalized": normalize_name(name),
                "asset_class": _map_asset_class(inv),
                "value": value,            # bruto (a mercado), bate com o app
                "value_gross": gross,
                "value_net": net,
                "value_invested": invested,
                "quantity": _as_decimal(inv.get("quantity")) if inv.get("quantity") is not None else None,
            })
        return {
            "snapshot_date": snapshot_date,
            "total_value": total,
            "available_balance": Decimal("0"),
            "positions": positions,
        }
