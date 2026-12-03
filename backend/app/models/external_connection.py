"""
Integração com provedores de Open Finance (Pluggy).

- ExternalConnection: mapeia uma conta/cartão/carteira do provedor (Pluggy item +
  account) para uma conta interna. Guarda só ids públicos — credenciais do provedor
  ficam em env var, nunca no banco.
- SyncRun: log de cada execução de sincronização (cron ou manual), para auditoria
  e para evitar rodar duas vezes no mesmo dia.
"""

from datetime import datetime
import enum
from sqlalchemy import (
    Column, Integer, String, DateTime, Date, ForeignKey, Boolean, Text, Enum, Index
)
from sqlalchemy.orm import relationship
from app.database import Base


class ConnectionKind(str, enum.Enum):
    """Define a rota de ingestão da conexão."""
    CHECKING = "checking"         # Conta corrente -> Transaction
    CREDIT_CARD = "credit_card"   # Cartão de crédito -> Transaction
    INVESTMENT = "investment"     # Carteira -> InvestmentSnapshot/Position


class SyncTrigger(str, enum.Enum):
    CRON = "cron"
    MANUAL = "manual"


class SyncRunStatus(str, enum.Enum):
    RUNNING = "running"
    OK = "ok"
    DIVERGENCE = "divergence"   # concluiu mas com divergência de saldo em alguma conta
    PARTIAL = "partial"         # algumas conexões falharam
    FAILED = "failed"


class ExternalConnection(Base):
    """Liga uma conta/cartão/carteira interna a uma conta do provedor (Pluggy)."""

    __tablename__ = "external_connections"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("bank_accounts.id"), nullable=False)
    provider = Column(String(20), nullable=False, default="pluggy")

    # Ids públicos do provedor (nunca credenciais)
    pluggy_item_id = Column(String(64), nullable=False, index=True)
    pluggy_account_id = Column(String(64), nullable=True, index=True)  # null p/ invest. agregado

    kind = Column(Enum(ConnectionKind, inherit_schema=True), nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)

    # Convenção de sinal do `amount` do Pluggy varia por fonte: conta corrente já vem
    # com sinal correto; cartão real (Open Finance) traz COMPRA positiva (perspectiva
    # da fatura) e precisa inverter p/ a nossa convenção (compra negativa = +dívida).
    # None = heurística (inverte se cartão); True/False = override explícito por conexão.
    invert_amount = Column(Boolean, nullable=True)

    # Estado da última sincronização
    last_synced_at = Column(DateTime, nullable=True)
    last_status = Column(String(20), nullable=True)   # ok / login_error / divergence / error
    last_cursor_date = Column(Date, nullable=True)    # janela incremental de transações

    notes = Column(String(500), nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    account = relationship("BankAccount")

    __table_args__ = (
        Index("idx_extconn_item", "pluggy_item_id"),
        Index("idx_extconn_account", "account_id"),
    )

    def __repr__(self):
        return f"<ExternalConnection {self.provider} item={self.pluggy_item_id} -> account={self.account_id}>"


class SyncRun(Base):
    """Log de uma execução de sincronização."""

    __tablename__ = "sync_runs"

    id = Column(Integer, primary_key=True, index=True)
    started_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    finished_at = Column(DateTime, nullable=True)
    trigger = Column(Enum(SyncTrigger, inherit_schema=True), nullable=False, default=SyncTrigger.MANUAL)
    status = Column(Enum(SyncRunStatus, inherit_schema=True), nullable=False, default=SyncRunStatus.RUNNING)

    # Resumo por conta (contagens: novas / duplicatas / divergência / erros)
    summary_json = Column(Text, nullable=True)
    email_sent = Column(Boolean, default=False)
    error_message = Column(Text, nullable=True)

    __table_args__ = (
        Index("idx_syncrun_started", "started_at"),
    )

    def __repr__(self):
        return f"<SyncRun {self.id} {self.status} {self.started_at}>"
