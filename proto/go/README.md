# Trident Go wire types

Module: `github.com/microsoft/trident/proto/go` (Go 1.25+).

`tridentpbv1` and `tridentpbv1preview` contain generated protobuf messages and
gRPC clients/servers. Import them directly; consumers do not need `protoc`:

```go
import tridentpbv1 "github.com/microsoft/trident/proto/go/tridentpbv1"
```

In-repository tools use a local `replace` so changes are tested together.
External consumers can pin a repository commit or a `proto/go/v...` module tag.
No release tag is created by generation.

## Updating bindings

From the repository root, with Go and Python 3.9+:

```text
python3 proto/go/generate.py
python3 proto/go/generate.py --check
cd proto/go && go test ./...
```

The generator pins the compiler and Go plugins, verifies the compiler archive's
checksum, and caches tools separately from the system installation. Generation
supports Linux and macOS on x86-64/ARM64; consuming the module is platform-neutral.
The PR workflow rejects modified, missing, or obsolete generated files.
