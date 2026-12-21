"""Countersign: payer-signed permissions enforced at the OpenShell gateway."""

import os

__version__ = "0.1.0"

# The interceptor starts the openshell CLI and the prover as child processes
# while gRPC calls are in flight. gRPC's fork handlers then only log a warning
# per child; no child here ever uses gRPC, so the handlers are switched off.
# This has to happen before gRPC is first imported, hence in the package root.
os.environ.setdefault("GRPC_ENABLE_FORK_SUPPORT", "0")
