# OAuth (OIDC) login via Pocket ID. Imported at the end of seahub_settings.py
# (see compose.yaml); secrets come from the container's environment.
#
# Pocket ID is the only way in: no account has a usable password (accounts
# created through Pocket ID get none, and the initial admin's was removed and
# the account deactivated). DISABLE_ADFS_USER_PWD_LOGIN doesn't cover admins,
# so it isn't used. Locked out? Make a new admin on dregs:
#   docker exec -it seafile /opt/seafile/seafile-server-latest/reset-admin.sh
import os

_issuer = os.environ["SEAFILE_OIDC_ISSUER"]
_host = "https://" + os.environ["SEAFILE_SERVER_HOSTNAME"]

ENABLE_OAUTH = True
OAUTH_PROVIDER = "pocket-id"
OAUTH_CLIENT_ID = os.environ["SEAFILE_OIDC_CLIENT_ID"]
OAUTH_CLIENT_SECRET = os.environ["SEAFILE_OIDC_CLIENT_SECRET"]
OAUTH_REDIRECT_URL = _host + "/oauth/callback/"
OAUTH_AUTHORIZATION_URL = _issuer + "/authorize"
OAUTH_TOKEN_URL = _issuer + "/api/oidc/token"
OAUTH_USER_INFO_URL = _issuer + "/api/oidc/userinfo"
OAUTH_SCOPE = ["openid", "profile", "email"]
OAUTH_ATTRIBUTE_MAP = {
    "sub": (True, "uid"),
    "name": (False, "name"),
    "email": (False, "contact_email"),
}
# First Pocket ID login creates the Seafile account.
OAUTH_CREATE_UNKNOWN_USER = True
OAUTH_ACTIVATE_USER_AFTER_CREATION = True
ENABLE_SIGNUP = False

# Desktop clients sign in through the system browser.
CLIENT_SSO_VIA_LOCAL_BROWSER = True

CSRF_TRUSTED_ORIGINS = [_host]
