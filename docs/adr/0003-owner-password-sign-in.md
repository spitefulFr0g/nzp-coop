# 3. Owner password sign-in instead of proxy identity

Status: accepted

## Context

The original owner panel trusted a Tailscale identity header for one fixed account.
A generic image cannot know who the owner is or what proxy is in front.

## Decision

The owner signs in with a password on the owner port. `NZP_OWNER_PASSWORD[_FILE]`
is applied on every start; changing it replaces the owner session key, signing the
owner out. Without it, a password is generated once into the volume and
`nzp-ctl owner-password` prints it. Sign-in is CSRF- and Origin-checked and rate
limited by Nginx and the app. Identity headers grant nothing and are stripped.

## Consequences

- No dependency on any proxy or identity provider.
- Whoever can `docker exec` into the container can read a generated owner password;
  that is the same trust as controlling the container.
