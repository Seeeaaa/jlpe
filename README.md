# JupyterLab Portable Environment
I created this Docker image to provide a consistent, fully configured JupyterLab environment across multiple machines.

## Features
- **Python version**: based on the official `python:3.14.x-slim-trixie` Docker image
- **Package manager**: [uv](https://github.com/astral-sh/uv)
- **Notebook IDE**: [JupyterLab](https://jupyterlab.readthedocs.io)
- **Libraries:** data manipulation, visualization, and machine learning
- **Automation:** dependency updates, digest-pinned base images, container smoke tests, and vulnerability scanning

### Versioning
The logical JLPE version uses `{python_version}+{image_variant}.{build_timestamp}`, where the timestamp is UTC to minute precision (`%Y%m%d%H%M`). Docker tags cannot contain `+`, so the `VERSION` file and Docker tags replace the first `+` with `-`: `3.14.10-slim-trixie.202612061840` means Python 3.14.10 on the `slim-trixie` Debian image, built at 18:40 UTC on 2026-12-06.

- The version is stamped automatically on each image-content push to main and embedded into the image as `/app/VERSION`. A manual `force_push=true` republish reuses the existing version.
- The `version` field in `pyproject.toml` is a static placeholder required by the `[project]` table schema; it does not carry the image version.
- Timestamped and commit-SHA tags identify versioned builds during normal automatic publishing. A manual `force_push=true` dispatch can rebuild and republish the same named tags. The `latest` and exact-Python-patch tags move after successful publishes.
- Top-level dependency versions are pinned in `pyproject.toml`; `uv.lock` records the exact resolved versions of every dependency, including transitive ones, so the same dependency files produce the same Python environment.

### Supported tags
|Tag|Meaning|Update behavior|
|-|-|-|
|`latest`|Current published main image|Moves after each successful publish|
|`<python-patch>`, for example `3.14.10`|Build for the stated CPython patch release|Moves when that patch release is published again|
|`<python-patch>-slim-trixie.<utc-timestamp>`|Timestamped JLPE version from `VERSION`|Identifies one version during normal automatic publishing; `force_push` can replace it|
|`<commit-sha>`|Build for a specific Git commit|Identifies one commit during normal automatic publishing; `force_push` can replace its content|

For a complete list of dependencies and their versions, refer to [`pyproject.toml`](https://github.com/Seeeaaa/jlpe/blob/main/pyproject.toml) and [`uv.lock`](https://github.com/Seeeaaa/jlpe/blob/main/uv.lock).

### Legacy tags
`lgbm_gpu` was an outdated Python 3.13 GPU-oriented image. It is not produced by the current build and publish pipeline.

## Automation and verification
GitHub Actions checks Python and uv base-image updates, refreshes transitive dependencies, evaluates dependency candidates, and tests Python minor-version migrations before opening the corresponding pull requests.

Every image build runs the library smoke suite, real Jupyter kernel execution, JupyterLab startup and kernelspec checks, and extension resolution checks. Trivy scans report vulnerabilities, while the Debian security-upgrade gate prevents publication when required system security updates are still pending.

A dependency-candidate PR opens only when the candidate resolves at upstream latest and its smoke test passes. A candidate that remains below latest because of requirements conflicts stays queued for the next nightly verification instead of producing an unusable PR.

## Usage
Containers run as root by default, so the current Jupyter command includes `--allow-root`. Keep the published host port bound to loopback unless you have separately configured authentication and network access.

### Pull image
```bash
docker pull vyxan/jlpe_image:<tag>
```

Example:
```bash
docker pull vyxan/jlpe_image:latest
```

Use a timestamped or commit-SHA tag for normal version or commit selection. Pin the image digest, for example `vyxan/jlpe_image@sha256:<digest>`, when byte-for-byte reproducibility is required: a manual `force_push=true` dispatch can rebuild and republish the same named tags with new content.

### Run container without mounts
```bash
docker run --rm -it --name jlpe -p 127.0.0.1:8888:8888 vyxan/jlpe_image:latest -c "jupyter lab --allow-root --no-browser --ip=0.0.0.0 --port=8888"
```

Open the URL shown in the terminal, including its generated token, for example `http://127.0.0.1:8888/lab?token=...`.

Stop the container with:
```bash
docker stop jlpe
```

The `--rm` flag removes it after stopping. The container entrypoint is `bash`; without a `-c` command, the container opens an interactive shell.

### Mounting directories and starting JupyterLab
Mount both a project directory and JupyterLab configuration ([located by default](https://jupyterlab.readthedocs.io/en/stable/user/directories.html#jupyterlab-user-settings-directory) at `$HOME/.jupyter`) to preserve notebooks and settings.

#### Windows
```powershell
docker run --rm -it --name jlpe -p 127.0.0.1:8888:8888 `
--mount type=bind,source=C:/project_directory,target=/app/project_directory `
--mount type=bind,source=C:/Users/<username>/.jupyter,target=/root/.jupyter `
vyxan/jlpe_image:<tag> -c "jupyter lab --allow-root --no-browser --ip=0.0.0.0 --port=8888"
```

#### Linux / macOS
```bash
docker run --rm -it --name jlpe -p 127.0.0.1:8888:8888 \
--mount type=bind,source=/path/to/project_directory,target=/app/project_directory \
--mount type=bind,source=/path/to/.jupyter,target=/root/.jupyter \
vyxan/jlpe_image:<tag> -c "jupyter lab --allow-root --no-browser --ip=0.0.0.0 --port=8888"
```

#### VS Code integration
Connect VS Code to the running server with the full URL printed by Jupyter, including the token. Keep the default XSRF protection enabled whenever your client version supports it.

The legacy flags `--IdentityProvider.token="" --ServerApp.disable_check_xsrf=True` weaken authentication and request protection. Avoid them unless your client cannot work otherwise, and never use them on a server reachable by other users or external networks.

## Links
[GitHub](https://github.com/Seeeaaa/jlpe)

[DockerHub](https://hub.docker.com/r/vyxan/jlpe_image)
