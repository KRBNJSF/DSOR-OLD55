"""Synchronize the local R225 client DB with server data, retaining a backup."""
import argparse
from datetime import datetime
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3


def sync(source, destination):
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if source == destination:
        raise ValueError('source and destination must differ')
    forbidden = {'ItemFireResistance','ItemIceResistance','ItemLightningResistance','ItemDarkMagicResistance','ItemPoisonResistance'}
    with sqlite3.connect(source.as_uri() + '?mode=ro', uri=True) as db:
        if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError('source database integrity check failed')
        if forbidden.intersection(row[0] for row in db.execute('SELECT Id FROM _Template_ItemAttributes')):
            raise ValueError('source has attributes unsupported by R225')
    expected = hashlib.sha256(source.read_bytes()).hexdigest()
    if hashlib.sha256(destination.read_bytes()).hexdigest() == expected:
        print('Client database already matches server database')
        return
    suffix = datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    backup = destination.with_name(destination.name + '.before-rel225-sync-' + suffix)
    staged = destination.with_name(destination.name + '.rel225-staged-' + suffix)
    shutil.copy2(destination, backup)
    shutil.copy2(source, staged)
    if hashlib.sha256(staged.read_bytes()).hexdigest() != expected:
        raise RuntimeError('staged copy verification failed')
    try:
        os.replace(staged, destination)
    except PermissionError:
        print('Close the running game client, then run this command again.')
        print('Verified staged database:', staged)
        print('Original backup:', backup)
        raise
    assert hashlib.sha256(destination.read_bytes()).hexdigest() == expected
    print('Client database synchronized:', destination)
    print('Original backup:', backup)
    print('Restart the client to load this database.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('destination', type=Path)
    args = parser.parse_args()
    sync(args.source, args.destination)
