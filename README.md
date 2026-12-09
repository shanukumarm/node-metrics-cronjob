# Node Metrics CronJob

An educational Kubernetes example that collects a small snapshot from each ready node exporter every minute. It writes timestamped reports and per-node CPU baselines to a persistent volume. This is not a replacement for Prometheus: it has no query API, long-term time-series database, dashboards, or alerting.

## What it collects

- **CPU utilization:** change in the cumulative CPU counters since the prior successful scrape of that node. The first report for a node says `warming up`; a reboot, counter reset, or CPU topology change also starts a new baseline.
- **Memory usage:** `MemTotal - MemAvailable`, which accounts for memory the kernel can reclaim.
- **Root filesystem usage:** root mount size minus available bytes. The collector selects `mountpoint="/"`, not a temporary filesystem.
- **Node identity and scrape time:** every report includes the exporter-reported node name and UTC time.

The exporter Service is headless, so its DNS records expose the ready exporter pod IPs. The collector resolves those addresses and scrapes each one directly. A failed endpoint or missing required metric fails the whole Job; it does not write a partial report. Kubernetes documents [headless Service endpoint DNS](https://kubernetes.io/docs/concepts/services-networking/service/#headless-services).

Reports are stored under `/metrics` and pruned after seven days by default. CPU baseline state is kept in `/metrics/.state` so a later Job can calculate the interval. The volume uses a cluster StorageClass rather than a node-local `hostPath`.

## Build the collector image

Build and publish the image before applying the collector manifests. The manifests refer to `shanukumarm/node-metric-collector:0.0.5`.

```sh
docker build -t shanukumarm/node-metric-collector:0.0.5 .
docker push shanukumarm/node-metric-collector:0.0.5
```

## Deploy with Kustomize

Apply the exporter first, then choose **one** of the collector deployment options (Kustomize or Helm):

```sh
kubectl apply -k node-exporter/
kubectl apply -k node-metric-collector/
```

The PVC requests 1 GiB from the cluster's default StorageClass. Set `storageClassName` in `node-metric-collector/persistentvolumeclaim.yaml` if the cluster needs a specific class. The volume must support `ReadWriteOnce` and Kubernetes must be able to mount it with group ID `10001` for the non-root collector.

## Deploy the collector with Helm

After applying the exporter, install the chart in the `monitoring` namespace:

```sh
helm upgrade --install node-metrics-collector ./node-metric-collector-helm \
  --namespace monitoring --create-namespace
```

The chart uses the default StorageClass when `storage.storageClassName` is empty. Configure the storage class, capacity, schedule, retention, image, or exporter service with Helm values. Do not install both collector options at once; that would create duplicate collectors and separate report volumes.

## Local validation

The collector's parser and calculations use Python's standard library. Run the fixture tests with:

```sh
python3 -m unittest discover -s tests -v
```

The collector itself expects to run inside a cluster where `NODE_EXPORTER_SERVICE` resolves to the headless exporter Service. It can be configured with `NODE_EXPORTER_SERVICE`, `NODE_EXPORTER_PORT`, `SCRAPE_TIMEOUT_SECONDS`, `METRICS_DIR`, and `METRICS_RETENTION_DAYS`.

## Security and operational notes

- The node exporter runs without host networking or host PID access. It mounts host `/proc`, `/sys`, and `/` read-only and sets `--path.rootfs` so filesystem metrics refer to the host root, following the [node-exporter container guidance](https://github.com/prometheus/node_exporter#docker).
- The included NetworkPolicy allows exporter traffic from collector pods in the `monitoring` namespace. Enforcement requires a [network plugin that supports NetworkPolicy](https://kubernetes.io/docs/concepts/services-networking/network-policies/). The node exporter still exposes sensitive host inventory to permitted in-cluster clients; keep the Service private.
- The DaemonSet uses hostPath mounts and may be rejected by restrictive Pod Security policies. Review the policy and allow the required read-only host mounts before deploying.
- The scrape only covers ready exporter endpoints returned by cluster DNS. A cluster with many endpoints or unusual DNS behavior should use Prometheus Kubernetes service discovery instead.
- The image tag is immutable by convention in this repository. Publish the image before deploying a commit that changes its tag.

## Repository layout

- `node-exporter/`: node-exporter DaemonSet, headless Service, and ingress NetworkPolicy.
- `node-metric-collector/`: Kustomize CronJob and dynamically provisioned PVC.
- `node-metric-collector-helm/`: Helm chart for the collector CronJob and PVC.
- `node_metric_collector.py`: standard-library collector implementation.
