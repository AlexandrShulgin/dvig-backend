#!/usr/bin/env python3
"""
Check Python package support for a given version using PyPI metadata.

Usage:
    python check_py_support.py --file pyproject.toml --python-version 3.14
"""

import sys
import tomllib
import argparse

from pathlib import Path

import requests

from tqdm import tqdm


def extract_package_name(dep_str: str) -> str:
    """
    Extract the base package name from a dependency string.
    Handles:
        - "package"
        - "package>=1.0"
        - "package[extra]>=1.0"
        - "package[extra]"
    """
    # Remove extras and version specifiers
    # First, strip any whitespace
    dep_str = dep_str.strip()
    # Split on extras or version specifier
    # Simple approach: take part before any of [';', '<', '>', '=', '!', '[']
    # But we must keep the base name without extras.
    # For extras, we want the part before '['
    base = dep_str.split('[', 1)[0] if '[' in dep_str else dep_str.split()[0]
    # Remove any version operators (if they stuck)
    # Actually, base might still have version info if no space, e.g., "django>=4.0"
    # So take the part before any of '<', '>', '=', '!', '~'
    for op in ('<', '>', '=', '!', '~'):
        if op in base:
            base = base.split(op, 1)[0]
    return base.strip()


def check_package_support(package_name: str, target_version: str, session: requests.Session) -> tuple[bool, str]:
    """
    Query PyPI for package metadata and determine if the latest version
    supports the target Python version.

    Returns:
        (supported: bool, reason: str)
    """
    url = f'https://pypi.org/pypi/{package_name}/json'
    try:
        resp = session.get(url, timeout=10)
        if resp.status_code != 200:
            return False, f'HTTP {resp.status_code} - package not found or unavailable'
        data = resp.json()
        info = data.get('info', {})
        classifiers = info.get('classifiers', [])
        # Check for explicit classifier
        target_classifier = f'Programming Language :: Python :: {target_version}'
        if target_classifier in classifiers:
            return True, 'explicit classifier found'
        # Check requires_python field
        requires_python = info.get('requires_python', '')
        if requires_python and target_version in requires_python:
            return True, 'requires_python includes target version'
        return False, 'no explicit classifier and requires_python does not mention target'
    except Exception as e:
        return False, f'error: {e}'


def main():
    parser = argparse.ArgumentParser(description='Check PyPI support for Python version in pyproject.toml dependencies')
    parser.add_argument('--file', '-f', default='pyproject.toml', help='Path to pyproject.toml')
    parser.add_argument('--python-version', '-p', required=True, help='Target Python version, e.g., 3.14')
    args = parser.parse_args()

    # Read pyproject.toml
    try:
        with Path(args.file).open('rb') as f:
            pyproject = tomllib.load(f)
    except FileNotFoundError:
        sys.stderr.write(f'Error: File {args.file} not found\n')
        sys.exit(1)
    except Exception as e:
        sys.stderr.write(f'Error reading TOML: {e}\n')
        sys.exit(1)

    # Extract dependencies from [project] section
    project = pyproject.get('project', {})
    deps = project.get('dependencies', [])
    if not deps:
        sys.stderr.write("No 'dependencies' found in [project] section\n")
        sys.exit(1)

    # Prepare list of package names
    package_names = [extract_package_name(dep) for dep in deps]

    # Query PyPI with progress bar
    session = requests.Session()
    results = []
    with tqdm(total=len(package_names), desc='Checking packages', unit='pkg') as pbar:
        for name in package_names:
            supported, reason = check_package_support(name, args.python_version, session)
            results.append((name, supported, reason))
            pbar.update(1)
            pbar.set_postfix_str(f'{name}: {"OK" if supported else "NO"}')

    # Statistics
    total = len(results)
    supported_count = sum(1 for _, s, _ in results if s)
    unsupported_count = total - supported_count
    percent_supported = (supported_count / total) * 100 if total else 0

    sys.stdout.write('\n')
    sys.stdout.write(f'Support summary for Python {args.python_version}:\n')
    sys.stdout.write(f'Total packages checked: {total}\n')
    sys.stdout.write(f'Supported:  {supported_count} ({percent_supported:.1f}%)\n')
    sys.stdout.write(f'Unsupported: {unsupported_count} ({100 - percent_supported:.1f}%)\n')
    if unsupported_count:
        sys.stdout.write('\nPackages without explicit support:\n')
        for name, sup, reason in results:
            if not sup:
                sys.stdout.write(f'  - {name} ({reason})\n')


if __name__ == '__main__':
    main()
