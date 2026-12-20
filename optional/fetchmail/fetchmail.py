#!/usr/bin/env python3

import binascii
import time
import os
import ipaddress
import socket
import ssl
from pathlib import Path
from pwd import getpwnam
import tempfile
import shlex
import subprocess
import requests
from socrate import system
import sys
import traceback


FETCHMAIL = """
fetchmail -N \
    --idfile /data/fetchids --uidl \
    --pidfile /dev/shm/fetchmail.pid \
    --sslcertck --sslcertpath /etc/ssl/certs \
    -f {}
"""


RC_LINE = """
poll "{host}" via "{via}" proto {protocol} port {port}
    user "{username}" password "{password}"
    is "{user_email}"
    smtphost "{smtphost}"
    {folders}
    {options}
    {lmtp}
"""

def imaputf7encode(s):
    """Encode a string into RFC2060 aka IMAP UTF7"""
    out = ''
    enc = ''
    for c in s.replace('&','&-') + 'X':
        if '\x20' <= c <= '\x7f':
            if enc:
                out += f'&{binascii.b2a_base64(enc.encode("utf-16-be")).rstrip(b"\n=").replace(b"/", b",").decode("ascii")}-'
                enc = ''
            out += c
        else:
            enc += c
    return out[:-1]

def escape_rc_string(arg):
    return "".join("\\x%2x" % ord(char) for char in arg)


def reject_local_server(host, port, protocol, tls):
    networks = [
        ipaddress.ip_network(subnet, strict=False)
        for subnet in (os.environ.get("SUBNET"), os.environ.get("SUBNET6"))
        if subnet
    ]
    hostname = os.environ.get("HOSTNAMES", "").split(",")[0].strip().rstrip(".")
    if not hostname:
        raise ValueError("Unable to verify the local Mailu hostname")
    try:
        results = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as error:
        raise ValueError(f"Unable to verify fetch host {host}: {error}") from error

    greetings = ("* OK", "* PREAUTH") if protocol == "imap" else ("+OK",)
    errors = []
    for result in results:
        address = ipaddress.ip_address(result[4][0].split("%", 1)[0])
        if address.version == 6 and address.ipv4_mapped:
            address = address.ipv4_mapped
        if any(
            address.version == network.version and address in network
            for network in networks
        ):
            raise ValueError(f"Refusing to fetch from the Mailu subnet: {host}")
        try:
            connection = socket.create_connection((str(address), port), timeout=5)
            if tls:
                connection = ssl.create_default_context().wrap_socket(
                    connection, server_hostname=host)
            with connection:
                banner = connection.makefile("rb").readline(4096).decode(
                    "utf8", errors="replace")
        except (OSError, ssl.SSLError) as error:
            errors.append(str(error))
            continue
        if f"Mailu {hostname}.".casefold() in banner.casefold():
            raise ValueError(f"Refusing to fetch from this Mailu server: {host}")
        if banner.startswith(greetings):
            return str(address)
        errors.append("unrecognized mail server greeting")
    detail = errors[-1] if errors else "no address responded"
    raise ValueError(f"Unable to verify fetch host {host}: {detail}")


def fetchmail(fetchmailrc):
    with tempfile.NamedTemporaryFile() as handler:
        handler.write(fetchmailrc.encode("utf8"))
        handler.flush()
        command = FETCHMAIL.format(shlex.quote(handler.name))
        output = subprocess.check_output(command, shell=True)
        return output


def run(debug):
    try:
        fetches = requests.get(f"http://{os.environ['ADMIN_ADDRESS']}:8080/internal/fetch").json()
        for fetch in fetches:
            error_message = ""
            try:
                via = reject_local_server(
                    fetch["host"], fetch["port"], fetch["protocol"], fetch["tls"])
                options = "options antispam 501, 504, 550, 553, 554"
                options += " ssl" if fetch["tls"] else ""
                if fetch["tls"]:
                    options += f' sslcommonname "{escape_rc_string(fetch["host"])}"'
                options += " keep" if fetch["keep"] else " fetchall"
                folders = f"folders {",".join(f'"{imaputf7encode(item).replace('"',r"\34")}"' for item in fetch["folders"]) or '"INBOX"'}"
                fetchmailrc = RC_LINE.format(
                    user_email=escape_rc_string(fetch["user_email"]),
                    protocol=fetch["protocol"],
                    host=escape_rc_string(fetch["host"]),
                    via=via,
                    port=fetch["port"],
                    smtphost=f'{os.environ["HOSTNAMES"].split(",")[0]}' if fetch['scan'] and os.environ.get('PROXY_PROTOCOL_25', False) else f'{os.environ["FRONT_ADDRESS"]}' if fetch['scan'] else f'{os.environ["FRONT_ADDRESS"]}/2525',
                    username=escape_rc_string(fetch["username"]),
                    password=escape_rc_string(fetch["password"]),
                    options=options,
                    folders='' if fetch['protocol'] == 'pop3' else folders,
                    lmtp='' if fetch['scan'] else 'lmtp',
                )
                if debug:
                    print(fetchmailrc)
                print(fetchmail(fetchmailrc))
                error_message = ""
            except ValueError as error:
                error_message = str(error)
                print(error_message)
            except subprocess.CalledProcessError as error:
                error_message = error.output.decode("utf8")
                # No mail is not an error
                if not error_message.startswith("fetchmail: No mail"):
                    print(error_message)
                user_info = "for %s at %s" % (fetch["user_email"], fetch["host"])
                # Number of messages seen is not a error as well
                if ("messages" in error_message and
                        "(seen " in error_message and
                        user_info in error_message):
                    print(error_message)
            finally:
                requests.post("http://{}:8080/internal/fetch/{}".format(os.environ['ADMIN_ADDRESS'],fetch['id']),
                    json=error_message.split('\n')[0]
                )
    except Exception:
        traceback.print_exc()


if __name__ == "__main__":
    id_fetchmail = getpwnam('fetchmail')
    Path('/data/fetchids').touch()
    os.chown("/data/fetchids", id_fetchmail.pw_uid, id_fetchmail.pw_gid)
    os.chown("/data/", id_fetchmail.pw_uid, id_fetchmail.pw_gid)
    os.chmod("/data/fetchids", 0o700)
    system.drop_privs_to('fetchmail')
    config = system.set_env()
    while True:
        delay = int(os.environ.get('FETCHMAIL_DELAY', 60))
        print("Sleeping for {} seconds".format(delay))
        time.sleep(delay)

        if not config.get('FETCHMAIL_ENABLED', True):
            print("Fetchmail disabled, skipping...")
            continue

        run(config.get('DEBUG', False))
        sys.stdout.flush()
