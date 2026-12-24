# Engineering recovery worker: deployment

`app.engineering_worker` guarantees progress for engineering analyses and governed executions. The API only schedules a
best-effort immediate advance. This worker resumes every running workflow from its durable, hash-chained history after
any crash, and memoised activities are not executed twice. Without it, a run whose API process died stays `running`.

Owner decision (2026-12-24): the worker is deployed with access to the host Docker daemon. It needs that access to start
the hardened sandbox containers.

## Enable

The service is opt-in: a default `up` does not start it.

```bash
docker compose --profile engineering up -d engineering-worker      # also starts engineering-ollama
# HA: docker compose -f docker-compose.app-ha.yml --profile engineering up -d engineering-worker
```

Required variables (root `.env`):

| Variable | Meaning |
|---|---|
| `AURORA_DOCKER_SOCKET_GID` | Group id that owns `/var/run/docker.sock` on the host (`stat -c %g /var/run/docker.sock`). |
| `AURORA_ENGINEERING_WORKSPACE_DIR` | Absolute host path for the isolated checkouts. It is mounted at the same path inside the worker, because the daemon resolves sandbox bind mounts on the host. |
| `AURORA_ENGINEERING_REPOS_DIR` | Absolute host path of the registered repositories (`AURORA_REPO_ROOTS` must point inside it). Mounted read-only. |
| `AURORA_OLLAMA_IMAGE` | The ollama image, pinned by digest (`ollama/ollama@sha256:...`). |
| `AURORA_OLLAMA_MODELS_DIR` | Host directory with the pre-provisioned models (the worker never pulls models). |

Build-time: pin the Docker CLI image, for example `--build-arg DOCKER_CLI_IMAGE=docker@sha256:<digest>`. The sandbox
image must already be present on the host, because the runner uses `--pull=never`.

## Security model

- **The Docker socket is root-equivalent on the host.** A compromise of this worker is a compromise of the host. That is
  the accepted risk of this decision.
  - The socket is mounted only into `engineering-worker`. The API image has no Docker CLI, and
    `test_engineering_worker_deployment.py` enforces both points.
  - Prefer a dedicated execution host or VM that runs nothing else.
- The worker container drops every capability (`cap_drop: ALL`) and sets `no-new-privileges`. It has a read-only root
  filesystem with a 64 MB `/tmp`, runs as user `app`, publishes no ports and is not privileged.
- The repositories are mounted read-only. Only the workspace directory is writable.
- The local model is reached on loopback, which the configuration validates. The worker shares the network namespace of
  `engineering-ollama`, and ollama listens on `127.0.0.1` only, so the model is not reachable from the compose networks.
  The model container gets no other network role.
- Every sandbox the worker starts keeps the Phase 5 hardening:
  - `--network=none`, a read-only root filesystem, `cap-drop ALL` and `no-new-privileges`;
  - a pids/memory/cpu limit, user 65532, and a digest-pinned image with `--pull=never`;
  - `--log-driver=none`, the `fsize` ulimit, bounded output, and the workspace guard.
- The Emergency Stop is checked before every workflow step.
- Activity leases outlive each activity's worst case (Phase 6), so a second worker cannot re-run a running activity.

## Alternatives not chosen now

- Rootless Docker or Podman on a dedicated user, which narrows the host impact.
- Docker-in-Docker on a separate execution host.
- A remote sandbox runner reached through an authenticated API.

Any of these can replace the socket mount without changing the worker code, because `AURORA_ENGINEERING_DOCKER` names
the CLI.
