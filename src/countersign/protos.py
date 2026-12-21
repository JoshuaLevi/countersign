"""Generated OpenShell protobuf modules under stable names."""

# The order matters: countersign.gen puts the generated directory on sys.path,
# and only then can the generated modules be imported by their own names.
# ruff: noqa: I001
# The generated modules have no type stubs and are only importable at run time, so the
# type checker treats them as untyped.
# pyright: reportMissingImports=false

import countersign.gen  # noqa: F401  (puts the generated directory on sys.path)

import datamodel_pb2 as datamodel
import extension_pb2 as extension
import gateway_interceptor_pb2 as interceptor
import gateway_interceptor_pb2_grpc as interceptor_grpc
import openshell_pb2 as openshell
import openshell_pb2_grpc as openshell_grpc
import sandbox_pb2 as sandbox
import supervisor_middleware_pb2 as middleware
import supervisor_middleware_pb2_grpc as middleware_grpc

__all__ = [
    "datamodel",
    "extension",
    "interceptor",
    "interceptor_grpc",
    "middleware",
    "middleware_grpc",
    "openshell",
    "openshell_grpc",
    "sandbox",
]
