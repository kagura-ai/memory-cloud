"""The account id an additional host profile answers (#3402).

An answer of an additional host profile never carries the account id of the
deployment. It carries a keyed hash of the profile id and the account id:
stable for one account on one profile, different on every other profile, and
not reversible without the server secret. The secret is ``AUDIT_HMAC_KEY``
under a domain prefix of its own, so the value equals no other keyed hash of
the deployment. Rotating the key changes every id. The id hides the account
id only as far as the key is private: a deployment sets a value of its own.

The default profile answers the account id itself, as before.
"""

from __future__ import annotations

from config.host_profiles import DEFAULT_PROFILE_ID
from config.settings import get_settings
from utils.hashing import hmac_sha256_hex

PROFILE_ACCOUNT_ID_LEN = 32  # hex characters, 128 bits
_DOMAIN = "kagura-profile-account:v1:"


def profile_account_id(host_profile: str, user_id: str) -> str:
    """The id an additional host profile answers for an account: stable per account and profile.

    HMAC-SHA256 of ``_DOMAIN + host_profile + ":" + user_id`` under
    ``AUDIT_HMAC_KEY``, cut to 128 bits. A profile id holds no ``:``, so the
    joined value is unambiguous. Not reversible; two profiles answer
    unrelated ids for one account. Never called for the default profile.

    Returns:
        32 lowercase hex characters.
    """
    digest = hmac_sha256_hex(_DOMAIN + host_profile + ":" + user_id, get_settings().audit_hmac_key)
    return digest[:PROFILE_ACCOUNT_ID_LEN]


def answered_account_id(host_profile: str, user_id: object) -> object:
    """The account id an answer of ``host_profile`` carries.

    The value itself on the default profile, whatever it is: its answers are
    unchanged. On an additional profile the opaque id of the account, and
    None for a value that is not a non-empty string: a stored value is never
    echoed there.
    """
    if host_profile == DEFAULT_PROFILE_ID:
        return user_id
    if not isinstance(user_id, str) or not user_id:
        return None
    return profile_account_id(host_profile, user_id)
