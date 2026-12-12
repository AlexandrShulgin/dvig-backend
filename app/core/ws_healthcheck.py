from os import urandom
from ssl import create_default_context
from sys import stderr
from base64 import b64encode
from socket import socket, create_connection
from hashlib import sha1
from argparse import ArgumentParser


GUID: str = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'


def _read_http_headers(sock: socket) -> bytes:
    data = b''
    while b'\r\n\r\n' not in data:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    return data


def _parse_status_and_headers(raw: bytes) -> tuple[str, dict[str, str]]:
    header_text = raw.decode('latin-1')
    lines = header_text.split('\r\n')
    status_line = lines[0] if lines else ''
    headers: dict[str, str] = {}

    for line in lines[1:]:
        if not line or ':' not in line:
            continue
        name, value = line.split(':', 1)
        headers[name.strip().lower()] = value.strip()

    return status_line, headers


def _send_text_frame(sock: socket, message: str) -> None:
    payload = message.encode('utf-8')
    length = len(payload)
    if length >= 126:
        raise ValueError('healthcheck payload is too large')

    mask_key = urandom(4)
    masked_payload = bytes(byte ^ mask_key[i % 4] for i, byte in enumerate(payload))

    frame = bytearray()
    frame.append(0x81)  # FIN + text frame
    frame.append(0x80 | length)  # MASK + payload length
    frame.extend(mask_key)
    frame.extend(masked_payload)

    sock.sendall(frame)


def _recv_exact(sock: socket, count: int) -> bytes:
    data = b''
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise ConnectionError('socket closed while reading frame')
        data += chunk
    return data


def _recv_text_frame(sock: socket) -> str:
    first_two = _recv_exact(sock, 2)
    first, second = first_two[0], first_two[1]

    opcode = first & 0x0F
    masked = bool(second & 0x80)
    length = second & 0x7F

    if length == 126:
        length = int.from_bytes(_recv_exact(sock, 2), 'big')
    elif length == 127:
        length = int.from_bytes(_recv_exact(sock, 8), 'big')

    mask_key = _recv_exact(sock, 4) if masked else b''
    payload = _recv_exact(sock, length) if length else b''

    if masked:
        payload = bytes(byte ^ mask_key[i % 4] for i, byte in enumerate(payload))

    if opcode == 0x9:  # ping
        return ''
    if opcode == 0x8:  # close
        raise ConnectionError('websocket closed by peer')
    if opcode != 0x1:  # text
        raise ConnectionError(f'unexpected websocket opcode: {opcode}')

    return payload.decode('utf-8')


def run_check(host: str, port: int, path: str, timeout: float, use_tls: bool, expected_reply: str) -> int:
    ws_key = b64encode(urandom(16)).decode('ascii')
    expected_accept = b64encode(
        sha1(f'{ws_key}{GUID}'.encode('ascii')).digest()  # nosec
    ).decode('ascii')
    origin_scheme = 'https' if use_tls else 'http'

    with create_connection(address=(host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)

        conn: socket = sock
        if use_tls:
            context = create_default_context()
            conn = context.wrap_socket(sock, server_hostname=host)

        request = (
            f'GET {path} HTTP/1.1\r\n'
            f'Host: {host}:{port}\r\n'
            f'Origin: {origin_scheme}://{host}:{port}\r\n'
            'Upgrade: websocket\r\n'
            'Connection: Upgrade\r\n'
            f'Sec-WebSocket-Key: {ws_key}\r\n'
            'Sec-WebSocket-Version: 13\r\n'
            '\r\n'
        ).encode('ascii')
        conn.sendall(request)

        response_headers = _read_http_headers(conn)
        status_line, headers = _parse_status_and_headers(response_headers)

        if '101' not in status_line:
            raise ConnectionError(f'websocket upgrade failed: {status_line}')

        if headers.get('sec-websocket-accept') != expected_accept:
            raise ConnectionError('invalid sec-websocket-accept header')

        _send_text_frame(conn, 'ping')

        for _ in range(3):
            message = _recv_text_frame(conn)
            if not message:
                continue
            if message == expected_reply:
                return 0
            raise ConnectionError(f'unexpected websocket reply: {message!r}')

        raise ConnectionError('no websocket reply received')


def main() -> int:
    parser = ArgumentParser(description='WebSocket healthcheck (handshake + ping/pong).')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8001)
    parser.add_argument('--path', default='/ws/health/')
    parser.add_argument('--timeout', type=float, default=5.0)
    parser.add_argument('--tls', action='store_true')
    parser.add_argument('--expect', default='pong')
    args = parser.parse_args()

    try:
        return run_check(
            host=args.host,
            port=args.port,
            path=args.path,
            timeout=args.timeout,
            use_tls=args.tls,
            expected_reply=args.expect,
        )
    except Exception as exc:
        stderr.write(f'websocket healthcheck failed: {exc}')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
