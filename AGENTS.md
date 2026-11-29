# Working in this repository

- Prefer self-explaining code. Keep comments concise; add one when code is unusually clever or its intent is not obvious.
- Keep lines of code (LoC) low and changes focused. Every pull request is reviewed manually, and longer pull requests are less likely to be accepted, especially from newer contributors.
- Put unit tests under `tests/unit/`.
- Add a Towncrier news fragment for every user-visible change. Update relevant documentation when the change affects it, including setup or configuration examples and generated setup files.
- Do not change workflow files unless the pull request is dedicated to workflow changes. Unless a maintainer has pre-approved a workflow change or it is obvious, workflow changes are unlikely to be accepted.
- Keep each pull request to a single database migration; consolidate migrations when needed.
