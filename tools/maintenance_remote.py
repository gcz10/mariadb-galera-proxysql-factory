"""Short atomic transitions on the shared proxy; the record outlives SSH and reboots."""

import fcntl
import json
import os
import sys
from datetime import datetime, timezone


def transition(action, request):
    os.umask(0o077)
    # Never unlink the inode: a waiting caller must lock the same file.
    with open('/var/lib/isa-maintenance.lock', 'a+', encoding='utf-8') as state:
        fcntl.flock(state, fcntl.LOCK_EX)
        state.seek(0)
        raw = state.read()
        current = json.loads(raw) if raw else None
        if action == 'acquire':
            if raw:
                sys.exit('BUSY: ' + raw)
            request['started'] = datetime.now(timezone.utc).isoformat()
            state.write(json.dumps(request))
        elif not current or current['id'] != request['id']:
            sys.exit('Maintenance lock absent or owned by another operation')
        elif action == 'release':
            state.truncate(0)
        elif action != 'verify':
            sys.exit('Unknown maintenance operation')
        state.flush()
        os.fsync(state.fileno())
    print(action + ':' + request['id'])
