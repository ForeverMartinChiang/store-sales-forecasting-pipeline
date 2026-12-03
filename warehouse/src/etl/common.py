"""Portable MySQL connection and SQL helpers. Credentials are never exported."""
from __future__ import annotations
import argparse
import configparser
import getpass
import os
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[2]


def connection_args(parser: argparse.ArgumentParser):
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=3306)
    parser.add_argument('--user', default='root')
    parser.add_argument('--database', default='store_sales_dw')
    parser.add_argument('--defaults-file', default=str(ROOT / 'local_db.cnf'))
    parser.add_argument('--keychain', action='store_true', help='Use an existing macOS Workbench credential')


def credentials(a):
    settings = {'host': a.host, 'port': a.port, 'user': a.user}
    path = Path(a.defaults_file).expanduser()
    if path.exists():
        cp = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=None)
        cp.read(path, encoding='utf-8-sig')
        if not cp.has_section('client'):
            raise ValueError('local_db.cnf must contain a [client] section')
        section = cp['client']
        settings.update({k: section[k].strip().strip('\"\'') for k in ('host', 'user', 'password') if k in section})
        settings['port'] = int(section.get('port', settings['port']))
    elif getattr(a, 'keychain', False):
        if a.host not in ('127.0.0.1', 'localhost') or a.port != 3306:
            raise ValueError('--keychain is limited to the saved localhost:3306 connection')
        result = subprocess.run(['/usr/bin/security', 'find-generic-password', '-s',
                                 'Mysql@localhost:3306', '-a', a.user, '-w'],
                                capture_output=True, text=True)
        if result.returncode:
            raise RuntimeError('Workbench credential unavailable; use local_db.cnf or MYSQL_PWD')
        settings['password'] = result.stdout.rstrip('\n')
    else:
        settings['password'] = os.environ.get('MYSQL_PWD') or getpass.getpass('MySQL password: ')
    return settings


def connect(a, database=True):
    import mysql.connector
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', a.database):
        raise ValueError('Invalid database name')
    kw = credentials(a)
    if database:
        kw['database'] = a.database
    return mysql.connector.connect(**kw, autocommit=False, charset='utf8mb4', use_pure=True)


def statements(sql):
    """Split project SQL while preserving quoted semicolons and inline comments."""
    sql = re.sub(r'--[^\n]*', '', sql)
    parts, start, quote, escaped = [], 0, None, False
    for i, c in enumerate(sql):
        if escaped:
            escaped = False
        elif quote:
            if c == '\\':
                escaped = True
            elif c == quote:
                quote = None
        elif c in "'\"`":
            quote = c
        elif c == ';':
            if sql[start:i].strip():
                parts.append(sql[start:i].strip())
            start = i + 1
    if sql[start:].strip():
        parts.append(sql[start:].strip())
    return parts


def adapted_sql(path, database):
    return Path(path).read_text(encoding='utf-8').replace('store_sales_dw', database)
