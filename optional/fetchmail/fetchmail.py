#!/usr/bin/env python3

import binascii
import time
import os
import ipaddress
import ssl
import socket
from pathlib import Path
from pwd import getpwnam
import tempfile
import shlex
import subprocess
import requests
from socrate import system, supervisor
import sys
import traceback


FETCHMAIL = """
fetchmail -N \
    --idfile /data/fetchids --uidl \
    --sslcertck --sslcertpath /etc/ssl/certs \
    {} -f {}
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


def resolve_fetch_hosts(host):
    networks = [
        ipaddress.ip_network(subnet)
        for subnet in (os.environ.get("SUBNET"), os.environ.get("SUBNET6"))
        if subnet
    ]
    try:
        results = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror as error:
        raise ValueError(f"Unable to verify fetch host {host}: {error}") from error

    addresses = []
    for result in results:
        address = ipaddress.ip_address(result[4][0].split("%", 1)[0])
        if address.version == 6 and address.ipv4_mapped:
            address = address.ipv4_mapped
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise ValueError(f"Unable to verify fetch host {host}")

    for address in addresses:
        if any(
            address.version == network.version and address in network
            for network in networks
        ):
            raise ValueError(f"Refusing to fetch from the Mailu subnet: {host}")
    return addresses


def _read_mail_banner(host, address, port, tls):
    connection = socket.create_connection((address, port), timeout=5)
    if tls:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        connection = context.wrap_socket(connection, server_hostname=host)
    with connection:
        return connection.makefile("rb").readline(4096).decode("utf8", errors="replace")


def reject_local_server(host, port, protocol, tls):
    hostnames = [
        hostname.strip().rstrip('.')
        for hostname in os.environ.get("HOSTNAMES", "").split(",")
        if hostname.strip()
    ]
    if not hostnames:
        raise ValueError("Unable to verify the local Mailu hostname")
    own_banner = f"Mailu {hostnames[0]}.".casefold()
    expected_greetings = ("* OK", "* PREAUTH") if protocol == "imap" else ("+OK",)
    errors = []

    for address in resolve_fetch_hosts(host):
        try:
            try:
                banner = _read_mail_banner(host, str(address), port, tls)
            except (OSError, ssl.SSLError):
                if not tls:
                    raise
                banner = _read_mail_banner(host, str(address), port, False)
        except OSError as error:
            errors.append(str(error))
            continue

        if own_banner in banner.casefold():
            raise ValueError(f"Refusing to fetch from this Mailu server: {host}")
        if banner.startswith(expected_greetings):
            return str(address)
        errors.append("unrecognized mail server greeting")

    detail = errors[-1] if errors else "no address responded"
    raise ValueError(f"Unable to verify fetch host {host}: {detail}")


def fetchmail(fetchmailrc, invisible):
    with tempfile.NamedTemporaryFile() as handler:
        handler.write(fetchmailrc.encode("utf8"))
        handler.flush()
        invisible_flag = "--invisible " if invisible else ""
        command = FETCHMAIL.format(invisible_flag, shlex.quote(handler.name))
        output = subprocess.check_output(command, shell=True)
        return output


def run(debug):
    try:
        fetches = requests.get(f"http://{os.environ['ADMIN_ADDRESS']}:8080/internal/fetch").json()
        for fetch in fetches:
            try:
                via = reject_local_server(
                    fetch["host"], fetch["port"], fetch["protocol"], fetch["tls"],
                )
                options = "options antispam 501, 504, 550, 553, 554"
                if "FETCHMAIL_OPTIONS" in os.environ:
                    options += f'{os.environ["FETCHMAIL_OPTIONS"]}'
                options += " ssl" if fetch["tls"] else " sslproto ''"
                if fetch["tls"]:
                    options += f' sslcommonname "{escape_rc_string(fetch["host"])}"'
                options += " keep" if fetch["keep"] else " fetchall"
                folders = f"folders {",".join(f'"{imaputf7encode(item).replace('"',r"\34")}"' for item in fetch["folders"]) or '"INBOX"'}"
                fetchmailrc = RC_LINE.format(
                    user_email=escape_rc_string(fetch["user_email"]),
                    protocol=fetch["protocol"],
                    host=escape_rc_string(fetch["host"]),
                    via=escape_rc_string(via),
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
                print(fetchmail(fetchmailrc, fetch["invisible"]))
                error_message = ""
            except ValueError as error:
                error_message = str(error)
                print(error_message)
            except subprocess.CalledProcessError as error:
                error_message = error.output.decode("utf8")
                # No mail is not an error
                if not error_message.startswith("fetchmail: No mail"):
                    print(error_message)
            except Exception as error:
                error_message = f"{type(error).__name__}: {error}"
                traceback.print_exc()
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
    supervisor.clean_environment()
    while True:
        delay = int(os.environ.get('FETCHMAIL_DELAY', 60))
        print("Sleeping for {} seconds".format(delay))
        time.sleep(delay)

        if not config.get('FETCHMAIL_ENABLED', True):
            print("Fetchmail disabled, skipping...")
            continue

        run(config.get('DEBUG', False))
        sys.stdout.flush()
