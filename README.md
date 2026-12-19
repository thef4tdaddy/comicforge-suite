<h1 align="center">
  <img src="assets/branding/banner.png" alt="ComicForge — Engineered for comic collectors" width="960" />
</h1>

<p align="center">
  A self-hosted suite for managing, organizing, and optimizing digital comic libraries.
</p>

<p align="center">
  <a href="LICENSE"><img alt="License: PolyForm Noncommercial 1.0.0" src="https://img.shields.io/badge/license-PolyForm%20Noncommercial-orange" /></a>
  <img alt="Project status: early planning" src="https://img.shields.io/badge/status-early%20planning-blueviolet" />
</p>

## About

ComicForge is a planned toolkit for collectors who want more control over their digital comic libraries. Its goal is to make metadata management, archive optimization, library maintenance, and reading-list organization work together without locking collectors into a particular comic reader or download manager.

The project name is a nod to the spirit of invention: building better tools for problems worth solving.

## Planned modules

| Module | Purpose |
| --- | --- |
| <img src="assets/branding/icons/forgecore.svg" width="32" height="32" alt="" /> **ForgeCore** | Shared configuration, job management, and processing infrastructure. |
| <img src="assets/branding/icons/forgetag.svg" width="32" height="32" alt="" /> **ForgeTag** | Comic metadata reconciliation, archive tagging, and ComicVine mapping. |
| <img src="assets/branding/icons/forgeoptimize.svg" width="32" height="32" alt="" /> **ForgeOptimize** | Intelligent image and archive compression with quality and integrity checks. |
| <img src="assets/branding/icons/forgeaudit.svg" width="32" height="32" alt="" /> **ForgeAudit** | Library health, duplicates, and metadata consistency. |
| <img src="assets/branding/icons/forgelists.svg" width="32" height="32" alt="" /> **ForgeLists** | Reading orders, collections, and CBL export. |
| <img src="assets/branding/icons/forgesync.svg" width="32" height="32" alt="" /> **ForgeSync** | Optional integrations with readers and library managers. |

[View the branding kit and module artwork](assets/branding/README.md).

ForgeTag and ForgeOptimize are the initial priorities. Other modules are proposed and may change as development progresses.

## Design principles

- **Filesystem-first:** your comic files belong to you.
- **Application-agnostic:** integrate with tools such as Kavita, Komga, and Kapowarr without requiring them.
- **Quality-first:** preserve artwork, page ordering, and metadata; verify archives before replacing originals.
- **Automation-friendly:** use configurable, portable JSON processing flows.
- **Self-hosted:** designed with local servers and NAS deployments in mind.

## Project status

ComicForge is in its initial planning stage. There is not yet an installable release.

The intended technology stack is Python, FastAPI, and SvelteKit with TypeScript. Implementation details and compatibility will be documented as development progresses.

## Contributing

Ideas, feedback, and pull requests are welcome. Use [GitHub Issues](https://github.com/thef4tdaddy/comicforge-suite/issues) to discuss proposed improvements or report problems.

## License

ComicForge is source-available under the [PolyForm Noncommercial License 1.0.0](LICENSE).

Personal and other permitted noncommercial use, modification, and sharing are welcome under the license terms. Commercial use and resale are not authorized unless separately permitted by the copyright holder or covered by a license exception.

ComicForge is an independent project and is not affiliated with any comic publisher or the applications it plans to integrate with.
