"""Verify that IMAP BODY search finds text inside a PDF attachment."""

import imaplib
import os
import subprocess
from email.message import EmailMessage
from pathlib import Path


HERE = Path(__file__).parent
BASE = ["docker", "compose", "-f", str(HERE / "docker-compose.yml")]
COMPOSE = [*BASE, "-f", str(HERE / "docker-compose.fts-attachments.yml")]
RECREATE_IMAP = ["up", "--wait", "--wait-timeout", "120", "--no-deps", "--force-recreate", "imap"]
USER = "user@mailu.io"
KEYWORD = "mailupdfkeyword"
TIKA_IMAGES = ("apache/tika:3.3.3.1-full", "apache/tika:4.3.0-1-full")


def check_attachment_search(env, mailbox):
    # Some Tika versions accept both paths from Dovecot, so search alone cannot detect a regression.
    url = subprocess.check_output(
        [*COMPOSE, "exec", "-T", "imap", "doveconf", "-h", "fts_decoder_tika_url"],
        env=env, text=True, timeout=30,
    ).strip()
    assert url == "http://tika:9998/tika", url

    message = EmailMessage()
    message["From"] = USER
    message["To"] = USER
    message["Subject"] = "Attachment search test"
    message.set_content("The searchable text is in the attachment.")
    pdf = (HERE / "fixtures" / "attachment-search.pdf").read_bytes()
    # Keep the keyword in the PDF's compressed content stream so raw MIME search cannot find it.
    assert KEYWORD.encode() not in pdf
    message.add_attachment(pdf, maintype="application", subtype="pdf", filename="document.pdf")

    with imaplib.IMAP4_SSL("localhost", timeout=30) as imap:
        imap.login(USER, "password")
        status, response = imap.create(mailbox)
        assert status == "OK", response
        status, response = imap.append(mailbox, None, None, message.as_bytes())
        assert status == "OK", response

        # Index explicitly so the assertion does not depend on the background indexer.
        subprocess.run(
            [*COMPOSE, "exec", "-T", "imap", "doveadm", "index", "-u", USER, mailbox],
            env=env, check=True, timeout=60,
        )

        status, response = imap.select(mailbox, readonly=True)
        assert status == "OK", response
        status, expected = imap.uid("SEARCH", None, "ALL")
        assert status == "OK" and len(expected[0].split()) == 1, expected
        status, found = imap.uid("SEARCH", None, "BODY", KEYWORD)
        assert status == "OK" and found == expected, f"Expected UID {expected}, got {status} {found}"


def main():
    for version, image in enumerate(TIKA_IMAGES, start=1):
        print(f"Testing attachment search with {image}", flush=True)
        env = os.environ | {"MAILU_TEST_TIKA_IMAGE": image}
        try:
            subprocess.run(
                [*COMPOSE, "up", "--wait", "--wait-timeout", "120", "tika"],
                env=env, check=True,
            )
            try:
                subprocess.run([*COMPOSE, *RECREATE_IMAP], env=env, check=True)
                check_attachment_search(env, f"attachment-search-{version}")
            finally:
                subprocess.run([*BASE, *RECREATE_IMAP], check=True)
        except Exception:
            subprocess.run([*COMPOSE, "logs", "--tail", "30", "tika"], env=env)
            raise
        finally:
            subprocess.run([*COMPOSE, "rm", "--stop", "--force", "tika"], env=env)


if __name__ == "__main__":
    main()
