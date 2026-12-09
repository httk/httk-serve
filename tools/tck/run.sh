#!/usr/bin/env bash
# Linux runner: the validator shares loopback with its TLS-enabled fixture server.
# TCK_RUNNER=docker runs the pinned image; TCK_RUNNER=local runs its unmodified
# runtime jar (TCK_RUNTIME_JAR, or fetched from the registry by digest) on a local JDK,
# after checking it against TCK_RUNTIME_SHA256, the digest of the pinned image's jar.
set -euo pipefail
cd "$(dirname "$0")/../.."
PYTHON=${PYTHON:-python3}
JAVA=${JAVA:-java}
TCK_IMAGE=${TCK_IMAGE:-eclipsedataspacetck/dsp-tck-runtime@sha256:02fc9fe4f5e7519284e235ac58ccda3a0fed85530c5e53d87bdb0893d5644bab}
TCK_LOG_DIR=${TCK_LOG_DIR:-$PWD/build/tck}
TCK_RUNTIME_SHA256=${TCK_RUNTIME_SHA256:-2819fc91224d62076a627c99e8cf07ed2ed24b42b515da7bebb988b93253dfe4}
TCK_TIMEOUT=${TCK_TIMEOUT:-15m}
CURL=(curl -fsS --connect-timeout 30 --max-time 600)
if [[ -z "${TCK_RUNNER:-}" ]]; then
    if command -v docker >/dev/null; then TCK_RUNNER=docker; else TCK_RUNNER=local; fi
fi
[[ "$TCK_RUNNER" == docker || "$TCK_RUNNER" == local ]] || { echo "TCK_RUNNER must be docker or local" >&2; exit 2; }
mkdir -p "$TCK_LOG_DIR"
TCK_LOG_DIR=$(cd "$TCK_LOG_DIR" && pwd)
export TCK_LOG_DIR
container_name=httk-dsp-tck-$$
server_pid=
cleanup() {
    if [[ "$TCK_RUNNER" == docker ]]; then docker rm -f "$container_name" >/dev/null 2>&1 || true; fi
    if [[ -n "$server_pid" ]]; then
        kill "$server_pid" 2>/dev/null || true
        wait "$server_pid" 2>/dev/null || true
    fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Fetch the image's /app/tck-runtime.jar without Docker: the manifest is checked
# against the pinned digest and every layer against its manifest digest.
fetch_runtime() {
    local repo=${TCK_IMAGE%@*} digest=${TCK_IMAGE#*@} runtime="$TCK_LOG_DIR/runtime" token layer
    if [[ "$digest" != sha256:* || "$repo" == "$TCK_IMAGE" || "${repo##*/}" == *:* ]]; then
        echo "TCK_IMAGE must be repository@sha256:<digest>, without a tag" >&2
        exit 2
    fi
    rm -rf "$runtime" && mkdir "$runtime"
    token=$("${CURL[@]}" "https://auth.docker.io/token?service=registry.docker.io&scope=repository:$repo:pull" |
        "$PYTHON" -I -c 'import json, sys; print(json.load(sys.stdin)["token"])')
    "${CURL[@]}" -H "Authorization: Bearer $token" \
        -H 'Accept: application/vnd.docker.distribution.manifest.v2+json, application/vnd.oci.image.manifest.v1+json' \
        "https://registry-1.docker.io/v2/$repo/manifests/$digest" -o "$runtime/manifest.json"
    echo "${digest#sha256:}  $runtime/manifest.json" | sha256sum -c --quiet
    for layer in $("$PYTHON" -I -c 'import json, sys
print(*reversed([layer["digest"] for layer in json.load(open(sys.argv[1]))["layers"]]))' "$runtime/manifest.json"); do
        "${CURL[@]}" -L -H "Authorization: Bearer $token" "https://registry-1.docker.io/v2/$repo/blobs/$layer" \
            -o "$runtime/layer.tar.gz"
        echo "${layer#sha256:}  $runtime/layer.tar.gz" | sha256sum -c --quiet
        if tar -xzf "$runtime/layer.tar.gz" -C "$runtime" app/tck-runtime.jar 2>>"$runtime/tar.log"; then
            TCK_RUNTIME_JAR="$runtime/app/tck-runtime.jar"
            if [[ ! -f "$TCK_RUNTIME_JAR" || -L "$TCK_RUNTIME_JAR" ]]; then
                echo "/app/tck-runtime.jar of $TCK_IMAGE is not a regular file" >&2
                exit 1
            fi
            return
        fi
    done
    echo "No layer of $TCK_IMAGE holds /app/tck-runtime.jar" >&2
    exit 1
}

# Refuse stale listeners rather than accidentally validating a different server.
"$PYTHON" -c 'import socket
for port in (8000, 8083, 8443):
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))'
if [[ "$TCK_RUNNER" == docker ]]; then
    docker pull "$TCK_IMAGE"
    docker image inspect --format '{{json .RepoDigests}}' "$TCK_IMAGE" >"$TCK_LOG_DIR/image.log"
    # Compile only our selector; the Eclipse tests and assertions remain unchanged.
    docker create --name "$container_name" "$TCK_IMAGE" >/dev/null
    docker cp "$container_name:/app/tck-runtime.jar" "$TCK_LOG_DIR/tck-runtime.jar"
    docker rm "$container_name" >/dev/null
    javac --release 17 -cp "$TCK_LOG_DIR/tck-runtime.jar" -d "$TCK_LOG_DIR" tools/tck/DspTck.java
else
    command -v "$JAVA" >/dev/null || { echo "The local runner needs a JDK 17 or later: '$JAVA' not found (set JAVA)" >&2; exit 2; }
    [[ -n "${TCK_RUNTIME_JAR:-}" ]] || fetch_runtime
    if ! echo "$TCK_RUNTIME_SHA256  $TCK_RUNTIME_JAR" | sha256sum -c --quiet; then
        echo "$TCK_RUNTIME_JAR is not the pinned TCK runtime (TCK_RUNTIME_SHA256=$TCK_RUNTIME_SHA256)" >&2
        exit 1
    fi
    { echo "$TCK_IMAGE"; sha256sum "$TCK_RUNTIME_JAR"; "$JAVA" -version 2>&1; } >"$TCK_LOG_DIR/image.log"
fi
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=localhost \
    -addext 'subjectAltName=DNS:localhost,IP:127.0.0.1' \
    -keyout "$TCK_LOG_DIR/tls.key" -out "$TCK_LOG_DIR/tls.crt" >"$TCK_LOG_DIR/tls.log" 2>&1
openssl pkcs12 -export -in "$TCK_LOG_DIR/tls.crt" -inkey "$TCK_LOG_DIR/tls.key" \
    -out "$TCK_LOG_DIR/tls.p12" -passout pass:changeit
# The image runs as UID 10100; these short-lived validation credentials are not secrets.
chmod 644 "$TCK_LOG_DIR/tls.p12"
keytool -importcert -noprompt -alias tck -file "$TCK_LOG_DIR/tls.crt" \
    -keystore "$TCK_LOG_DIR/trust-$$.p12" -storetype PKCS12 -storepass changeit
# The fixture trusts only this run's certificate for its callbacks.
SSL_CERT_FILE="$TCK_LOG_DIR/tls.crt" "$PYTHON" tools/tck/server.py >"$TCK_LOG_DIR/server.log" 2>&1 &
server_pid=$!
ready=0
for _ in $(seq 1 60); do
    kill -0 "$server_pid" 2>/dev/null || { cat "$TCK_LOG_DIR/server.log"; exit 1; }
    if curl --cacert "$TCK_LOG_DIR/tls.crt" --max-time 2 -fsS -o /dev/null \
        https://localhost:8000/dsp/.well-known/dspace-version; then ready=1; break; fi
    sleep 1
done
[[ "$ready" == 1 ]] || { echo 'Server did not become ready' >&2; exit 1; }
status=0
if [[ "$TCK_RUNNER" == docker ]]; then
    timeout --kill-after=10s "$TCK_TIMEOUT" docker run --rm --name "$container_name" --network host \
        --mount "type=bind,source=$TCK_LOG_DIR,target=/tck,readonly" \
        --mount "type=bind,source=$PWD/tools/tck/scenarios.txt,target=/tck-scenarios.txt,readonly" \
        --entrypoint java "$TCK_IMAGE" \
        -Djavax.net.ssl.trustStore="/tck/trust-$$.p12" -Djavax.net.ssl.trustStorePassword=changeit \
        -cp /app/tck-runtime.jar:/tck DspTck /tck /tck-scenarios.txt \
        >"$TCK_LOG_DIR/validator.log" 2>&1 || status=$?
else
    # The JDK source launcher compiles the selector in memory; no javac is needed.
    timeout --kill-after=10s "$TCK_TIMEOUT" "$JAVA" \
        -Djavax.net.ssl.trustStore="$TCK_LOG_DIR/trust-$$.p12" -Djavax.net.ssl.trustStorePassword=changeit \
        -cp "$TCK_RUNTIME_JAR" tools/tck/DspTck.java "$TCK_LOG_DIR" tools/tck/scenarios.txt \
        >"$TCK_LOG_DIR/validator.log" 2>&1 || status=$?
fi
cat "$TCK_LOG_DIR/validator.log"
[[ "$status" == 0 ]] || exit "$status"
# Every selected scenario must be reported as passed, not only a nonzero count.
selected=$(grep -Evc '^[[:space:]]*(#|$)' tools/tck/scenarios.txt)
"$PYTHON" tools/check_tck_report.py "$TCK_LOG_DIR/validator.log" "$selected"
