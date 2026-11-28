# 4PT — PS4 package manager

4PT is a native PlayStation 4 homebrew application built with the OpenOrbis PS4 Toolchain and yaml-cpp. It provides repository browsing, package search, download management, pause/resume, mirror fallback, and package installation.

## Current repository work

- Native C++ PS4 application; this is not a web app.
- The game catalogue is maintained under `catalog/ps4-games/`.
- The historical Mocha export contained **2,231 unique share URLs across 928 titles** (2,203 rows classified as games and 28 as updates). A Mocha share URL is a web share page, not necessarily a direct `.pkg` URL; it must not be treated as an installable package until the actual authorized package file is resolved and validated. Mocha's published Terms and Fair Use Policy also prohibit using share/permanent links or API download URLs at scale as a public hosting layer or unofficial CDN; therefore this app must use a hosting arrangement that Mocha explicitly permits, or your own authorized direct-download infrastructure.
- The extractor workflow is being hardened so a partial scrape cannot overwrite a complete catalogue.

Only publish packages and mirrors for which you hold the necessary distribution rights. Keep provenance and authorization records for each package source.

## Build

Requirements:

- OpenOrbis PS4 Toolchain installed and `OO_PS4_TOOLCHAIN` set.
- `clang`, `clang++`, `ld.lld`, OpenOrbis packaging tools, and yaml-cpp available to the build.
- The toolchain include and library directories must match the Makefile.

Build locally:

```sh
make package
```

The default `make` target is also safe and builds the PKG only. It does **not** copy files to another machine or trigger a remote install.

Clean generated build output:

```sh
make clean
```

Optional deployment is deliberately separate. It requires explicit values for `DEPLOY_SCP_TARGET`, `DEPLOY_INSTALL_URL`, and `DEPLOY_PACKAGE_URL`; inspect those destinations before running `make deploy`.

## Repository format

A repository uses a `repo.yml` file with a name and package entries. Each installable entry must point to a real, accessible PS4 `.pkg` file and include the correct package type. Optional `mirrors` can list alternate direct package URLs; the app can try them in order when a source fails.

Example:

```yaml
name: Authorized Homebrew
Example App:
  type: GAME
  pkgPath: https://example.org/releases/example-app.pkg
  mirrors:
    - https://mirror.example.org/example-app.pkg
```

Share-page URLs (including Mocha share URLs) are not direct package mirrors. Do not put them in `pkgPath` unless the endpoint actually serves the package bytes in a way supported by the PS4 HTTP downloader.

## Catalog extraction and validation

The workflow `.github/workflows/superpsx-extract.yml` runs the catalogue extractor and validates its output. It should reject unexpectedly small results rather than publish an incomplete catalogue. Run the Python tests locally with:

```sh
python -m py_compile scripts/scrape_superpsx_full_catalog.py
python -m unittest discover -s tests -p 'test_*.py'
```

## Project layout

- `src/view/`: PS4 UI views and navigation.
- `src/repository/`: repository and package metadata.
- `src/file/`: HTTP download and file management.
- `include/`: application headers.
- `assets/`, `sce_sys/`: UI assets and PS4 package metadata.
- `catalog/ps4-games/`: catalogue source and generated exports.
- `.github/workflows/`: CI and extraction workflows.

## License and attribution

Retain the upstream project's license and attribution notices when redistributing modified builds. Verify the licenses of bundled assets and third-party libraries separately.
