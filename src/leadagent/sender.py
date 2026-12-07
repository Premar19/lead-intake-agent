"""Sends an approved reply. Uses SMTP when configured; otherwise writes the .eml to data/outbox/ (dry run)."""
from __future__ import annotations

import os
import secrets
import smtplib
from datetime import datetime
from email.message import EmailMessage
from email.utils import make_msgid

from .config import Settings, settings


def send_reply(to: str, subject: str, body: str, in_reply_to: str | None, cfg: Settings = settings) -> str:
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = cfg.from_address, to, subject
    msg["Message-ID"] = make_msgid(domain=cfg.from_address.split("@")[-1])
    if in_reply_to and not in_reply_to.startswith("sha1:"):
        msg["In-Reply-To"] = msg["References"] = in_reply_to
    msg.set_content(body)

    if cfg.smtp_host:
        with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=30) as s:
            s.starttls()
            if cfg.smtp_user:
                s.login(cfg.smtp_user, cfg.smtp_password)
            s.send_message(msg)
        return "smtp"
    # Short name: a Message-ID-based name overflowed Windows' 260-character path limit in a deep folder.
    # The \\?\ prefix lifts that limit in case the folder itself is very deep.
    folder = str(cfg.outbox_dir.resolve())
    if os.name == "nt" and not folder.startswith("\\\\?\\"):
        folder = "\\\\?\\" + folder
    os.makedirs(folder, exist_ok=True)
    name = f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(4)}.eml"
    with open(os.path.join(folder, name), "wb") as f:
        f.write(bytes(msg))
    return "outbox"
