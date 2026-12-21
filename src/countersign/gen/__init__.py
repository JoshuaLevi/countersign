"""Generated OpenShell 0.1.12 protobuf and gRPC modules.

protoc emits flat imports (``import datamodel_pb2``), so this directory is put
on ``sys.path`` once. Import the modules through ``countersign.protos``.
"""

import sys
from pathlib import Path

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
