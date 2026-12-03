"""
Rotas de sincronização Open Finance (Pluggy).

- connect-token: gera token server-side p/ o widget Pluggy Connect.
- connections: CRUD do mapeamento item/conta Pluggy <-> conta interna.
- run: dispara a sincronização (cron via X-Sync-Token, ou manual via JWT).
- runs: histórico de execuções.

Credenciais do Pluggy ficam só no backend (env var), nunca no frontend.
"""
from typing import Optional, List
from datetime import date
import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Header
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session
from jose import jwt, JWTError

from app.api.deps import get_db
from app.config import settings
from app.models import User, BankAccount
from app.models.external_connection import (
    ExternalConnection, SyncRun, ConnectionKind, SyncTrigger,
)
from app.utils.security import get_current_active_user
from app.services.pluggy_client import PluggyClient, PluggyError
from app.services.sync_service import SyncService

logger = logging.getLogger(__name__)
router = APIRouter()


# ----------------------------------------------------------------- schemas
class ConnectTokenRequest(BaseModel):
    item_id: Optional[str] = None
    client_user_id: Optional[str] = None


class ConnectTokenResponse(BaseModel):
    accessToken: str


class ConnectionCreate(BaseModel):
    account_id: int
    pluggy_item_id: str
    pluggy_account_id: Optional[str] = None
    kind: ConnectionKind
    invert_amount: Optional[bool] = None
    notes: Optional[str] = None


class ConnectionUpdate(BaseModel):
    is_active: Optional[bool] = None
    account_id: Optional[int] = None
    pluggy_account_id: Optional[str] = None
    last_cursor_date: Optional[date] = None
    invert_amount: Optional[bool] = None
    notes: Optional[str] = None


class ConnectionResponse(BaseModel):
    id: int
    account_id: int
    provider: str
    pluggy_item_id: str
    pluggy_account_id: Optional[str]
    kind: ConnectionKind
    is_active: bool
    last_synced_at: Optional[str] = None
    last_status: Optional[str] = None
    notes: Optional[str] = None
    model_config = ConfigDict(from_attributes=True)


class SyncRunResponse(BaseModel):
    id: int
    started_at: str
    finished_at: Optional[str] = None
    trigger: str
    status: str
    email_sent: bool
    summary: Optional[dict] = None


class RunRequest(BaseModel):
    connection_ids: Optional[List[int]] = None


# -------------------------------------------------------------- auth helper
def require_sync_access(
    x_sync_token: Optional[str] = Header(None, alias="X-Sync-Token"),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
) -> None:
    """Autoriza /sync/run por X-Sync-Token (cron) OU JWT de usuário ativo (manual)."""
    if settings.SYNC_TOKEN and x_sync_token and x_sync_token == settings.SYNC_TOKEN:
        return
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1]
        try:
            payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
            username = payload.get("sub")
            user = db.query(User).filter(User.username == username).first()
            if user and user.is_active:
                return
        except JWTError:
            pass
    raise HTTPException(status_code=401, detail="Não autorizado (requer JWT válido ou X-Sync-Token)")


# ------------------------------------------------------------- connect token
@router.post("/connect-token", response_model=ConnectTokenResponse)
async def create_connect_token(
    body: ConnectTokenRequest = ConnectTokenRequest(),
    current_user: User = Depends(get_current_active_user),
):
    """Cria um Connect Token do Pluggy (server-side) p/ o frontend abrir o widget."""
    client = PluggyClient()
    try:
        token = await client.create_connect_token(item_id=body.item_id, client_user_id=body.client_user_id)
    except PluggyError as e:
        logger.warning("Falha ao gerar connect token: %s", e)
        raise HTTPException(status_code=502, detail=f"Pluggy: {e}")
    return ConnectTokenResponse(accessToken=token)


# ---------------------------------------------------------------- connections
@router.get("/connections", response_model=List[ConnectionResponse])
def list_connections(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    conns = db.query(ExternalConnection).order_by(ExternalConnection.id).all()
    out = []
    for c in conns:
        out.append(ConnectionResponse(
            id=c.id, account_id=c.account_id, provider=c.provider,
            pluggy_item_id=c.pluggy_item_id, pluggy_account_id=c.pluggy_account_id,
            kind=c.kind, is_active=c.is_active,
            last_synced_at=c.last_synced_at.isoformat() if c.last_synced_at else None,
            last_status=c.last_status, notes=c.notes,
        ))
    return out


@router.post("/connections", response_model=ConnectionResponse)
def create_connection(
    body: ConnectionCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    account = db.query(BankAccount).filter(BankAccount.id == body.account_id).first()
    if not account:
        raise HTTPException(status_code=404, detail="Conta interna não encontrada")
    conn = ExternalConnection(
        account_id=body.account_id, provider="pluggy",
        pluggy_item_id=body.pluggy_item_id, pluggy_account_id=body.pluggy_account_id,
        kind=body.kind, invert_amount=body.invert_amount, notes=body.notes, is_active=True,
    )
    db.add(conn)
    db.commit()
    db.refresh(conn)
    return ConnectionResponse.model_validate(conn)


@router.patch("/connections/{conn_id}", response_model=ConnectionResponse)
def update_connection(
    conn_id: int,
    body: ConnectionUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    conn = db.query(ExternalConnection).filter(ExternalConnection.id == conn_id).first()
    if not conn:
        raise HTTPException(status_code=404, detail="Conexão não encontrada")
    if body.is_active is not None:
        conn.is_active = body.is_active
    if body.account_id is not None:
        conn.account_id = body.account_id
    if body.pluggy_account_id is not None:
        conn.pluggy_account_id = body.pluggy_account_id
    if body.last_cursor_date is not None:
        conn.last_cursor_date = body.last_cursor_date
    if body.invert_amount is not None:
        conn.invert_amount = body.invert_amount
    if body.notes is not None:
        conn.notes = body.notes
    db.commit()
    db.refresh(conn)
    return ConnectionResponse.model_validate(conn)


# ----------------------------------------------------------------------- run
@router.post("/run")
async def run_sync(
    body: RunRequest = RunRequest(),
    x_sync_token: Optional[str] = Header(None, alias="X-Sync-Token"),
    db: Session = Depends(get_db),
    _auth: None = Depends(require_sync_access),
):
    """Dispara a sincronização. Cron usa X-Sync-Token; manual usa JWT."""
    trigger = SyncTrigger.CRON if (settings.SYNC_TOKEN and x_sync_token == settings.SYNC_TOKEN) else SyncTrigger.MANUAL
    service = SyncService(db)
    try:
        summary = await service.run(trigger=trigger, connection_ids=body.connection_ids)
    except PluggyError as e:
        raise HTTPException(status_code=502, detail=f"Pluggy: {e}")
    return summary


# ---------------------------------------------------------------------- runs
@router.get("/runs", response_model=List[SyncRunResponse])
def list_runs(
    limit: int = 20,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    runs = db.query(SyncRun).order_by(SyncRun.started_at.desc()).limit(limit).all()
    out = []
    for r in runs:
        out.append(SyncRunResponse(
            id=r.id,
            started_at=r.started_at.isoformat() if r.started_at else "",
            finished_at=r.finished_at.isoformat() if r.finished_at else None,
            trigger=r.trigger.value if r.trigger else "",
            status=r.status.value if r.status else "",
            email_sent=bool(r.email_sent),
            summary=json.loads(r.summary_json) if r.summary_json else None,
        ))
    return out
