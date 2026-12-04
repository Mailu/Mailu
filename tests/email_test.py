import smtplib
import time
import sys
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import ntpath
from email.mime.base import MIMEBase
from email import encoders
from mail_utils import clear_inbox, connect_imap, wait_for_message

unauthenticated = sys.argv[1] == "--unauthenticated"
arguments = sys.argv[2:] if unauthenticated else sys.argv[1:]
sender = "sender@example.org" if unauthenticated else "admin@mailu.io"
msg = MIMEMultipart()
msg['From'] = sender
msg['To'] = "user@mailu.io"
msg['Subject'] = "File Test"
msg.attach(MIMEText(arguments[0], 'plain'))

if len(arguments) == 2:
    part = MIMEBase('application', 'octet-stream')
    part.set_payload((open(arguments[1], "rb")).read())
    encoders.encode_base64(part)
    part.add_header('Content-Disposition', "attachment; filename=%s" % ntpath.basename(sys.argv[2]))
    msg.attach(part)

for i in range(5):
    try:
        smtp_server = smtplib.SMTP('localhost', 25 if unauthenticated else 587)
        smtp_server.set_debuglevel(1)
        if not unauthenticated:
            smtp_server.ehlo()
            smtp_server.starttls()
            smtp_server.ehlo()
            smtp_server.login("admin@mailu.io", "password")

        smtp_server.sendmail(sender, "user@mailu.io", msg.as_string())
        smtp_server.quit()
    except smtplib.SMTPRecipientsRefused:
            sys.exit(25)
    except smtplib.SMTPDataError as e:
        if e.smtp_code == 451:
            print(f"Not ready attempt {i}")
            time.sleep(1)
            continue
        if e.smtp_code >= 500 and e.smtp_code <600:
            sys.exit(25)
        sys.exit(2525)
    except:
        sys.exit(2525)
    break

try:
    imap_server = connect_imap('user@mailu.io', 'password')
except Exception as error:
    print("Failed with:", error)
    sys.exit(110)

if wait_for_message(imap_server, arguments[0]):
    print("Success sending and receiving email!")
else:
    print("Failed receiving email with message %s" % sys.argv[1])
    sys.exit(99)

clear_inbox(imap_server)
