import os
import sys
import argparse
import platform

from pathlib import Path


DEFAULT_SUBDOMAINS = [
    'traefik',
    'grafana',
    'pgadmin',
    'prometheus',
    'loki',
    'flower',
    'cadvisor',
    'node',
    'cdn',
    's3',
    's3p',
    'minio',
    'opensearch',
    'postgres-exporter',
    'opensearch-exporter',
]
BEGIN_MARKER = '# BEGIN DVIG LOCAL DOMAINS\n'
END_MARKER = '# END DVIG LOCAL DOMAINS\n'


def get_hosts_path() -> Path:
    system = platform.system()
    if system == 'Windows':
        return Path('C:/Windows/System32/drivers/etc/hosts')
    if system in {'Linux', 'Darwin'}:
        return Path('/etc/hosts')
    raise RuntimeError(f'Unsupported OS: {system}')


def ensure_admin_rights() -> None:
    if platform.system() == 'Windows':
        import ctypes

        if not ctypes.windll.shell32.IsUserAnAdmin():
            raise SystemExit('Run setup_hosts.py from an elevated terminal.')
    elif os.geteuid() != 0:
        raise SystemExit('Run setup_hosts.py with sudo.')


def build_entries(ip: str, domain: str, subdomains: list[str]) -> list[str]:
    hosts = [domain, *[f'{sub}.{domain}' for sub in subdomains]]
    return [f'{ip} {host}\n' for host in hosts]


def update_hosts(hosts_path: Path, block: list[str], remove: bool) -> None:
    content = hosts_path.read_text(encoding='utf-8') if hosts_path.exists() else ''

    if BEGIN_MARKER in content and END_MARKER in content:
        start = content.index(BEGIN_MARKER)
        end = content.index(END_MARKER) + len(END_MARKER)
        content = content[:start] + content[end:]

    if not remove:
        if content and not content.endswith('\n'):
            content += '\n'
        content += BEGIN_MARKER
        content += ''.join(block)
        content += END_MARKER

    hosts_path.write_text(content, encoding='utf-8')


def main() -> None:
    parser = argparse.ArgumentParser(description='Configure local host entries for DVIG subdomains.')
    parser.add_argument('--domain', default=os.getenv('BASE_DOMAIN', 'dvig.test'))
    parser.add_argument('--ip', default='127.0.0.1')
    parser.add_argument('--remove', action='store_true')
    parser.add_argument('--subdomain', action='append', dest='subdomains')
    args = parser.parse_args()

    ensure_admin_rights()

    subdomains = args.subdomains or DEFAULT_SUBDOMAINS
    entries = build_entries(args.ip, args.domain, subdomains)
    update_hosts(get_hosts_path(), entries, remove=args.remove)

    if args.remove:
        sys.stdout.write(f'Removed DVIG host mappings for {args.domain}\n')
    else:
        sys.stdout.write('Updated hosts file with the following entries:\n')
        sys.stdout.write(''.join(entries).strip())


if __name__ == '__main__':
    try:
        main()
    except PermissionError as exc:
        raise SystemExit(f'Permission error: {exc}') from exc
