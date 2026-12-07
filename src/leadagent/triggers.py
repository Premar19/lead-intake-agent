"""Inbound email triggers.

- IMAP: polls UNSEEN messages in a mailbox (Gmail/Outlook/any IMAP; use an app password).
- Folder: picks up .eml files dropped in data/inbox/ (demo, tests, or a mail rule that saves .eml).
Both yield InboundEmail objects; the pipeline de-duplicates on Message-ID, so re-runs are safe.
"""
from __future__ import annotations

import email
import email.policy
import hashlib
import imaplib
from email.message import EmailMessage
from pathlib import Path
from typing import Iterator

from .config import Settings, settings
from .pipeline import InboundEmail


def parse_message(raw: bytes) -> InboundEmail:
    msg: EmailMessage = email.message_from_bytes(raw, policy=email.policy.default)  # type: ignore[assignment]
    part = msg.get_body(preferencelist=("plain", "html"))
    body = part.get_content() if part else ""
    if part is not None and part.get_content_type() == "text/html":
        import re
        body = re.sub(r"<[^>]+>", " ", body)
    mid = (msg.get("Message-ID") or "").strip() or "sha1:" + hashlib.sha1(raw).hexdigest()
    return InboundEmail(message_id=mid, sender=str(msg.get("From", "")), subject=str(msg.get("Subject", "")),
                        body=body.strip(), received_at=str(msg.get("Date", "")) or None)


def folder_messages(folder: Path | None = None) -> Iterator[tuple[Path, InboundEmail]]:
    folder = folder or settings.inbox_dir
    folder.mkdir(parents=True, exist_ok=True)
    for p in sorted(folder.glob("*.eml")):
        yield p, parse_message(p.read_bytes())


def imap_messages(cfg: Settings = settings, mailbox: str = "INBOX") -> Iterator[InboundEmail]:
    if not (cfg.imap_host and cfg.imap_user and cfg.imap_password):
        return
    with imaplib.IMAP4_SSL(cfg.imap_host) as m:
        m.login(cfg.imap_user, cfg.imap_password)
        m.select(mailbox)
        _, data = m.search(None, "UNSEEN")
        for num in data[0].split():
            _, parts = m.fetch(num, "(BODY.PEEK[])")  # PEEK: only mark seen after we've processed it
            raw = parts[0][1]
            yield parse_message(raw)
            m.store(num, "+FLAGS", "\\Seen")


def build_eml(sender: str, subject: str, body: str, message_id: str, to: str = "partnerships@example.com") -> bytes:
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"], msg["Message-ID"] = sender, to, subject, message_id
    msg.set_content(body)
    return bytes(msg)
