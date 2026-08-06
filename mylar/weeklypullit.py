# This file is part of Mylar.
#
# Mylar is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# Mylar is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with Mylar.  If not, see <http://www.gnu.org/licenses/>.



import mylar

from mylar import db_maintenance, logger, helpers, job_manager, weeklypull


def _scheduled_pull():
    try:
        result = weeklypull.pullit()
        if result and result.get('status') == 'failure':
            raise RuntimeError('provider did not return a usable Pull List snapshot')
        weeklypull.future_check()
        return result or {'status': 'success'}
    finally:
        db_maintenance.prune_ephemeral()

class Weekly():
    def __init__(self):
        pass

    def run(self):
        logger.info('[WEEKLY] Checking Weekly Pull-list for new releases/updates')
        helpers.job_management(write=True, job='Weekly Pullist', current_run=helpers.utctimestamp(), status='Running')
        mylar.WEEKLY_STATUS = 'Running'
        queued = job_manager.run_background(
            'pull:scheduled',
            'pull_scheduled',
            _scheduled_pull,
            lease_seconds=7200,
        )
        if not queued:
            logger.info('[WEEKLY] A pull refresh is already active; skipping duplicate schedule.')
        helpers.job_management(write=True, job='Weekly Pullist', last_run_completed=helpers.utctimestamp(), status='Waiting')
        #mylar.WEEKLY_STATUS = 'Waiting'
