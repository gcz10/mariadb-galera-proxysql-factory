"""Guard a whole playbook, not one play, serial batch or host selected by --limit."""

import os
from pathlib import Path
import subprocess
import sys
import uuid

from ansible import context
from ansible.plugins.callback import CallbackBase


READ_ONLY = {
    'f0_discovery', 'f2_preflight', 'platform_preflight', 'f12_upgrade_plan',
    'f13_drift', 'f13_remove_node_plan',
}
RUN = 'ISA_MAINTENANCE_ID'
CONTROL = Path(__file__).resolve().parents[2] / 'tools' / 'maintenance.py'


class CallbackModule(CallbackBase):
    CALLBACK_VERSION = 2.0
    CALLBACK_TYPE = 'aggregate'
    CALLBACK_NAME = 'isa_maintenance'
    CALLBACK_NEEDS_ENABLED = False
    owned = None

    @staticmethod
    def _transition(action, inventory, operation, run_id):
        # Ordinary callback errors can be downgraded to warnings. Denial must stop execution.
        try:
            result = subprocess.run([sys.executable, str(CONTROL), action, inventory, operation],
                                    env={**os.environ, RUN: run_id}, capture_output=True, text=True)
        except OSError as exc:
            raise SystemExit(f'Maintenance: {exc}') from exc
        if result.returncode:
            raise SystemExit(f'Maintenance: {action} failed for {operation}: {result.stderr.strip()}')

    def v2_playbook_on_start(self, playbook):
        operation = Path(playbook._file_name).stem
        if operation in READ_ONLY or operation == '__adhoc_playbook__' or context.CLIARGS.get('syntax'):
            return
        sources = context.CLIARGS.get('inventory') or ()
        if len(sources) != 1:
            raise SystemExit('Maintenance: specify one project inventory with -i')
        if RUN in os.environ:
            self._transition('verify', sources[0], operation, os.environ[RUN])
        else:
            owner = (sources[0], operation, uuid.uuid4().hex)
            self._transition('acquire', *owner)
            self.owned = owner

    def v2_playbook_on_stats(self, stats):
        if self.owned:
            self._transition('release', *self.owned)
            self.owned = None
