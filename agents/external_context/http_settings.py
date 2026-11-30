"""TLS verification settings for outbound provider calls."""

import os
import ssl


def tls_verify() -> ssl.SSLContext | bool:
    """Verify certificates with the bundled store, or the operating system's store when opted in.

    Set EXTERNAL_CONTEXT_SYSTEM_CA_STORE=true when a trusted proxy or security product
    re-signs HTTPS traffic and its root certificate is installed in the OS. Verification
    is never disabled.
    """
    if os.getenv("EXTERNAL_CONTEXT_SYSTEM_CA_STORE", "").strip().lower() != "true":
        return True
    import truststore

    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
