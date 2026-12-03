"""
Envio de e-mail (SMTP) para o resumo da sincronização Open Finance.

Usa smtplib puro (sem dependência nova). Config via env var (SMTP_*). Pensado p/
Gmail App Password (smtp.gmail.com:587, STARTTLS), mas funciona com qualquer SMTP.
"""
from __future__ import annotations

import logging
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Optional

from app.config import settings

logger = logging.getLogger("email")


class EmailService:
    def __init__(self):
        self.host = settings.SMTP_HOST
        self.port = settings.SMTP_PORT
        self.user = settings.SMTP_USER
        self.password = settings.SMTP_PASS
        self.sender = settings.SMTP_FROM or settings.SMTP_USER
        self.default_to = settings.SYNC_EMAIL_TO

    def is_configured(self) -> bool:
        return bool(self.host and self.user and self.password and (self.default_to or self.sender))

    def send(self, subject: str, html_body: str, text_body: str = "", to: Optional[str] = None) -> bool:
        """Envia um e-mail. Retorna True se enviou, False se não configurado/erro.
        Nunca levanta — falha de e-mail não deve derrubar a sincronização."""
        to_addr = to or self.default_to or self.sender
        if not self.is_configured():
            logger.warning("EmailService não configurado (SMTP_*). E-mail não enviado: %s", subject)
            return False
        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = self.sender
            msg["To"] = to_addr
            if text_body:
                msg.attach(MIMEText(text_body, "plain", "utf-8"))
            msg.attach(MIMEText(html_body, "html", "utf-8"))

            with smtplib.SMTP(self.host, self.port, timeout=30) as server:
                server.starttls()
                server.login(self.user, self.password)
                server.sendmail(self.sender, [to_addr], msg.as_string())
            logger.info("E-mail enviado p/ %s: %s", to_addr, subject)
            return True
        except Exception as e:
            logger.error("Falha ao enviar e-mail '%s': %s", subject, e)
            return False
