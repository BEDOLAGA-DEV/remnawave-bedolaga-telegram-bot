from __future__ import annotations

import argparse
import fcntl
import logging
import os
from pathlib import Path

from .config import Config
from .service import Service
from .state import State


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description='Approval-gated FI_03 guard; no mutations in observe mode')
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('command', choices=['run', 'inspect', 'acknowledge'])
    parser.add_argument('--incident')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    logging.getLogger('httpx').setLevel(logging.WARNING)
    logging.getLogger('httpcore').setLevel(logging.WARNING)
    cfg = Config.load(args.config)
    directory = Path(cfg.raw['state_dir'])
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / 'process.lock').open('w') as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error('Another guard process holds the state lock; stop it before inspect/acknowledge')
        state = State(directory)
        if args.command == 'acknowledge':
            incident = state.incident(args.incident or '')
            if not incident or incident['status'] != 'needs_review':
                parser.error('A needs_review incident ID is required')
            state.finish(args.incident, 'reviewed')
            state.event(args.incident, 'Operator acknowledged manual review via local CLI')
            print('Review acknowledged; no remote settings were modified.')
            return
        service = Service(cfg, state)
        if args.command == 'inspect':
            snapshot = service.panel.snapshot()
            print(f'FI_03: IP={snapshot["ip"]}; host={snapshot["host"]["address"]}')
            print(
                f'Online={service.panel.online()}; reserves={len(cfg.reserves())}; mode={cfg.raw.get("mode", "observe")}'
            )
            return
        service.run()


if __name__ == '__main__':
    main()
