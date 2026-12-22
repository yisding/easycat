"""Select and attest real-backend transport tests for an extras-matrix cell."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts._extras_evidence import EvidenceSuite  # noqa: E402

TRANSPORT_CONTRACT_NODES = {
    "webrtc": "tests/transports/test_webrtc_outbound_audio.py",
    "webtransport": "tests/transports/test_webtransport_server_protocol.py",
}

SUITE = EvidenceSuite(name="transport", description=__doc__, nodes=TRANSPORT_CONTRACT_NODES)

if __name__ == "__main__":
    raise SystemExit(SUITE.main())
