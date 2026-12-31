# 7. One sign-in and a game picker; other games are optional add-ons

Status: accepted

## Context

The same group plays other browser games besides NZ:P, first of all Halo: Combat
Evolved, each on its own address with its own sign-in. The Halo engine is a
decompilation under AGPL-3.0 and needs maps from the owner's own disc. This
repository is public, MIT licensed and publishes images.

## Decision

- `/` on the player port is the game picker and each game's page has its own path
  (`/nzp/`). One player password and session cover all of them.
- `/socket` and `/api/*` stay where they were. The engine truncates server addresses at
  63 characters, so a longer socket path would refuse origins that work today.
- Lobbies are separate per game.
- A game whose files this project may not distribute is an optional add-on in its own
  containers, reached only through the main container's Nginx after its session check.
  Its engine source, patches and binaries, maps, screenshots and artwork never enter
  this repository, its image or its releases. The engine changes live in a separate fork
  and the owner builds the engine and supplies the game files.

## Consequences

- Bookmarks to the old launcher address now open the picker, one step from the lobby.
- An add-on that needs a secure context works only over HTTPS or on `localhost`; NZ:P
  keeps working over plain HTTP (ADR 2).
- "One image" (ADR 1) still describes NZ:P and the player site; add-ons are outside it.
