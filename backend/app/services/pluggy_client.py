"""
Cliente REST do Pluggy (Open Finance).

Responsável só pelo transporte: autentica (clientId/secret -> apiKey 2h) e expõe
wrappers finos para os endpoints usados pela sincronização. Nenhuma regra de
negócio aqui — a normalização/dedup/ingestão fica nos adaptadores e no SyncService.

Credenciais vêm de env var (settings.PLUGGY_CLIENT_ID/SECRET), nunca do banco.

Docs: https://docs.pluggy.ai/
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, date
from typing import Any, Dict, List, Optional

import httpx

from app.config import settings

logger = logging.getLogger("pluggy")


class PluggyError(Exception):
    """Erro de comunicação/autenticação com o Pluggy."""


class PluggyClient:
    """Cliente assíncrono do Pluggy. Reaproveita a apiKey enquanto válida (2h)."""

    def __init__(
        self,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: float = 60.0,
    ):
        self.client_id = client_id or settings.PLUGGY_CLIENT_ID
        self.client_secret = client_secret or settings.PLUGGY_CLIENT_SECRET
        self.base_url = (base_url or settings.PLUGGY_BASE_URL).rstrip("/")
        self.timeout = timeout
        self._api_key: Optional[str] = None
        self._api_key_expires_at: Optional[datetime] = None

    # ------------------------------------------------------------------ auth
    def _is_configured(self) -> bool:
        return bool(self.client_id and self.client_secret)

    async def authenticate(self, force: bool = False) -> str:
        """Garante uma apiKey válida e a retorna. Cacheia por ~2h (renova aos 110min)."""
        if not self._is_configured():
            raise PluggyError(
                "Pluggy não configurado: defina PLUGGY_CLIENT_ID e PLUGGY_CLIENT_SECRET."
            )
        now = datetime.utcnow()
        if (
            not force
            and self._api_key
            and self._api_key_expires_at
            and now < self._api_key_expires_at
        ):
            return self._api_key

        url = f"{self.base_url}/auth"
        payload = {"clientId": self.client_id, "clientSecret": self.client_secret}
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(url, json=payload)
        if resp.status_code != 200:
            raise PluggyError(f"Auth falhou ({resp.status_code}): {resp.text[:300]}")
        data = resp.json()
        api_key = data.get("apiKey")
        if not api_key:
            raise PluggyError(f"Auth sem apiKey na resposta: {data}")
        self._api_key = api_key
        # apiKey vale 2h; renova com folga aos 110min
        self._api_key_expires_at = now + timedelta(minutes=110)
        return api_key

    async def _headers(self) -> Dict[str, str]:
        api_key = await self.authenticate()
        return {"X-API-KEY": api_key, "Content-Type": "application/json"}

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
    ) -> Any:
        url = f"{self.base_url}{path}"
        headers = await self._headers()
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.request(method, url, headers=headers, params=params, json=json_body)
        # apiKey pode expirar antes dos 110min em casos raros -> 1 retry com refresh
        if resp.status_code in (401, 403):
            logger.info("Pluggy %s %s -> %s; renovando apiKey e repetindo", method, path, resp.status_code)
            await self.authenticate(force=True)
            headers = await self._headers()
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.request(method, url, headers=headers, params=params, json=json_body)
        if resp.status_code >= 400:
            raise PluggyError(f"{method} {path} falhou ({resp.status_code}): {resp.text[:300]}")
        if not resp.content:
            return None
        return resp.json()

    # -------------------------------------------------------------- connectors
    async def list_connectors(self, sandbox: Optional[bool] = None, name: Optional[str] = None) -> List[Dict[str, Any]]:
        """Lista instituições suportadas. Útil p/ teste de conectividade (Fase 1)."""
        params: Dict[str, Any] = {}
        if sandbox is not None:
            params["sandbox"] = str(sandbox).lower()
        if name:
            params["name"] = name
        data = await self._request("GET", "/connectors", params=params or None)
        if isinstance(data, dict):
            return data.get("results", [])
        return data or []

    # ------------------------------------------------------------------- items
    async def get_item(self, item_id: str) -> Dict[str, Any]:
        """Status/ciclo de vida de um item (UPDATING/UPDATED/LOGIN_ERROR...)."""
        return await self._request("GET", f"/items/{item_id}")

    async def refresh_item(self, item_id: str) -> Dict[str, Any]:
        """Força atualização do item (PATCH). Retorna o item em UPDATING."""
        return await self._request("PATCH", f"/items/{item_id}")

    async def create_item(self, connector_id: int, parameters: Dict[str, Any]) -> Dict[str, Any]:
        """Cria um item programaticamente. Em produção o consentimento é via widget;
        este caminho serve ao SANDBOX (connector 2 'Pluggy Bank', user-ok/password-ok)."""
        body = {"connectorId": connector_id, "parameters": parameters}
        return await self._request("POST", "/items", json_body=body)

    async def delete_item(self, item_id: str) -> None:
        """Remove um item (ex.: limpar item de teste do sandbox)."""
        await self._request("DELETE", f"/items/{item_id}")

    # ---------------------------------------------------------------- accounts
    async def list_accounts(self, item_id: str) -> List[Dict[str, Any]]:
        data = await self._request("GET", "/accounts", params={"itemId": item_id})
        if isinstance(data, dict):
            return data.get("results", [])
        return data or []

    # ------------------------------------------------------------ transactions
    async def list_transactions(
        self,
        account_id: str,
        *,
        max_pages: int = 200,
    ) -> List[Dict[str, Any]]:
        """Retorna TODAS as transações da conta, via GET /v2/transactions com paginação
        por cursor. A resposta traz {results, next}; `next` é o cursor da próxima página
        (URL absoluta, caminho relativo ou token) ou null no fim.

        Nota: o /v2/transactions NÃO aceita filtros de data (`from`/`to` → 400). A janela
        incremental é resolvida pelo dedup na ingestão (hash+fuzzy+pluggy_transaction_id),
        não por filtro de data na origem. O endpoint legado /transactions foi removido (410)."""
        results: List[Dict[str, Any]] = []
        path = "/v2/transactions"
        params: Optional[Dict[str, Any]] = {"accountId": account_id}

        for _ in range(max_pages):
            data = await self._request("GET", path, params=params)
            if not isinstance(data, dict):
                break
            results.extend(data.get("results", []))
            nxt = data.get("next")
            if not nxt or not isinstance(nxt, str):
                break
            # `next` é uma query string (ex.: "?accountId=...&after=<cursor>"); também
            # toleramos URL absoluta ou caminho relativo, por robustez.
            params = None
            if nxt.startswith("http"):
                path = nxt[len(self.base_url):] if nxt.startswith(self.base_url) else nxt
            elif nxt.startswith("?"):
                path = "/v2/transactions" + nxt
            elif nxt.startswith("/"):
                path = nxt
            else:
                # fallback: trata como query string sem o '?'
                path = "/v2/transactions?" + nxt
        return results

    # ------------------------------------------------------------ investments
    async def list_investments(self, item_id: str) -> List[Dict[str, Any]]:
        data = await self._request("GET", "/investments", params={"itemId": item_id})
        if isinstance(data, dict):
            return data.get("results", [])
        return data or []

    # --------------------------------------------------------- connect token
    async def create_connect_token(
        self,
        item_id: Optional[str] = None,
        client_user_id: Optional[str] = None,
        options: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Gera connectToken p/ o widget Pluggy Connect (consentimento inicial
        ou reautenticação de um item existente).

        - item_id: reautenticar/atualizar um item já conectado.
        - client_user_id: opcional, p/ o Pluggy rastrear o usuário final.
        - options: campos extras aceitos pelo Pluggy (webhookUrl, avoidDuplicates...).
        """
        body: Dict[str, Any] = dict(options or {})
        if item_id:
            body["itemId"] = item_id
        if client_user_id:
            body["clientUserId"] = client_user_id
        data = await self._request("POST", "/connect_token", json_body=body or None)
        token = (data or {}).get("accessToken") or (data or {}).get("connectToken")
        if not token:
            raise PluggyError(f"connect_token sem token na resposta: {data}")
        return token
