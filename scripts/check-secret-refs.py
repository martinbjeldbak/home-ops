#!/usr/bin/env -S uv run --quiet --script
# /// script
# dependencies = ["pyyaml"]
# ///
"""Fail on Secret references that cannot resolve.

Three outages came from this class of mistake: an envFrom left pointing at
an ExternalSecret that a PR deleted (#3361, Home Assistant would not
start), a valuesFrom key the target ExternalSecret never templated
(authentik's secret_key), and Secret keys named differently from the
variables an app reads.

This walks the tree statically: collect every Secret the repo declares,
then check each Secret reference in a HelmRelease or pod spec against it.
A reference that cannot be resolved is an error unless it is allowlisted,
which is only for Secrets created by an operator rather than a manifest.

Usage: uv run ./scripts/check-secret-refs.py [--verbose]
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any, Iterator

import yaml


class TolerantLoader(yaml.SafeLoader):
    """SafeLoader that ignores unknown tags such as authentik's !Find."""


TolerantLoader.add_multi_constructor("!", lambda loader, suffix, node: None)

ANCHOR = re.compile(r"&([A-Za-z_][\w.-]*)")


def drop_duplicate_anchors(text: str) -> str:
    """Keep the first declaration of each anchor, drop later ones.

    Re-declaring an anchor is valid to Kubernetes but rejected by PyYAML.
    Dropping only the repeat keeps aliases resolving to the first value,
    which is what they meant.
    """
    seen: set[str] = set()
    out: list[str] = []
    last = 0
    for match in ANCHOR.finditer(text):
        out.append(text[last:match.start()])
        if match.group(1) not in seen:
            seen.add(match.group(1))
            out.append(match.group(0))
        last = match.end()
    out.append(text[last:])
    return "".join(out)

ROOT = Path(__file__).resolve().parent.parent
KUBERNETES = ROOT / "kubernetes"

# Secrets created by operators or controllers rather than by a manifest
# here. Keep this list small and justified per entry.
ALLOWED_UNMANAGED = {
    # CloudNativePG
    "authentik-postgres-owner",
    "dawarich-postgres-owner",
    "immich-postgres-owner",
    "paperless-postgres-owner",
    "romm-postgres-owner",
    "authentik-postgres-app",
    "dawarich-postgres-app",
    "immich-postgres-app",
    "paperless-postgres-app",
    "romm-postgres-app",
    # cert-manager issued TLS
    "martinbjeldbak-com-tls",
    # written by flux-operator for its own metrics
    "flux-metrics-configmap",
}

RELEASE_NAME = "{{ .Release.Name }}"


def load_yaml(path: Path) -> list[Any]:
    text = path.read_text()
    try:
        return list(yaml.load_all(text, Loader=TolerantLoader))
    except yaml.YAMLError:
        try:
            return list(yaml.load_all(drop_duplicate_anchors(text), Loader=TolerantLoader))
        except yaml.YAMLError as exc:
            print(f"{path.relative_to(ROOT)}: could not parse: {exc}", file=sys.stderr)
            return []


def secret_refs(node: Any) -> Iterator[dict]:
    """Yield every secretRef / secretName mapping in a document."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "secretRef" and isinstance(value, dict):
                yield value
            elif key == "secretKeyRef" and isinstance(value, dict):
                yield value
            elif key == "secretName" and isinstance(value, str):
                yield {"name": value}
            yield from secret_refs(value)
    elif isinstance(node, list):
        for item in node:
            yield from secret_refs(item)


def main() -> int:
    verbose = "--verbose" in sys.argv

    generators: dict[str, list[str]] = {}
    secrets: dict[str, set[str] | None] = {}
    external_secrets: list[dict] = []
    helm_releases: list[dict] = []
    pod_specs: list[tuple[str, dict]] = []

    for path in sorted(KUBERNETES.rglob("*.yaml")):
        for doc in load_yaml(path):
            if not isinstance(doc, dict):
                continue
            kind = doc.get("kind")
            name = (doc.get("metadata") or {}).get("name")
            spec = doc.get("spec") or {}
            if not name:
                continue
            if kind == "Password":
                generators[name] = spec.get("secretKeys") or []
            elif kind == "ExternalSecret":
                external_secrets.append(doc)
            elif kind == "HelmRelease":
                helm_releases.append(doc)
            elif kind in ("Secret", "SealedSecret"):
                secrets.setdefault(name, None)  # exists, keys unknown
            elif kind in ("Deployment", "StatefulSet", "DaemonSet", "Job"):
                if (spec.get("template") or {}).get("spec"):
                    pod_specs.append((f"{kind}/{name}", spec["template"]["spec"]))
            elif kind == "CronJob":
                job = (((spec.get("jobTemplate") or {}).get("spec") or {})
                       .get("template") or {}).get("spec")
                if job:
                    pod_specs.append((f"{kind}/{name}", job))

    for es in external_secrets:
        name = es["metadata"]["name"]
        spec = es.get("spec") or {}
        target = (spec.get("target") or {}).get("name") or name
        template_data = ((spec.get("target") or {}).get("template") or {}).get("data") or {}

        if template_data:
            secrets[target] = set(template_data)
            continue

        generated = False
        for source in spec.get("dataFrom") or []:
            ref = ((source or {}).get("sourceRef") or {}).get("generatorRef") or {}
            if ref.get("kind") == "Password":
                secrets[target] = set(generators.get(ref.get("name"), []))
                generated = True
        if not generated:
            # Extracts whole items with no template: the key set is whatever
            # those items happen to hold, so it cannot be checked statically.
            secrets.setdefault(target, None)

    errors: list[str] = []
    unmanaged: list[str] = []

    def check(secret_name: str, key: str | None, where: str) -> None:
        if secret_name in ALLOWED_UNMANAGED or "*" in secret_name:
            return
        if secret_name not in secrets:
            unmanaged.append(f"{where}: Secret {secret_name} is not declared in this repo")
            return
        keys = secrets[secret_name]
        if not key or keys is None:
            return
        if key not in keys:
            errors.append(
                f"{where}: Secret {secret_name} has no key {key!r} "
                f"(it provides {', '.join(sorted(keys)) or 'nothing'})"
            )

    for name, spec in pod_specs:
        for container in (spec.get("containers") or []) + (spec.get("initContainers") or []):
            cname = container.get("name")
            for source in container.get("envFrom") or []:
                ref = (source or {}).get("secretRef") or {}
                if ref.get("name"):
                    check(ref["name"], None, f"{name}/{cname}")
            for entry in container.get("env") or []:
                ref = ((entry or {}).get("valueFrom") or {}).get("secretKeyRef") or {}
                if ref.get("name"):
                    check(ref["name"], ref.get("key"), f"{name}/{cname}")
        for volume in spec.get("volumes") or []:
            ref = ((volume or {}).get("secret") or {})
            if ref.get("secretName"):
                check(ref["secretName"], None, f"{name}/volume/{volume.get('name')}")

    for release in helm_releases:
        name = release["metadata"]["name"]
        spec = release.get("spec") or {}

        for source in spec.get("valuesFrom") or []:
            if not source.get("name"):
                continue
            resolved = str(source["name"]).replace(RELEASE_NAME, name)
            check(resolved, source.get("valuesKey"), f"HelmRelease/{name}.valuesFrom")

        for ref in secret_refs(spec.get("values")):
            if ref.get("name"):
                resolved = str(ref["name"]).replace(RELEASE_NAME, name)
                check(resolved, ref.get("key"), f"HelmRelease/{name}")

    if verbose:
        for secret, keys in sorted(secrets.items()):
            print(f"  {secret}: {'unknown' if keys is None else ', '.join(sorted(keys))}")

    # An unmanaged reference is how #3361 broke: the ExternalSecret was
    # deleted and the envFrom stayed behind. Anything genuinely created by an
    # operator belongs in ALLOWED_UNMANAGED instead.
    for line in unmanaged:
        print(f"error: {line} (add it to ALLOWED_UNMANAGED if an operator creates it)",
              file=sys.stderr)
    for line in errors:
        print(f"error: {line}", file=sys.stderr)

    failures = len(errors) + len(unmanaged)
    if failures:
        print(f"\n{failures} unresolvable Secret reference(s).", file=sys.stderr)
        return 1

    print(f"ok: {len(secrets)} declared Secrets, all references resolve.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
