import re

import jwt

ISSUER = "https://token.actions.githubusercontent.com"
AUDIENCE = "https://api.mymedisaathi.com/_ops/medlens"
CLAIMS = {
    "repository_id": "1196288256",
    "repository_owner_id": "72035335",
    "ref": "refs/heads/master",
    "workflow_ref": "chirag-cyber/medLensScrapping/.github/workflows/medlens-azure.yml@refs/heads/master",
    "environment": "medlens-azure",
    "runner_environment": "github-hosted",
}
KEYS = jwt.PyJWKClient(f"{ISSUER}/.well-known/jwks", timeout=5)
TOKEN_REQUIRED = ["exp", "iat", "nbf", *CLAIMS, "event_name", "run_id"]


def workflow_run(authorization):
    if not authorization.startswith("Bearer ") or len(authorization) > 8192:
        raise jwt.InvalidTokenError("Missing workflow token")
    token = authorization.removeprefix("Bearer ")
    kid = jwt.get_unverified_header(token).get("kid")
    key = next((candidate.key for candidate in KEYS.get_signing_keys() if candidate.key_id == kid), None)
    if key is None:
        raise jwt.InvalidTokenError("Unknown signing key")
    claims = jwt.decode(
        token, key, algorithms=["RS256"], audience=AUDIENCE, issuer=ISSUER,
        options={"require": TOKEN_REQUIRED},
    )
    if any(claims[name] != value for name, value in CLAIMS.items()):
        raise jwt.InvalidTokenError("Unexpected workflow")
    if claims["event_name"] not in {"workflow_dispatch", "schedule"}:
        raise jwt.InvalidTokenError("Unexpected event")
    run_id = claims["run_id"]
    if not isinstance(run_id, str) or not re.fullmatch(r"[0-9]{1,24}", run_id):
        raise jwt.InvalidTokenError("Invalid run ID")
    return run_id, claims["event_name"]
