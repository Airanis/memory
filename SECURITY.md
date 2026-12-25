# Security

Found a vulnerability? Please report it privately, not in a public issue:
[report a vulnerability](https://github.com/Airanis/memory/security/advisories/new) (a GitHub account is needed).

Say which version you use, how to reproduce the problem and what it allows. Never include real secrets, API keys or
private conversations.

Airanis is a free project maintained in spare time: there is no guaranteed delay and no reward, but reports are read
and taken seriously. Only the latest version receives fixes.

## What the image is made of

The base image is pinned by its digest, and the Python packages by version and SHA-256 (`requirements.lock`, written by
`tools/lock.sh` from `requirements.txt`). Every change, and every Monday, GitHub looks for known vulnerabilities in the
packages and the image, and for secrets in the commits. From version 0.3, each published image carries its list of components (SBOM):

    docker buildx imagetools inspect ghcr.io/airanis/memory:0.3 --format '{{ json .SBOM }}'
