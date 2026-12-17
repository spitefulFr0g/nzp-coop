NZP Co-op for Linux x86-64 includes all 24 maps. Choose one method in a new directory with Docker and Compose installed. Neither method builds from source or contacts Archive.org.

**Online** — Download `compose.yaml`, then run the following command. Docker pulls the exact image for this release from GitHub Container Registry.

```sh
docker compose up -d
```

**Offline** — Download `nzp-coop-linux-amd64.tar.gz` and `SHA256SUMS`. Transfer both files to the host, then run these commands.

```sh
sha256sum --check --ignore-missing SHA256SUMS &&
tar -xzf nzp-coop-linux-amd64.tar.gz &&
cd nzp-coop &&
docker image load -i image.tar &&
docker compose up -d
```

For either method, run `docker compose exec nzp nzp-ctl owner-password` in the directory with `compose.yaml`. Open `http://localhost:8081` and press **Start**. Players use `http://localhost:8080`. Both ports are local by default. See the README for LAN settings and upgrades.

`env.example` is the optional settings template. The offline archive includes it as `.env.example`. The separate `nzp-coop-source.tar.gz` includes the engine, QuakeC, patch and build scripts.
