<h1 align="center">
  <img src="assets/branding/banner.png" alt="ComicForge — Engineered for comic collectors" width="960" />
</h1>

<p align="center">
  A self-hosted suite for managing, organizing, and optimizing digital comic libraries.
</p>

<p align="center">
  <a href="LICENSE"><img alt="License: PolyForm Noncommercial 1.0.0" src="https://img.shields.io/badge/license-PolyForm%20Noncommercial-orange" /></a>
  <img alt="Project status: v0.1.0 preview" src="https://img.shields.io/badge/status-v0.1.0%20preview-blueviolet" />
</p>

## About

ComicForge is a self-hosted, filesystem-first toolkit for collectors who want more control over their digital comic libraries. It is designed to make metadata management, archive optimization, library maintenance, and reading-list organization work together without locking collectors into a particular comic reader or download manager.

The project name is a nod to the spirit of invention: building better tools for problems worth solving.

## Quickstart

Run the `v0.1.0` preview container (built from `develop`) with Docker Compose:

```sh
mkdir -p config library
sudo chown 10001:10001 config
docker compose pull
docker compose up -d
```

1. Open `http://<your-host-or-nas>:8000` to verify backend readiness.
2. Read the generated administrator token from `./config/core/admin-token` on the host.
3. Open `http://<your-host-or-nas>:8000/settings`, unlock with the admin token, register your mounted `/library` path, and save.
4. Open `http://<your-host-or-nas>:8000/operations` to monitor cycles, review queues, and health endpoints.

ComicForge starts in **preview mode** with a read-only library mount (`/library:ro`) and retention **off** by default.

- **[Installation & Setup Guide](docs/setup-guide.md)** — Docker Compose, permissions, path mapping, admin unlock, integrations, webhooks, safe preview-to-write progression, and troubleshooting.
- **[Container Deployment](docs/deployment.md)** — Image channels (`preview` vs stable releases), NAS `PUID`/`PGID` permissions, backups, and rollback.
- **[Monitoring with Uptime Kuma](docs/monitoring-uptime-kuma.md)** — `/api/health/ready` and `/api/health/live` endpoints and monitor configuration.
- **[Runtime Settings Reference](docs/runtime-settings.md)** — Settings contract, external secret files (`COMICFORGE_SECRETS_DIR`), and security model.

## Modules

| Module | Purpose |
| --- | --- |
| <img src="assets/branding/icons/forgecore.svg" width="32" height="32" alt="" /> **ForgeCore** | Shared configuration, library inventory, archive I/O, durable jobs, and scheduling. |
| <img src="assets/branding/icons/forgetag.svg" width="32" height="32" alt="" /> **ForgeTag** | Comic metadata reconciliation, `ComicInfo.xml` tagging, and explicit ComicVine mapping. |
| <img src="assets/branding/icons/forgeoptimize.svg" width="32" height="32" alt="" /> **ForgeOptimize** | Image and archive optimization with quality and integrity checks (planned). |
| <img src="assets/branding/icons/forgeaudit.svg" width="32" height="32" alt="" /> **ForgeAudit** | Library integrity, duplicate/review reports, and opt-in retention. |
| <img src="assets/branding/icons/forgelists.svg" width="32" height="32" alt="" /> **ForgeLists** | Reading orders, collections, and CBL export (planned). |
| <img src="assets/branding/icons/forgesync.svg" width="32" height="32" alt="" /> **ForgeSync** | Optional integrations with readers and library managers (Kapowarr, Kavita, Discord). |

[View the branding kit and module artwork](assets/branding/README.md).

## Design principles

- **Filesystem-first:** your comic files belong to you.
- **Application-agnostic:** integrate with tools such as Kavita, Komga, and Kapowarr without requiring them.
- **Quality-first:** preserve artwork, page ordering, and metadata; verify archives before replacing originals.
- **Safe by default:** preview mode and read-only library mounts are the default; live writes, CBR source removal, and retention are explicit opt-in choices.
- **Self-hosted:** designed for local servers and NAS deployments (`linux/amd64` and `linux/arm64`).

## Project status

ComicForge is currently in **`v0.1.0` preview** on the `develop` branch, published to `ghcr.io/thef4tdaddy/comicforge-suite:preview`. Stable releases are published from `main` via GitHub Releases.

The single container serves both the FastAPI backend and the statically built Svelte 5 / SvelteKit frontend on port `8000` (no separate Node.js runtime in production). The frontend checks backend readiness via `/api/health/ready` and version via `/api/version`, and provides `/settings` and `/operations` interfaces protected by a local administrator token.

### Local development checks

Install dependencies and run the frontend checks from the `frontend` directory:

```sh
cd frontend
npm ci
npm run check
npm run lint
npm run format:check
npm test
npm run build
```

Start FastAPI at `http://127.0.0.1:8000` using the backend setup in [CONTRIBUTING.md](CONTRIBUTING.md). Run `npm run dev` in `frontend` in a separate terminal; Vite proxies `/api` to FastAPI in development and preview. For production, serve the static files in `frontend/build` and `/api` on the same origin.

## Contributing

Ideas, feedback, and pull requests are welcome. Use [GitHub Issues](https://github.com/thef4tdaddy/comicforge-suite/issues) to discuss proposed improvements or report problems.

## License

ComicForge is source-available under the [PolyForm Noncommercial License 1.0.0](LICENSE).

Personal and other permitted noncommercial use, modification, and sharing are welcome under the license terms. Commercial use and resale are not authorized unless separately permitted by the copyright holder or covered by a license exception.

ComicForge is an independent project and is not affiliated with any comic publisher or the applications it integrates with.
