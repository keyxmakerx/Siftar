"""The control API behind the web app. Counts, states and ids only.

Every response is built from Sifter's own database and config. Nothing is
read from Immich here, so nothing from the library can reach a response.
Tag and album names appear only where the operator wrote them (rules).
"""
