"""Run with the backend's activated virtualenv on Ubuntu to install its cron job."""
import argparse
from pathlib import Path
import shlex
import shutil
import subprocess
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--company', type=int, required=True)
    args = parser.parse_args()
    if sys.platform != 'linux' or args.company < 1:
        parser.error('Ejecuta este script en Ubuntu con una empresa válida y el virtualenv del backend activo.')
    flock = shutil.which('flock')
    if not flock or not shutil.which('crontab'):
        parser.error('Se requieren cron/crontab y flock instalados en el servidor.')
    root = Path(__file__).resolve().parent.parent
    tag = f'# superavit-ecf-retries-company-{args.company}'
    command = ' '.join(shlex.quote(v) for v in [flock, '-n', f'/tmp/ecf-retry-{args.company}.lock',
        sys.executable, 'manage.py', 'retry_pending_ecf', '--company', str(args.company), '--limit', '10'])
    entry = f'* * * * * cd {shlex.quote(str(root))} && {command} >> /tmp/ecf-retry-{args.company}.log 2>&1 {tag}'
    current = subprocess.run(['crontab', '-l'], capture_output=True, text=True)
    if current.returncode and 'no crontab' not in current.stderr.lower():
        raise SystemExit(current.stderr)
    lines = [line for line in current.stdout.splitlines() if tag not in line]
    subprocess.run(['crontab', '-'], input='\n'.join(lines + [entry]) + '\n', text=True, check=True)
    print('Reintentos instalados cada minuto, sin procesos simultáneos. Virtualenv:', sys.executable)
    print('Log:', f'/tmp/ecf-retry-{args.company}.log')


if __name__ == '__main__':
    main()
