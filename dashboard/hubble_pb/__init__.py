"""Hubble's gRPC messages, generated from Cilium v1.20.5 api/v1/{observer,flow,relay}/*.proto with imports rewritten to
dashboard/hubble_pb/...  Regenerate:
  for f in observer/observer.proto flow/flow.proto relay/relay.proto; do mkdir -p gen/dashboard/hubble_pb/${f%/*}
    curl -fsSL https://raw.githubusercontent.com/cilium/cilium/$TAG/api/v1/$f |
    sed -E 's#import (public )?"(relay|flow|observer)/#import \\1"dashboard/hubble_pb/\\2/#' > gen/dashboard/hubble_pb/$f; done
  uv run --with grpcio-tools python -m grpc_tools.protoc -I gen --python_out=. gen/dashboard/hubble_pb/*/*.proto
Only messages are generated: hubble.py calls /observer.Observer/GetFlows itself."""
