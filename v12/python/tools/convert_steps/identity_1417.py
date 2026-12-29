"""The converter step of the release that carries Jobs 0K3 and 0K9: the identity from 12.14.16's tables to its own.

That release changes no store and no document version: its acceptance table equals 12.14.16's (step 0GB-control-21's
output table), so a 12.14.16 dump converts unchanged. A release registers exactly one step, an identity one when
the tables are equal (DEP-3a). The mail registry entries a 12.14.16 dump carries with an inline `last_read` are
normalized by import itself (Job 0K3), not here: their part's version is unchanged.
"""

ID = "0K3-identity-1417"
COMES_FROM = "0GB-control-21"

# Frozen literal: 12.14.16's acceptance table (step 0GB-control-21's output table).
ACCEPTS = {'accepted-bases': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'authority-identity.json': {'required': True, 'versions': ['baton.v12.instance-identity/1']},
 'beside/creation-requests': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'beside/mail-away.json': {'required': False, 'versions': ['baton.mail-away/1']},
 'beside/mail-registry.json': {'required': False, 'versions': ['baton.mail-registry/1']},
 'beside/pool-images/worker-images.json': {'required': False, 'versions': ['baton.v12.worker-images/1']},
 'beside/worker-images.json': {'required': False, 'versions': ['baton.v12.worker-images/1']},
 'bootstrap.json': {'required': True, 'versions': ['baton.v12.stack-bootstrap-record/1']},
 'carried-attempts.jsonl': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'config/account-requests': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'config/baton-images.json': {'required': False, 'versions': ['baton.v12.baton-images/1']},
 'config/candidate-requests': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'config/credential-sources.json': {'required': False, 'versions': ['baton.user-credential-sources/1']},
 'config/image-holds.json': {'required': False, 'versions': ['baton.v12.image-holds/1']},
 'config/image-switches': {'required': False, 'versions': ['baton.v12.image-switches/1', 'baton.v12.unstamped/1']},
 'config/mail.json': {'required': False, 'versions': ['baton.mail-config/1']},
 'config/model-catalog.json': {'required': False, 'versions': ['baton.v12.model-catalog/1']},
 'config/pool-record': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'config/pool-requests': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'config/pool.json': {'required': False, 'versions': ['baton.v12.pool-settings/1']},
 'config/task-*.json': {'required': False,
                        'versions': ['baton.dogfood-task/2', 'baton.dogfood-task/3', 'baton.dogfood-task/4']},
 'config/task.json': {'required': False,
                      'versions': ['baton.dogfood-task/2', 'baton.dogfood-task/3', 'baton.dogfood-task/4']},
 'config/templates': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'config/worker-temp-space.json': {'required': False, 'versions': ['baton.v12.worker-temp-space/1']},
 'db/authority.sqlite3': {'required': True, 'versions': ['baton.v12.python.authority/12']},
 'db/authority.sqlite3.schema-9': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'db/authority.sqlite3.to-10': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'db/authority.sqlite3.to-10-journal': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'db/authority.sqlite3.to-10-shm': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'db/authority.sqlite3.to-10-wal': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'db/authority.sqlite3.to-10.json': {'required': False, 'versions': ['baton.v12.authority-conversion/1']},
 'db/authority.sqlite3.to-10.partial': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'db/authority.sqlite3.to-10.partial-journal': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'db/authority.sqlite3.to-10.partial-shm': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'db/authority.sqlite3.to-10.partial-wal': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'db/control.sqlite3': {'required': True, 'versions': ['baton.v12.python.worker-manager/21']},
 'db/integration.sqlite3': {'required': False, 'versions': ['baton.v12.python.integration-coordinator/6']},
 'db/jobs.sqlite3': {'required': True, 'versions': ['baton.v12.python.job-manager/20']},
 'db/jobs.sqlite3.schema-18': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'db/jobs.sqlite3.to-19': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'db/jobs.sqlite3.to-19-journal': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'db/jobs.sqlite3.to-19-shm': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'db/jobs.sqlite3.to-19-wal': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'db/jobs.sqlite3.to-19.json': {'required': False, 'versions': ['baton.v12.job-store-conversion/1']},
 'db/jobs.sqlite3.to-19.partial': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'db/jobs.sqlite3.to-19.partial-journal': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'db/jobs.sqlite3.to-19.partial-shm': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'db/jobs.sqlite3.to-19.partial-wal': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'db/jobs.sqlite3.to-19.status.json': {'required': False,
                                       'versions': ['baton.v12.job-status/10', 'baton.v12.job-status/9']},
 'deployment-state': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'deployment.json': {'required': True,
                     'versions': ['baton.v12.stage-execution-deployment/1',
                                  'baton.v12.stage-execution-deployment/2']},
 'install-inputs.json': {'required': False, 'versions': ['baton.v12.stack-bootstrap/1']},
 'instance-identity.json': {'required': True, 'versions': ['baton.v12.instance-logical-identity/1']},
 'job-store-conversions.jsonl': {'required': False,
                                 'versions': ['baton.v12.job-store-conversion/1', 'baton.v12.unstamped/1']},
 'logs/force-stop': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'pool-policy-*.json': {'required': False, 'versions': ['baton.v12.pool-policy-receipt/1']},
 'pool-policy-transition.json': {'required': False,
                                 'versions': ['baton.v12.pool-policy-transition/1', 'baton.v12.unstamped/1']},
 'publication-staging': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'repo': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'runtime-upgrade.json': {'required': False, 'versions': ['baton.v12.runtime-upgrade/1']},
 'runtime-upgrades.jsonl': {'required': False, 'versions': ['baton.v12.runtime-upgrade/1', 'baton.v12.unstamped/1']},
 'state/integration-repository.json': {'required': False, 'versions': ['baton.v12.integration-repository/1']},
 'state/job-work': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'state/launch': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'state/workspaces': {'required': False, 'versions': ['baton.v12.unstamped/1', 'baton.workspace-authority/1']},
 'upgrade-settled-status.json': {'required': False,
                                 'versions': ['baton.v12.job-status/10', 'baton.v12.job-status/9']},
 'upgrade-superseded-*.json': {'required': False, 'versions': ['baton.v12.instance-upgrade/1']},
 'upgrade-worker-images.json': {'required': False, 'versions': ['baton.v12.unstamped/1']},
 'upgrade.json': {'required': False, 'versions': ['baton.v12.instance-upgrade/1']},
 'worker-image-*.json': {'required': False, 'versions': ['baton.v12.worker-image-receipt/1']},
 'worker-image-upgrade.json': {'required': False,
                               'versions': ['baton.v12.unstamped/1', 'baton.v12.worker-image-upgrade-intent/1']},
 'workers': {'required': False, 'versions': ['baton.v12.unstamped/1']}}
PRODUCES = ACCEPTS

# The DDL 12.14.16 serves each store version with (`instance_convert.ddl_digest` of its `SCHEMA`s).
ACCEPTS_DDL = {
    "baton.v12.python.authority/12": "29c46b04c4aad1f06cd725a58fabd6ae9fd72acfdb7e9fe38a9eb51d705c3b90",
    "baton.v12.python.integration-coordinator/6": "c886d151f7087940a05e1e2dc34ff2b818acb9cb681aed8a61d9b97e1f7bfd52",
    "baton.v12.python.job-manager/20": "27b4ba0f750741f82b26c634d8e4273ab66b46e2cdb4d457596028ff3e38c097",
    "baton.v12.python.worker-manager/21": "efdb0d37da014aefd01cb91076e8023eb628b6894089632162319dd77b2c8eff",
}

STORES = {}
DOCUMENTS = {}
