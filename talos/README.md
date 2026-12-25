# Talos

This directory holds the [Talos Linux](https://www.talos.dev) machine configuration for the cluster.
Patches of several YAML documents build the configuration in layers. Nothing applies this directory
automatically. Tasks render the configuration on demand, and `talosctl` pushes it to the nodes.

## Layout

| Path                           | Purpose                                                                   |
| ------------------------------ | ------------------------------------------------------------------------- |
| `cluster.yaml.j2`              | Documents applied to every node                                           |
| `controlplane.yaml.j2`         | Control-plane-only documents, including `machine.type`                    |
| `workers.yaml.j2`              | Worker-only documents (does not exist yet; created with the first worker) |
| `nodes/<role>/<node>.yaml.j2`  | Per-node documents (zone)                                                 |
| `schematic.yaml.j2`            | Shared [Image Factory](https://factory.talos.dev) schematic               |
| `schematics/<node>.yaml.j2`    | Optional per-node schematic override                                      |
| `secrets.yaml.j2`              | The secrets bundle, assembled from 1Password at render time               |
| `mise.toml`                    | Tasks (`mise run //talos:...`)                                            |

## Rendering

`mise run //talos:render-config <node>` builds the final machine configuration in three layers:

```
talosctl machineconfig patch <(cluster.yaml.j2) \
    -p @<(controlplane.yaml.j2 | workers.yaml.j2) \
    -p @<(nodes/<role>/<node>.yaml.j2)
```

Each layer passes through `minijinja-cli` before `talosctl` merges the layers. The task passes the
schematic ID and the node name as `-D` defines, and hands the secrets bundle to the templates on
stdin. `talosctl` merges each later patch into the earlier layers with a strategic merge. It
deep-merges documents that have the same kind and name, and it appends new documents.

The directory of a node file is the single source of truth for the role of the node. The task
chooses the role patch from the `nodes/<role>/` directory that contains the node file. The role
patch sets `machine.type`, and the node file does not. As a result, a node cannot claim one role by
filename and a different role by content.

This repository holds no secrets. `secrets.yaml.j2` names the fields of the `talos` item in the
`kubernetes` vault, and `mise run //talos:secrets` renders it through `op inject` into the same
bundle shape that `talosctl gen secrets` writes. The templates read it by key path, for example
`{{ certs.os.crt }}`. Rendering therefore needs an unlocked 1Password CLI; CI is unaffected because
its validation generates a throwaway bundle of its own.

## Add a node

1. Add `nodes/<role>/<node>.yaml.j2`. The file carries the node's hardware documents (link aliases,
   bond, VLANs, disk selector) and its zone label. The hostname comes from the node name through
   `cluster.yaml.j2`, so the file does not set it.
2. Run `mise run //talos:render-config <node>` and check the result, then
   `mise run //talos:apply-node <node>`.

## Schematics

The schematic defines the Image Factory build: the system extensions and the kernel arguments. The
hidden `//talos:schematic-id` task sends the schematic to the factory with a POST request. The
factory returns an ID that it derives from the content. The templates put this ID in the installer
image of the `UnattendedInstallConfig` document. The `download-image` and `upgrade-node` tasks use
the same ID.

The task resolves the schematic for each node. If `schematics/<node>.yaml.j2` exists, the task uses
it. If not, the task uses the shared `schematic.yaml.j2`. An override is a complete file, not a list
of differences. Overrides are for nodes with hardware that differs from the other nodes. No
overrides exist today.

## Gotchas

- `machine.ca` merges as one unit of certificate and key. A patch that supplies only `key` blanks
  `crt`. For this reason, `controlplane.yaml.j2` repeats the `crt` reference next to the key.
- The secrets bundle holds certificates and keys as base64 (the v1alpha1 format), but the CA and
  service account documents take PEM. When `talosctl` parses the patch, the YAML `!!binary` tag
  decodes the base64.
- A 1Password field that no template names is invisible here. If a key path is wrong, the
  `minijinja-cli` error prints the first 100 characters of the secret values near that line, so
  treat that message as sensitive.
- The render of a worker fails until `workers.yaml.j2` and `nodes/workers/` exist. For the first
  worker, create `nodes/workers/<node>.yaml.j2` and `workers.yaml.j2`. `workers.yaml.j2` needs
  `machine: { type: worker }` and a `KubeAPIServerCAConfig` that lists the cluster CA certificate
  under `acceptedCAs`.
- Talos deletes every directory in `/etc/cri/conf.d/hosts` that it did not create, so a mirror
  configuration written there by something else does not survive a reboot. The registry mirrors for
  spegel are `RegistryMirrorConfig` documents in `cluster.yaml.j2`, and spegel runs with
  `containerdMirrorAdd: false` so it does not write its own.
- `talosctl` must be at least as new as the node's config format: the 1.15 machine config documents
  are rejected by a 1.14 client with `not registered`. CI pins `TALOS_VERSION` and
  `MINIJINJA_VERSION` for this reason; locally, put matching `talosctl` and `minijinja-cli` on your
  PATH.

## Common tasks

```sh
mise run //talos:render-config <node>        # render a node's full machine config to stdout
mise run //talos:apply-node <node>           # render and apply (talosctl apply-config)
mise run //talos:upgrade-node <node>         # upgrade Talos using the node's schematic image
mise run //talos:upgrade-k8s <version>       # upgrade Kubernetes across the cluster
mise run //talos:validate                    # validate every node's config with a generated secrets bundle
mise run //talos:download-image <version>    # fetch a metal ISO from the Image Factory
mise run //talos:gen-talosconfig             # write a talosconfig from the secrets bundle
```

`//talos:validate` generates its own secrets bundle, so it runs in CI (`.github/workflows/ci.yaml`)
and never touches 1Password.

After a refactor of these templates, diff the rendered output before and after. Then make sure that
`render-config <node> | talosctl -n <node> apply-config -f /dev/stdin --dry-run` reports
"No changes." on every node.
