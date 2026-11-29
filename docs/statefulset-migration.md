# Migrating the PVCs to StatefulSet claim templates

This document accompanies the 14 apps converted from Deployment + `existingClaim: <app>`
to a StatefulSet whose `config` claim is created from a kopiur `Restore`.

## What changes

| | before | after |
|---|---|---|
| Workload | `Deployment` | `StatefulSet` |
| Config PVC | `PersistentVolumeClaim/<app>` | `PersistentVolumeClaim/config-<app>-0` |
| PVC source | bound in the past from `Restore/<app>` | **bound at creation** from `Restore/<app>` |
| Backup component | `kopiur/backup` (snapshots `<app>`) | `kopiur/statefulset` (snapshots `config-<app>-0`) |
| Claim size | unchanged (`plex` 200Gi, `radarr` 70Gi, …) | same sizes, taken from this cluster's PVCs |

The new claim does **not** adopt the old PVC. It is created fresh and populated by
kopiur from the latest snapshot of `Restore/<app>`.

## Why this is safe here

Every affected app already has a `SnapshotPolicy` with an hourly schedule, and at the
time of writing each had a snapshot under an hour old:

```
$ kubectl get snapshotpolicies -n default
NAME        LAST-SNAPSHOT   LAST-VERIFIED
plex        8m32s           6m16s
sonarr      ...
```

The `Restore/<app>` that the old PVC was originally created from is the same object
the new claim references, so the claim restores the **most recent** snapshot rather
than the old volume.

> Snapshots were previously unverified. `feat(kopiur): verify snapshots nightly` now
> runs a quick verification at 03:00 daily, so a snapshot that cannot be restored
> will surface instead of silently failing during this migration.

## Procedure

Do one app at a time. Use `sonarr` in the example; substitute each app.

### 1. Confirm a fresh snapshot exists

```sh
kubectl get snapshotpolicy sonarr -n default
# LAST-SNAPSHOT should be minutes old, not hours
```

If it is stale, wait for the next hourly run, or trigger one:

```sh
kubectl annotate snapshotpolicy sonarr -n default kopiur.home-operations.com/trigger="$(date +%s)" --overwrite
```

### 2. Scale down the old workload

```sh
kubectl scale deployment sonarr -n default --replicas=0
kubectl wait --for=delete pod -l app.kubernetes.io/name=sonarr -n default --timeout=120s
```

Scaling to zero **retains** the old PVC. Do not delete it yet.

### 3. Merge the change

Once merged, Flux replaces the Deployment with a StatefulSet. The old Deployment is
pruned; the old PVC is *not* (Flux does not own it), so if something goes wrong you can
revert the commit and scale the Deployment back up against the original volume.

### 4. Watch the claim bind

```sh
kubectl get pvc config-sonarr-0 -n default -w
# Pending -> Bound, then:
kubectl get restores -n default sonarr -w    # or watch the kopiur-restored pod
```

For `plex` this is a 200Gi restore and will take a while. Expect the pod to stay in
`ContainerCreating` until it completes.

### 5. Confirm the app came up with its data

```sh
kubectl get pod -l app.kubernetes.io/name=sonarr -n default
kubectl logs -l app.kubernetes.io/name=sonarr -n default --tail=20
```

Check the app's own UI — settings, indexers, tags should all be present. They were
snapshotted minutes earlier, so at most the last few minutes of changes are missing.

### 6. Remove the old PVC

Only after step 5 passes:

```sh
kubectl delete pvc sonarr -n default
```

### 7. Confirm backups moved to the new claim

The Kustomization now uses `kopiur/statefulset`, whose `SnapshotPolicy` targets
`${KOPIUR_CLAIM:=config}-${APP}-0`. Check the policy updated and a new snapshot lands:

```sh
kubectl get snapshotpolicy sonarr -n default -o yaml | grep -A3 sources:
kubectl get snapshotschedule sonarr -n default
```

## Rollback

Before step 6, rollback is cheap:

```sh
git revert <this-commit>
flux reconcile kustomization -n default sonarr --with-source
kubectl scale deployment sonarr -n default --replicas=1
```

The old PVC is untouched, so the Deployment rebinds to it.

After step 6 the old volume is gone and rollback means restoring again from the
snapshot — which is still available under `Restore/sonarr`.

## Controlling the rollout

The migration ships as **one commit**, so reverting is all-or-nothing. Flux also
reconciles every Kustomization on `main` as soon as it changes, which would start all
14 restores at once — including `plex`'s 200Gi.

Suspend the ones you are not ready for **before** merging:

```sh
for app in plex radarr home-assistant sonarr bazarr seerr thelounge atuin \
           agregarr autobrr qui qbittorrent prowlarr sabnzbd; do
  flux suspend kustomization -n default "$app"
done
```

Then merge, and resume them one at a time following the order below. `flux resume
kustomization -n default sonarr` will reconcile it immediately.

To keep a single app suspended after the merge:

```sh
flux suspend kustomization -n default plex
flux resume  kustomization -n default plex      # when ready
```

Suspending does not undo the commit; it only stops Flux from reconciling that
Kustomization. The old Deployment and its PVC stay exactly as they are until resumed.

## Order

Suggested, smallest first so any surprise surfaces cheaply:

1. `prowlarr`, `sabnzbd` (1Gi each)
2. `qui`, `qbittorrent` (2Gi)
3. `bazarr`, `seerr`, `thelounge`, `atuin`, `agregarr`, `autobrr` (5Gi)
4. `sonarr` (10Gi), `home-assistant` (10Gi)
5. `radarr` (70Gi)
6. `plex` (200Gi) — do this last and when you can tolerate extended downtime

## Not part of this change

- `home-assistant-mcp` became **stateless** (`config` is now an `emptyDir`) and no longer
  uses the backup component. Its old `home-assistant-mcp` PVC (1Gi) is orphaned; delete it
  once the MCP server is confirmed working.
- `recyclarr` upstream remains a **Deployment** and keeps `persistence.state`; it was not
  converted.
- `tautulli` is removed by a separate stacked PR.
- `zwave` and `slskd` are not deployed on this cluster.
