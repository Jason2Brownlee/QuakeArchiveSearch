from flask import Flask, request, render_template, jsonify
import time
from urllib.parse import quote_plus
import ipaddress
import os
import secrets
import socket
from threading import BoundedSemaphore

from itsdangerous import URLSafeTimedSerializer, BadData
import urllib3
from urllib3.util import Timeout, parse_url

app = Flask(__name__)

import psycopg
from psycopg.rows import dict_row

DATABASE = 'dbname=quake_archive'

def get_db_connection():
    return psycopg.connect(DATABASE, row_factory=dict_row)

# Function to count the total number of file URLs in the database
def get_total_file_url_count():
    conn = get_db_connection()
    cursor = conn.cursor()
    # cursor.execute("SELECT COUNT(*) AS total FROM File_URL")
    cursor.execute("SELECT reltuples::bigint AS total FROM pg_class WHERE oid = 'file_url'::regclass;")
    result = cursor.fetchone()
    conn.close()
    return result['total']

# Route for the home page
@app.route('/', methods=['GET', 'POST'])
def index():
    results = []
    search_query = ""
    result_count = 0
    search_time = None
    total_file_urls = get_total_file_url_count()

    if request.method == 'POST':
        search_query = request.form.get('search_query', '').strip()

        if search_query:
            # Replace '*' with '%' for SQL LIKE queries
            sql_search_query = search_query.replace('*', '%')

            # Connect to the database
            conn = get_db_connection()
            cursor = conn.cursor()

            # Build the SQL query
            sql_query = "SELECT file_url FROM File_URL WHERE file_url ILIKE %s ORDER BY file_url ASC LIMIT 1000"
            params = ('%' + sql_search_query + '%',)

            # Execute the query
            start_time = time.time()
            cursor.execute(sql_query, params)
            results = cursor.fetchall()
            search_time = round(time.time() - start_time, 3)
            result_count = len(results)

            # Close the connection
            conn.close()

    return render_template('index.html', results=results, search_query=search_query, total_file_urls=total_file_urls, result_count=result_count, search_time=search_time)

# URL checks are separate from search requests. A signed token limits checks to
# URLs rendered by this app, without a database query for every check.
# Set URL_CHECK_SECRET to the same value in all workers in a multi-process setup.
url_check_signer = URLSafeTimedSerializer(
    os.environ.get('URL_CHECK_SECRET') or secrets.token_hex(32),
    salt='quake-url-check',
)
url_check_slots = BoundedSemaphore(10)


@app.template_global()
def url_check_token(url):
    return url_check_signer.dumps(url)


def public_http_target(url):
    """Resolve a public HTTP(S) destination; never connect to a private IP."""
    target = parse_url(url)
    if target.scheme not in ('http', 'https') or not target.host or target.auth is not None:
        raise ValueError('Unsupported URL')
    host = target.host.strip('[]')
    port = target.port if target.port is not None else (443 if target.scheme == 'https' else 80)
    if port not in (80, 443):
        raise ValueError('Unsupported port')

    addresses = []
    for family, _, _, _, address in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        ip = ipaddress.ip_address(address[0])
        if ip.is_global and not ip.is_multicast and not ip.is_reserved:
            addresses.append((family, str(ip)))
        else:
            raise ValueError('Non-public address')
    if not addresses:
        raise ValueError('No public address')
    # Prefer IPv4 where both families are available (many servers lack IPv6 egress).
    address = min(addresses, key=lambda item: item[0] != socket.AF_INET)[1]
    return target, host, port, address


def is_url_alive(url):
    """Check headers only; redirects are not followed or counted as live."""
    method = 'HEAD'
    deadline = time.monotonic() + 8
    try:
        while True:
            if time.monotonic() >= deadline:
                return False
            target, host, port, address = public_http_target(url)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False

            # Connect to the validated IP, not a second DNS lookup of the hostname.
            # Preserve the original Host header and HTTPS certificate/SNI hostname.
            if target.scheme == 'https':
                pool = urllib3.HTTPSConnectionPool(
                    address, port, server_hostname=host, assert_hostname=host,
                    cert_reqs='CERT_REQUIRED',
                )
            else:
                pool = urllib3.HTTPConnectionPool(address, port)
            host_header = target.host
            if target.port is not None:
                host_header += f':{target.port}'
            try:
                response = pool.urlopen(
                    method, target.request_uri,
                    headers={'Host': host_header, 'User-Agent': 'QuakeArchiveSearch/1.0'},
                    timeout=Timeout(total=min(3, remaining)),
                    retries=False, redirect=False, preload_content=False,
                )
                try:
                    status = response.status
                finally:
                    # Do not read the file body, even when falling back to GET.
                    response.close()
            finally:
                pool.close()

            if 200 <= status < 300:
                return True
            if method == 'HEAD' and status in (403, 405, 501):
                method = 'GET'
                continue
            return False
    except (OSError, ValueError, urllib3.exceptions.HTTPError):
        return False


@app.route('/check-url', methods=['POST'])
def check_url():
    if request.content_length is not None and request.content_length > 16384:
        return jsonify(alive=False), 413
    data = request.get_json(silent=True)
    token = data.get('token') if isinstance(data, dict) else None
    if not isinstance(token, str) or len(token) > 12000:
        return jsonify(alive=False), 400
    try:
        url = url_check_signer.loads(token, max_age=86400)
    except BadData:
        return jsonify(alive=False), 400
    if not isinstance(url, str):
        return jsonify(alive=False), 400
    # Never let URL checks consume an unlimited number of server threads.
    if not url_check_slots.acquire(blocking=False):
        return jsonify(alive=False), 503
    try:
        return jsonify(alive=is_url_alive(url))
    finally:
        url_check_slots.release()


# Run the Flask app
if __name__ == '__main__':
    app.run(debug=False, threaded=True)


