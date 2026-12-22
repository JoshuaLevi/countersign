"""The gRPC server that the interceptor and the guard run on."""

from __future__ import annotations

from concurrent import futures

import grpc

# OpenShell pings its connection to a service every ten seconds, also when it has nothing to ask. gRPC
# for Python wants five minutes between pings and hangs up on the fourth. A question that is on its way
# at that moment gets no answer, and no answer is a no. Zero means: never hang up over pings.
OPTIONS = (("grpc.http2.max_ping_strikes", 0),)


def new_server(workers: int) -> grpc.Server:
    return grpc.server(futures.ThreadPoolExecutor(max_workers=workers), options=OPTIONS)
