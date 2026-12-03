from pydantic_settings import BaseSettings
from functools import lru_cache
from typing import List


class Settings(BaseSettings):
    # Database (SQLite por padrão para facilitar desenvolvimento)
    # Para PostgreSQL/Supabase: postgresql+psycopg2://user:pass@host:5432/dbname
    DATABASE_URL: str = "sqlite:///./gestao_contas.db"

    # Schema do PostgreSQL (ignorado para SQLite). Usado para isolar tabelas
    # quando o banco Supabase é compartilhado com outros projetos.
    DB_SCHEMA: str = ""  # vazio = usa schema default (public)

    # JWT
    SECRET_KEY: str = "sua-chave-secreta-aqui-mude-em-producao"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24  # 24 horas

    # App
    APP_NAME: str = "Gestão de Contas"
    DEBUG: bool = True

    # CORS — lista separada por vírgula (ex: "https://app.com,http://localhost:3000")
    CORS_ORIGINS: str = "http://localhost:3000,http://127.0.0.1:3000"

    # Upload
    MAX_UPLOAD_SIZE: int = 10 * 1024 * 1024  # 10MB
    UPLOAD_DIR: str = "/tmp/uploads"

    # Agente de carga (chat com Claude)
    ANTHROPIC_API_KEY: str = ""              # chave da API Anthropic
    AGENT_MODEL: str = "claude-opus-4-8"     # modelo do agente
    # Pasta onde ficam os extratos que o agente pode carregar (ambiente local)
    EXTRATOS_DIR: str = ""
    # Base URL do próprio backend para o agente chamar os endpoints internamente
    INTERNAL_BASE_URL: str = "http://127.0.0.1:8000"

    # --- Open Finance (Pluggy) ---
    # Credenciais da API (só no backend/Render, nunca no banco/frontend/repo).
    PLUGGY_CLIENT_ID: str = ""
    PLUGGY_CLIENT_SECRET: str = ""
    PLUGGY_BASE_URL: str = "https://api.pluggy.ai"

    # Segredo compartilhado p/ autenticar o cron (Render + GitHub Secrets).
    SYNC_TOKEN: str = ""

    # --- Notificação por e-mail (resumo da sincronização) ---
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USER: str = ""
    SMTP_PASS: str = ""
    SMTP_FROM: str = ""
    SYNC_EMAIL_TO: str = ""

    @property
    def cors_origins_list(self) -> List[str]:
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]

    class Config:
        env_file = ".env"


@lru_cache()
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
