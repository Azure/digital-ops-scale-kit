"""Renderers and helpers for MQTT subscriber test pods.

Lives outside `tests/integration/helpers/kube.py` so that the pure-Python
rendering can be exercised by unit tests in the top-level `tests/`
directory without pulling in any kubectl machinery.
"""

import json
import shlex
import textwrap

PROBE_CONTAINER = "mqtt-probe"
# The probe client's keepalive. libmosquitto notices a silent connection within two periods.
KEEPALIVE_SECONDS = 10
# The limit of each probe publish, so that a send the broker never acknowledges ends.
PUBLISH_LIMIT_SECONDS = 10


def _mqtt_client_pod_manifest(
    *,
    sa_name: str,
    pod_name: str,
    namespace: str,
    container_name: str,
    command: str,
    image: str,
    sat_audience: str,
    trust_bundle_configmap: str,
    active_deadline_seconds: int | None = None,
) -> str:
    """Render the shared ServiceAccount, token, trust, and resource shape."""
    deadline = ""
    if active_deadline_seconds:
        deadline = f"\n          activeDeadlineSeconds: {active_deadline_seconds}"
    return textwrap.dedent(
        f"""\
        apiVersion: v1
        kind: ServiceAccount
        metadata:
          name: {sa_name}
          namespace: {namespace}
        ---
        apiVersion: v1
        kind: Pod
        metadata:
          name: {pod_name}
          namespace: {namespace}
          labels:
            app.kubernetes.io/component: scalekit-mqtt-test-client
        spec:
          serviceAccountName: {sa_name}
          restartPolicy: Never{deadline}
          containers:
            - name: {container_name}
              image: {image}
              command: ["sh", "-c"]
              args:
                - >-
                  {command}
              resources:
                limits:
                  cpu: 250m
                  memory: 128Mi
                requests:
                  cpu: 50m
                  memory: 32Mi
              volumeMounts:
                - name: broker-sat
                  mountPath: /var/run/secrets/tokens
                - name: trust-bundle
                  mountPath: /var/run/certs
          volumes:
            - name: broker-sat
              projected:
                sources:
                  - serviceAccountToken:
                      path: broker-sat
                      audience: {sat_audience}
                      expirationSeconds: 3600
            - name: trust-bundle
              configMap:
                name: {trust_bundle_configmap}
        """
    )


def mqtt_subscriber_pod_manifest(
    *,
    sa_name: str,
    pod_name: str,
    namespace: str,
    topic: str,
    wait_seconds: int,
    qos: int = 1,
    message_count: int = 1,
    include_topic: bool = False,
    image: str = "alpine:3.20",
    sat_audience: str = "aio-internal",
    trust_bundle_configmap: str = "azure-iot-operations-aio-ca-trust-bundle",
    broker_host: str = "aio-broker",
    broker_port: int = 18883,
) -> str:
    """Render a ServiceAccount + Pod manifest that subscribes to one MQTT message.

    Follows the reference pattern in
    `Azure-Samples/explore-iot-operations/samples/quickstarts/mqtt-client.yaml`:
    a SAT with `aio-internal` audience is projected into the pod, the
    default AIO CA trust bundle ConfigMap is mounted as the TLS trust
    anchor, and mosquitto_sub authenticates via the MQTTv5 K8S-SAT
    extension.

    The container runs `mosquitto_sub -C <count> -W <wait>` so it exits
    Succeeded after receiving the requested messages and Failed on timeout.

    Args:
        sa_name: ServiceAccount name. Created in the same manifest. The
            SAT projection uses it.
        pod_name: Pod name.
        namespace: Kubernetes namespace. Must match the BrokerListener
            namespace (or callers must supply a fully-qualified
            `broker_host`).
        topic: MQTT topic to subscribe to.
        wait_seconds: max time mosquitto_sub waits for a message.
        qos: MQTT QoS level for the subscription.
        message_count: number of messages to receive before exiting.
        include_topic: include the topic before each payload in pod logs.
        image: container image. Defaults to `alpine:3.20` with
            mosquitto-clients installed at runtime via apk.
        sat_audience: SAT audience that must match the AIO
            BrokerAuthentication CR. The default is the value AIO
            stamps into its BrokerAuthentication on install.
        trust_bundle_configmap: ConfigMap holding the AIO CA bundle.
        broker_host: MQTT broker hostname (defaults to the in-namespace
            Service name).
        broker_port: MQTT broker port. Defaults to the internal TLS
            listener AIO ships by default.

    Returns:
        A multi-document YAML string (ServiceAccount + Pod) ready to be
        piped to `kubectl apply -f -`.

    Safe-input contract:
        The string arguments (`sa_name`, `pod_name`, `namespace`,
        `topic`, `image`, `sat_audience`, `trust_bundle_configmap`,
        `broker_host`) are interpolated into a YAML document with no
        escaping, and `topic` is additionally interpolated inside single
        quotes on a shell command line. Callers must therefore supply
        values that are: shell-single-quote-safe (no `'`), YAML-scalar-safe
        (no `:`, leading `-`/`&`/`*`/`!`/`#`, embedded `"`), and DNS-label-safe
        for identifier-typed fields. This module is intended for internal
        test callers with hard-coded values. Values from user input would
        need additional escaping.
    """
    verbose = " -v" if include_topic else ""
    args = (
        f"set -e && "
        f"apk add --no-cache --quiet mosquitto-clients >/dev/null && "
        f"mosquitto_sub --host {broker_host} --port {broker_port} "
        f"--topic {shlex.quote(topic)} --qos {qos} "
        f"-C {message_count} -W {wait_seconds}{verbose} "
        f"--cafile /var/run/certs/ca.crt "
        f"-D CONNECT authentication-method 'K8S-SAT' "
        f"-D CONNECT authentication-data $(cat /var/run/secrets/tokens/broker-sat)"
    )
    return _mqtt_client_pod_manifest(
        sa_name=sa_name,
        pod_name=pod_name,
        namespace=namespace,
        container_name="mqtt-sub",
        command=args,
        image=image,
        sat_audience=sat_audience,
        trust_bundle_configmap=trust_bundle_configmap,
    )


def mqtt_roundtrip_pod_manifest(
    *,
    sa_name: str,
    pod_name: str,
    namespace: str,
    source_topic: str,
    destination_topic: str,
    payload: str,
    wait_seconds: int = 180,
    subscriber_ready_delay_seconds: int = 10,
    qos: int = 1,
    image: str = "alpine:3.20",
    sat_audience: str = "aio-internal",
    trust_bundle_configmap: str = "azure-iot-operations-aio-ca-trust-bundle",
    broker_host: str = "aio-broker",
    broker_port: int = 18883,
) -> str:
    """Render one pod that subscribes before publishing a probe message."""
    connection = _broker_connection(broker_host, broker_port, qos)
    args = (
        f"set -e; "
        f"apk add --no-cache --quiet mosquitto-clients >/dev/null; "
        f"mosquitto_sub {connection} "
        f"--topic {shlex.quote(destination_topic)} "
        f"-C 1 -W {wait_seconds} > /tmp/received & "
        f"subscriber_pid=$!; "
        f"sleep {subscriber_ready_delay_seconds}; "
        f"mosquitto_pub {connection} "
        f"--topic {shlex.quote(source_topic)} "
        f"--message {shlex.quote(payload)}; "
        f"wait $subscriber_pid; "
        f"cat /tmp/received"
    )
    return _mqtt_client_pod_manifest(
        sa_name=sa_name,
        pod_name=pod_name,
        namespace=namespace,
        container_name="mqtt-roundtrip",
        command=args,
        image=image,
        sat_audience=sat_audience,
        trust_bundle_configmap=trust_bundle_configmap,
    )


def _broker_connection(broker_host: str, broker_port: int, qos: int) -> str:
    return (
        f"--host {shlex.quote(broker_host)} --port {broker_port} "
        f"--qos {qos} --cafile /var/run/certs/ca.crt "
        f"-D CONNECT authentication-method 'K8S-SAT' "
        f"-D CONNECT authentication-data "
        f"$(cat /var/run/secrets/tokens/broker-sat)"
    )


def probe_payload(nonce: str) -> str:
    """The message a probe publishes, marked so that a telemetry watch skips it."""
    return json.dumps({"siteopsProbe": nonce}, separators=(",", ":"))


def mqtt_asset_probe_pod_manifest(
    *,
    name: str,
    namespace: str,
    token: str,
    watches: tuple[tuple[str, str, str], ...],
    run_seconds: int,
    deadline_seconds: int,
    publishes: tuple[tuple[str, str, str], ...] = (),
    publish_until_seconds: int = 0,
    publish_seconds: int = 3,
) -> str:
    """Render one pod whose single MQTT client watches one exact topic per asset.

    A watch `(asset, topic, text)` prints `<token> <asset>` once, for the first message on
    `topic` whose payload holds `text`, or, with empty `text`, for the first nonempty payload
    without `siteopsProbe`, the key of every probe message. The shell reads the clock as `t0`
    just before the client starts, and the first subscription acknowledgement prints
    `ACKED <seconds since t0>`. With `publishes`, that acknowledgement also starts a loop that
    sends each `(asset, topic, payload)`, not retained, every `publish_seconds` until
    `publish_until_seconds` after `t0`. Each send has a `PUBLISH_LIMIT_SECONDS` timeout and
    prints `PUBLISHED <asset>` only when the broker acknowledged it without an error before
    the loop's end.

    Otherwise the log holds each acknowledgement line, `CONNECT` and `DISCONNECT` for each
    one the client sends, and `PROBE exit N` when the client ends by itself, or only
    `PROBE install-failed`. Payloads are matched in hexadecimal and never printed, and
    retained messages never count. Once an acknowledgement and every token are seen, the
    filter stops reading and stops the loop. The client then ends when it next prints, or at
    its `run_seconds` timer. The shell exits 0 on each of these paths, and Kubernetes ends the
    pod after `deadline_seconds`. Topics follow the safe input contract of
    `mqtt_subscriber_pod_manifest`.
    """
    connection = _broker_connection("aio-broker", 18883, 1)
    arms = ""
    for index, (asset, topic, text) in enumerate(watches):
        prefix = shlex.quote(f"{topic} ")
        if not text:
            arms += f"{prefix}*{b'siteopsProbe'.hex()}*) ;; "
        match = f"*{text.encode().hex()}*" if text else "?*"
        arms += (
            f'{prefix}{match}) [ -n "$seen{index}" ] || '
            f"{{ seen{index}=1; echo {shlex.quote(f'{token} {asset}')}; }};; "
        )
    sends = "".join(
        f"out=$(timeout {PUBLISH_LIMIT_SECONDS} mosquitto_pub {connection} "
        f"--topic {shlex.quote(topic)} --message {shlex.quote(payload)} 2>&1) && "
        f'[ -z "$out" ] && [ "$(date +%s)" -lt "$stop" ] && '
        f"echo {shlex.quote(f'PUBLISHED {asset}')}; "
        for asset, topic, payload in publishes
    )
    publisher = (
        f'stop=$((t0 + {publish_until_seconds})); while [ "$(date +%s)" -lt "$stop" ]; '
        f"do {sends}sleep {publish_seconds}; done & publisher=$!; "
    )
    args = (
        # The client prints its acknowledgement through stdio, which a pipe would hold until the
        # first message, so coreutils' `stdbuf` makes each line reach the filter when printed.
        "apk add --no-cache --quiet mosquitto-clients coreutils >/dev/null 2>&1 "
        "|| { echo 'PROBE install-failed'; exit 0; }; t0=$(date +%s); "
        f"{{ stdbuf -oL mosquitto_sub {connection} -d -R -k {KEEPALIVE_SECONDS} "
        f"-W {run_seconds} -F '%t %x' "
        + " ".join(f"--topic {shlex.quote(topic)}" for _, topic, _ in watches)
        + ' 2>/dev/null; echo "PROBE exit $?"; } | { while IFS= read -r line; do '
        "case \"$line\" in 'Subscribed (mid: '*) echo \"$line\"; [ -n \"$acked\" ] || "
        f'{{ acked=1; echo "ACKED $(($(date +%s) - t0))"; {publisher if publishes else ""}}};; '
        "'PROBE exit '*) echo \"$line\";; 'Client '*' sending CONNECT') echo CONNECT;; "
        f"'Client '*' sending DISCONNECT') echo DISCONNECT;; {arms}esac; "
        + " && ".join(['[ -n "$acked" ]', *(f'[ -n "$seen{i}" ]' for i in range(len(watches)))])
        + ' && break; done; [ -z "$publisher" ] || kill "$publisher" 2>/dev/null || true; }'
    )
    return _mqtt_client_pod_manifest(
        sa_name=name,
        pod_name=name,
        namespace=namespace,
        container_name=PROBE_CONTAINER,
        command=args,
        image="alpine:3.20",
        sat_audience="aio-internal",
        trust_bundle_configmap="azure-iot-operations-aio-ca-trust-bundle",
        active_deadline_seconds=deadline_seconds,
    )
