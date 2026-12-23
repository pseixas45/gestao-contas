# Re-exports de conveniência. Ficam OPCIONAIS (try/except ImportError) para o
# servidor MCP (serviço separado), que importa só app.services.investment_analysis
# (sqlalchemy) sem ter fastapi/pandas no ambiente. No app principal, com todas as
# dependências, os re-exports funcionam normalmente — comportamento inalterado.
try:
    from app.services.categorization_service import CategorizationService
    from app.services.import_service import ImportService
    __all__ = ["CategorizationService", "ImportService"]
except ImportError:
    __all__ = []
