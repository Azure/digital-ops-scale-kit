"""Expected Arc extension settings after aio-upgrade updates an extension.

The update merges settings additively: it keeps every key the extension has,
adds derived keys only when they are missing, and then writes the AIO
release's settings and the Site's overrides, the Site's last. Live tests and
the offline writer snapshot both check a result with these helpers.
"""

from collections.abc import Iterable, Mapping

AIO_2026_03_API_ADDITIONS = {
    "connectors.values.securityPki.applicationUri",
}
AIO_SECURITY_PKI_SUBJECT_NAME_ADDITIONS = {
    "connectors.values.securityPki.subjectName",
}
AIO_2608_RELEASE_ADDITIONS = {
    "dataFlows.values.wasmGraphController.mqttBroker.caCertConfigMapRef",
    "dataFlows.values.wasmGraphController.mqttBroker.caCertFileName",
}


def derived_aio_settings(aio_api_version: str, extension_configuration: Mapping) -> set[str]:
    """AIO settings the update derives from the cluster and adds only when missing."""
    derived: set[str] = set()
    if aio_api_version in {"2026-03-01", "2026-07-01", "2026-10-01"}:
        derived |= AIO_2026_03_API_ADDITIONS
    if aio_api_version in {"2026-07-01", "2026-10-01"} or extension_configuration.get("securityPkiSubjectName"):
        derived |= AIO_SECURITY_PKI_SUBJECT_NAME_ADDITIONS
    if extension_configuration.get("wasmGraphControllerMqttTrust"):
        derived |= AIO_2608_RELEASE_ADDITIONS
    return derived


def release_and_site_settings(release: Mapping[str, str], site: Mapping[str, str]) -> dict[str, str]:
    """The keys an update sets and their values. A Site override wins over the release."""
    return {**release, **site}


def assert_settings_after_update(
    *,
    name: str,
    component: str,
    pre: Mapping[str, str],
    post: Mapping[str, str],
    applied: Mapping[str, str],
    added_when_missing: Iterable[str] = (),
) -> None:
    """Check an extension's settings against the update's merge.

    `applied` maps each key the update sets to its value, from
    `release_and_site_settings`. Every other key keeps its earlier value.
    `added_when_missing` names derived keys that the update writes only when
    the extension lacks them, the only other keys that may appear.
    """
    for key, value in pre.items():
        if key not in applied:
            assert post.get(key) == value, (
                f"Site '{name}': {component} setting {key!r} is {post.get(key)!r} after the update, "
                f"expected its earlier value {value!r}."
            )
    for key, value in applied.items():
        assert post.get(key) == value, (
            f"Site '{name}': {component} setting {key!r} is {post.get(key)!r} after the update, "
            f"expected the release or Site value {value!r}."
        )
    unexpected = set(post) - set(pre) - set(applied) - set(added_when_missing)
    assert not unexpected, (
        f"Site '{name}': {component} update added unexpected settings {sorted(unexpected)}."
    )
