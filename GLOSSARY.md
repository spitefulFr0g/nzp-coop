# NZP Co-op

A private, browser-played Nazi Zombies: Portable co-op server for a group of friends, reached through a password-protected launcher page.

## Language

**Game picker**:
The first page after signing in, where a player chooses which game to go to. Each game has its own lobby; joining one says nothing about the others.
_Avoid_: Landing page, hub, home, portal

**Lobby**:
Everyone with the launcher open, each either gathering for the next match or in the match that's running. Going into a match doesn't take a player out of the lobby or cost them their place in it.
_Avoid_: Queue, waiting list, pregame

**Match**:
One stretch of play on the game server, from the first player spawning on an empty server until Game Over or the last player leaving.
_Avoid_: Game, session, round

**Game Over**:
The moment every player in the match is down, or the players reach the map's ending. It ends the match, and its players go back to the lobby.
_Avoid_: Match end, wipe, death

**Down**:
A player knocked to the ground by zombies; a teammate can revive them until they bleed out.
_Avoid_: Death, knocked out, dead

**Bleed out**:
A down player not revived in time; they sit out the rest of the round and come back at the start of the next one.
_Avoid_: Death, respawn

**Host**:
The player who has been in the lobby longest; when they leave, the next-longest becomes host.
_Avoid_: Owner, leader, admin

**Ready**:
A lobby player who has said they're set to start; their game files may still be downloading.
_Avoid_: Loaded, waiting

**Start signal**:
The lobby's decision to start the next match: everyone gathering being Ready, or the host's Start now. It opens the ballot when the next match's map isn't chosen yet, and leads to the countdown. It ends when anyone turns Ready off, when an everyone-Ready signal stops holding (a newcomer, say), or when the game server stops being up, except through a restart the lobby asked for itself.
_Avoid_: Start intent, trigger

**Ballot**:
The seven-second vote between two random co-op maps that a start signal opens when the next match's map isn't chosen yet. Everyone gathering has one vote they can change until it closes; the most votes win and a tie is drawn at random. The winner stays the next match's map until that match starts, even if Ready is turned off (the game server stopping, other than for a restart the lobby asked for, drops it); the host's own choice ends it or replaces its winner.
_Avoid_: Poll, map vote, election

**Countdown**:
The short wait after a start signal and before its Ready players connect. It begins only once the server runs the next match's map (the ballot's winner or the host's choice); a choice made during it keeps its deadline, and the players connect once the map is ready. It is called off with its start signal; a restart the lobby asked for keeps its deadline, and the players connect once the server is back.
_Avoid_: Timer, pregame

**Drop in**:
Joining a match that's already running.
_Avoid_: Late join, rejoin, spectate

**Join line**:
The order in which lobby players connect to the game server, one at a time. When a match starts, the first player goes in alone and the rest follow once they're in; anyone dropping in meanwhile waits their turn.
_Avoid_: Queue, waiting list, stagger

**Owner**:
The person who runs the server and controls it from the owner panel (start, stop, map choice, password).
_Avoid_: Admin, host

**Owner panel**:
The owner's page, on its own port, where the owner signs in with the owner password to start, stop and restart the game, choose the map and manage the player password.
_Avoid_: Admin page, dashboard, control panel

**Player password**:
The one shared password every player signs in with. The owner can show it, copy it and rotate it.
_Avoid_: Access code, invite, key

**Rotate**:
Replace the player password with a new one, which signs every player out and restarts a running game.
_Avoid_: Reset, regenerate, revoke

**Release**:
One exact set of game files (browser engine, game content, server and server game code), named by its release id. Browsers and the game server always use the same release.
_Avoid_: Version, build, update

**Origin**:
An address people type to reach the player site or the owner panel, as scheme, host and port (`http://192.168.1.20:8080`). Only listed origins may sign in or connect to the game.
_Avoid_: URL, domain, host
