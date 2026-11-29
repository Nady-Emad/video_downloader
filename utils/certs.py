"""Certificate setup so HTTPS verification works in development AND in the packaged exe.

Verification is never disabled. We only make sure the trust stores can be found:
  * certifi's CA bundle (bundled inside the exe by PyInstaller) for requests / curl_cffi / yt-dlp;
  * on Windows, the system certificate store through `truststore` when that optional package is installed
    (helps behind corporate proxies / antivirus HTTPS scanning that install their own root certificate).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Dict, Optional

_ENV_VARS = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE")


def certifi_bundle() -> Optional[Path]:
    try:
        import certifi  # type: ignore
        path = Path(certifi.where())
        return path if path.is_file() else None
    except Exception:
        return None


def configure() -> Dict[str, str]:
    """Point the usual environment variables at certifi's bundle (never overriding the user's own values)
    and use the Windows certificate store when `truststore` is available. Returns what it set (for the log)."""
    applied: Dict[str, str] = {}
    bundle = certifi_bundle()
    if bundle is not None:
        for name in _ENV_VARS:
            current = os.environ.get(name)
            if not current or not Path(current).is_file():      # unset, or pointing at a missing file
                os.environ[name] = str(bundle)
                applied[name] = str(bundle)
    if sys.platform == "win32":
        try:
            import truststore  # type: ignore
            truststore.inject_into_ssl()
            applied["truststore"] = "system certificate store"
        except Exception:
            pass
    return applied
