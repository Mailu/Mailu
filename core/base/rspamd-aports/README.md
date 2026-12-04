# Alpine Rspamd backport

This directory adds the librdns TXT parsing and name-length fix to Alpine's
Rspamd package recipe. `rspamd-package-build` in `core/base/Dockerfile` applies
the recipe delta and builds signed APKs with Alpine `abuild`. The `rspamd-apks`
stage exports those APKs and their public key for the antispam image to install.

The recipe is pinned to aports commit
`9d9c124fde0435b175731dd3170ee4899f810718` on Alpine's `3.20-stable` branch.
That matches the Alpine 3.20 base used by this Mailu release and provides
Rspamd 3.8.4.
