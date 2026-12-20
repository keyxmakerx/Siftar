"""Sign-in for the web page: one account, a password, and optional two-factor
codes and passkeys.

Nothing secret is kept in plain text except the two-factor secret, which the
authenticator app and Siftar must both know. The password is kept as an
scrypt hash, sessions as SHA-256 hashes of their cookie tokens, and passkeys
as public keys only. Logs never hold the username, a code or a key.
"""
