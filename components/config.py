"""Single source of truth for values shared across the rhoai-in-kind deploy scripts.

deploy.py, certs.py, and the preflight checks must agree on these values; defining them
here once replaces the copy-pasted literals that used to drift between files (the drift
class that tests/preflight/test_static_certs_and_consistency.py's S4 checks police).
"""

# oauth-server ServiceAccounts created by deploy.py's "Create users" step. ods-ci
# (components/ods-ci/test-variables.yml) and odh-dashboard/Cypress log in as exactly
# these users, so this tuple must cover every USERNAME those suites reference.
TEST_USERS: tuple[str, ...] = (
    # ods-ci users
    "htpasswd-cluster-admin-user",
    "admin-user",
    "ldap-admin1",
    "ldap-user1",
    "ldap-user2",
    "ldap-admin2",
    "ldap-user9",
    # cypress e2e users
    # foo-user,
    "contributor-username",
    "adminuser",
)
