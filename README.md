# DSOR — Drakensang Online R225 Server

This repository contains an independent game server and Windows launcher for the <strong>release225_13 (R225)</strong> client and content revision. It is not an official Drakensang Online server.

## Supported game version

- The only supported client profile is <code>release225_13</code> (R225).
- The protocol command table is pinned to <code>docs/command_ids_rel225_13.json</code>. R261 and other client/content revisions are not supported.
- The client executable, <code>static.db4</code>, maps, and navigation files must all come from the same <code>release225_13</code> content revision.
- The server’s default character level cap is <strong>55</strong> (<code>DSO_PLAYER_LEVEL_CAP</code>).

## Required software

| Use                       | Requirements                                                                                                                                           |
| ------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Run the server on Windows | 64-bit Windows and 64-bit Python 3.12 or newer. <code>start.bat</code> uses the <code>py -3-64</code> Python Launcher.                                 |
| Run the server on Linux   | 64-bit Linux, Python 3.12 or newer, and Bash. Prepare the server data files from a compatible client separately.                                       |
| Prepare game files        | A local, complete <code>release225_13</code> client/cache installation. The game client and its content are not included in this repository.           |
| Build the launcher        | Windows x64, Rustup/Cargo (stable), the <code>x86_64-pc-windows-msvc</code> target, and Visual Studio 2022 C++ Build Tools (MSVC x64 and Windows SDK). |
| Run the launcher          | Microsoft Edge WebView2 Runtime on Windows. It is usually present on Windows 10/11; install it separately if it is missing.                            |

The server uses only the Python standard library; no <code>pip install</code> step or third-party Python package is required. The launcher UI is static HTML/CSS/JavaScript, so Node.js/npm is not required.

## Start the server

### Windows

Make sure the required R225 client data is already in the repository’s <code>data/</code> folders (see the table below). From the repository root, run:

```bat
start.bat
```

If <code>.env</code> does not exist, <code>start.bat</code> creates it from <code>.env.example</code> with local defaults. Keep the console window open while the server is running. Press <code>Ctrl+C</code> to stop it.

You can also start the server directly with <code>py -3-64 run.py</code>; this loads variables from <code>.env</code>. To write logs to files, run <code>run.bat --log</code>. It creates separate stdout/stderr logs under <code>data/logs/</code>.

### Linux

Make sure the required R225 client data is already in the repository’s <code>data/</code> folders (see the table below). From the repository root, run:

```bash
bash start.sh
```

<code>start.sh</code> checks for 64-bit Python 3.12+ and required server files, and copies <code>.env.example</code> to <code>.env</code> if needed. UDP port 80 is privileged on Linux and requires the appropriate operating-system permission.

### Required client data

Client files are not included in the Git repository. Supply the assets yourself and place them in the destinations below. All files must come from the same compatible R225 client/content revision:

| Source in the client cache                        | Destination in this repository                                          |
| ------------------------------------------------- | ----------------------------------------------------------------------- |
| <code>export_win32/db/static.db4</code>           | <code>data/db/static.db4</code>                                         |
| Contents of <code>export_win32/maps/</code>       | Contents of <code>data/maps/</code>                                     |
| Contents of <code>export_win32/navigation/</code> | Contents of <code>data/navigation/</code>; preserve subfolders          |
| <code>export_win32/tables/navshapes.bin</code>    | <code>data/navigation/navshapes.bin</code>                              |
| <code>language/</code> folder                     | <code>data/language/</code>                                             |
| Client <code>quests.pbxml</code>                  | <code>data/quests.pbxml</code> and decoded <code>data/quests.xml</code> |

Place the contents of the <code>maps</code> and <code>navigation</code> folders directly in their destinations; preserve navigation subfolders. Do not create an extra nested <code>maps/</code> or <code>navigation/</code> directory. Map files use the <code>.db4</code>, <code>.map</code>, and <code>.col</code> extensions. Do not include backups (<code>.bak</code>, <code>*backup*</code>) or SQLite sidecar files (<code>-wal</code>, <code>-shm</code>).

If <code>data/quests.xml</code> is missing, the server starts with quest definitions disabled and prints a warning. Local game data and databases are listed in <code>.gitignore</code>; do not add them to Git.

## Create an account and grant admin access

Start the server first. Open the DSOR launcher, leave the server address as <code><http://127.0.0.1:8080></code> for a server running on the same computer, select a compatible game client, and create an account with <strong>Create account</strong>. You can also sign in to an existing account.

There is no separate admin invite or activation code. Grant the admin role to an existing game account from the repository root:

```powershell
py -3 manage_admin.py --grant-admin "username"
```

To revoke admin access:

```powershell
py -3 manage_admin.py --revoke-admin "username"
```

These commands open the account database used by the server. The default file is <code>data/db/accounts.sqlite3</code>. If you use a custom <code>DSO_ACCOUNT_REGISTRY</code>, the command reads it from <code>.env</code>. You can specify a path explicitly with <code>--registry "D:\data\accounts.sqlite3"</code>. Account changes may revoke active game sessions; the user should sign in again after an admin role is granted.

By default, the admin panel is accessible only on the machine running the server:

```text
http://127.0.0.1:8081
```

Sign in to the panel with the game account username and password after granting it admin access. Keep the default <code>DSO_ADMIN_HOST=127.0.0.1</code>; do not expose the admin panel to the public internet.

## Game client and launcher builds

### Game client

<code>dro_client64.exe</code> cannot be built from this repository: the game source code is not included, and the official executable is not distributed here. Use an R225 Windows client that you are authorized to use, then select its <code>dro_client64.exe</code> in the launcher.

### DSOR Windows launcher

Launcher sources are in <code>launcher/native/</code> and <code>launcher/ui/</code>. Build the Windows x64 launcher with:

```powershell
cd launcher\native
.\build-release.bat
```

If Cargo or MSVC is missing, this helper script attempts to install them with <code>winget</code>; installation may require administrator approval. If the build tools are already installed, the equivalent direct build commands are:

```powershell
cd launcher\native
rustup target add x86_64-pc-windows-msvc
cargo build --release --locked --target x86_64-pc-windows-msvc
```

The output is:

```text
launcher/native/target/x86_64-pc-windows-msvc/release/DSORLauncher.exe
```

Open the built launcher, enter the server/API address (default <code><http://127.0.0.1:8080></code>), select the client <code>.exe</code>, then create an account or sign in. Launcher UI files are embedded in the executable during the build; rebuild after changing files under <code>launcher/ui/</code>.

## Network ports

Default ports:

| Port | Protocol | Purpose                                                    | Internet access                                                    |
| ---: | -------- | ---------------------------------------------------------- | ------------------------------------------------------------------ |
|   80 | UDP      | Player authentication gateway                              | Required by game clients                                           |
| 2190 | UDP      | Login and map handoff                                      | Required by game clients                                           |
| 2191 | UDP      | In-game chat                                               | Required by game clients                                           |
| 2192 | UDP      | Character selection and default gameplay/map endpoint      | Required by game clients                                           |
| 8080 | TCP      | Account registration/login API and client content endpoint | Required for remote players using the launcher                     |
| 8081 | TCP      | Admin CMS panel                                            | Bound to <code>127.0.0.1</code> by default; do not expose publicly |

To accept remote players, set <code>DSO_HOST=0.0.0.0</code> and <code>DSO_PUBLIC_HOST=<IP address or hostname reachable by players></code> in <code>.env</code>. Forward the required game UDP ports and TCP/8080 to the server through your firewall/NAT. <code>DSO_PUBLIC_HOST</code> is the address advertised to clients, not the interface the server binds to. The admin panel remains bound to loopback by default.

## Map workers and instances

The game simulation uses a 25 Hz gameplay loop per map in each process. The optional <strong>map worker</strong> setting starts a separate operating-system Python process per map; it does not start one process per player or group. This feature is disabled in the default configuration.

Enable it by adding these lines to <code>.env</code>:

```dotenv
DSO_MULTIPROCESS_INSTANCES=1
DSO_MAX_INSTANCE_WORKERS=4
```

The main server continues to expose UDP/2192 and routes players to the worker for their active map. If the worker pool is full or a worker fails to start, that map runs in the main process. By default, <code>pw000_hub</code> is excluded from separate workers. Change the excluded map list with <code>DSO_MAP_WORKER_EXCLUDED_MAPS=map_id1,map_id2</code>. Worker logs are written to <code>data/logs/map-worker-<port>.log</code>. The main server shuts down its worker processes when it exits.

<code>DSO_WINDOWS_TIMER_RESOLUTION_MS=1</code> requests a 1 ms Windows timer period to help maintain the 25 Hz cadence. Set it to <code>0</code> to leave the operating-system timer period unchanged. This setting does not enable map workers; the two options are independent.

## .env settings

<code>.env.example</code> is the base configuration and is copied to <code>.env</code> on the first server startup if needed. Keep <code>.env</code> in the repository root; Git ignores it. Use <code>KEY=value</code> syntax. To enable an example setting, remove the leading <code>#</code> and move any trailing inline comment to its own comment line. Restart the server to apply changes.

### Server and network

| Variable                           | Default                                    | Purpose / usage                                                                                                                 |
| ---------------------------------- | ------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------- |
| <code>DSO_HOST</code>              | <code>127.0.0.1</code>                     | Interface used by UDP services. Keep this for local play; use <code>0.0.0.0</code> to accept remote players.                    |
| <code>DSO_PUBLIC_HOST</code>       | <code>127.0.0.1</code>                     | IP address/hostname advertised to players. Set it to an address reachable by remote clients.                                    |
| <code>DSO_REQUIRE_LOGIN</code>     | <code>1</code>                             | Requires an account session for game connections. Keep enabled on public servers.                                               |
| <code>DSO_ACCOUNT_SERVICE</code>   | <code>1</code>                             | Runs the TCP/8080 account API used by the launcher for registration and login.                                                  |
| <code>DSO_ACCOUNT_HOST</code>      | Derived from <code>DSO_HOST</code>         | Overrides the interface used by the account API.                                                                                |
| <code>DSO_ACCOUNT_PORT</code>      | <code>8080</code>                          | TCP port for the account API. It must match the server URL in the launcher.                                                     |
| <code>DSO_ADMIN_SERVICE</code>     | <code>1</code>                             | Runs the admin CMS service.                                                                                                     |
| <code>DSO_ADMIN_HOST</code>        | <code>127.0.0.1</code>                     | Interface used by the admin panel. The default is for local access.                                                             |
| <code>DSO_ADMIN_PORT</code>        | <code>8081</code>                          | TCP port for the admin CMS.                                                                                                     |
| <code>DSO_DEBUG_VENDOR</code>      | <code>0</code>                             | Shows/hides the test vendor (<code>1</code> on, <code>0</code> off). Keep it off on a public server.                            |
| <code>DSO_PLAYER_LEVEL_CAP</code>  | <code>55</code>                            | Character level cap. The R225 profile is configured for level 55.                                                               |
| <code>DSO_STATIC_DB</code>         | <code>data/db/static.db4</code>            | Path to the static client database.                                                                                             |
| <code>DSO_CLIENT_CACHE_DIR</code>  | Auto-detected                              | Specifies a compatible client cache directory used to resolve map GUIDs.                                                        |
| <code>DSO_PUBLISH_STATIC_DB</code> | <code>1</code>                             | Enables static DB delivery from the account API to the client; set to <code>0</code> to disable it.                             |
| <code>DSO_PUBLISH_MAPS</code>      | <code>1</code>                             | Enables map delivery from the client content endpoint while static DB delivery is enabled; set to <code>0</code> to disable it. |
| <code>DSO_ACCOUNT_REGISTRY</code>  | <code>data/db/accounts.sqlite3</code>      | SQLite file for accounts, password hashes, and admin roles.                                                                     |
| <code>DSO_PLAYER_DATABASE</code>   | <code>data/db/players.sqlite3</code>       | File for character and player game state.                                                                                       |
| <code>DSO_SOCIAL_STATE_FILE</code> | <code>data/state/social-states.json</code> | File for chat/social state.                                                                                                     |


### Workers, simulation, and gameplay tuning

| Variable                                          | Default / example         | Purpose / usage                                                                            |
| ------------------------------------------------- | ------------------------- | ------------------------------------------------------------------------------------------ |
| <code>DSO_MULTIPROCESS_INSTANCES</code>           | <code>0</code>            | Set to <code>1</code> to enable map worker processes.                                      |
| <code>DSO_MAX_INSTANCE_WORKERS</code>             | <code>4</code>            | Maximum number of simultaneous map workers; the supported range in code is 1–32.           |
| <code>DSO_MAP_WORKER_EXCLUDED_MAPS</code>         | <code>pw000_hub</code>    | Comma-separated map IDs that should not use a worker.                                      |
| <code>DSO_WINDOWS_TIMER_RESOLUTION_MS</code>      | <code>1</code>            | Windows timer period; <code>0</code> leaves it unchanged.                                  |
| <code>DSO_MINOR_HEALING_SPHERE_DROP_CHANCE</code> | Example <code>0.15</code> | Drop chance for a minor healing sphere.                                                    |
| <code>DSO_MEMBERSHIP_XP_BUFF</code>               | Example <code>1</code>    | Enables/disables the membership XP bonus.                                                  |
| <code>DSO_SPAWN_AREA_DENSITY_SCALE</code>         | Example <code>0.35</code> | Scales spawn density in regular maps.                                                      |
| <code>DSO_SPAWN_AREA_MAX_TOTAL_MONSTERS</code>    | Example <code>250</code>  | Maximum total monsters in regular map spawn areas.                                         |
| <code>DSO_PW_SPAWN_AREA_DENSITY_SCALE</code>      | Example <code>0.35</code> | Spawn density scale for Parallel World maps.                                               |
| <code>DSO_PW_SPAWN_AREA_MAX_TOTAL_MONSTERS</code> | Example <code>250</code>  | Maximum total monsters for Parallel World maps.                                            |
| <code>DSO_BOSS_BASIC_ATTACK_ROTATION</code>       | Example <code>1</code>    | Adjusts boss attack selection; <code>1</code> keeps special attacks to every third choice. |

### R225 packet channels

| Variable                             | Default / example                                                       | Purpose / usage                                                                                         |
| ------------------------------------ | ----------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| <code>DSO_META_CHANNEL</code>        | Default <code>1</code>; example <code>0</code>                          | Separates reliable result streams onto distinct channels. <code>0</code> puts all results on channel 0. |
| <code>DSO_TRANSACTION_CHANNEL</code> | <code>2</code> when meta channels are enabled; otherwise <code>0</code> | Reliable channel for inventory/currency transactions.                                                   |
| <code>DSO_PROGRESSION_CHANNEL</code> | <code>3</code> when meta channels are enabled; otherwise <code>0</code> | Reliable channel for quest/NPC/progression UI results.                                                  |

### Diagnostics and A/B settings

These options are for debugging; leave them commented out during normal play. Logging options can produce large log files.

| Variable                                          | Purpose / usage                                                                                                                                                                                               |
| ------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| <code>DSO_VITALS_SILENT_MODE</code>               | Selects health/mana update behavior: <code>hit0</code> (default behavior), <code>notags</code>, <code>self</code>, <code>heal</code>, or <code>stats</code>. Use this when investigating client HUD behavior. |
| <code>DSO_VITALS_TRACE</code>                     | Set to <code>1</code> to log vitals traces or <code>0</code> to silence them.                                                                                                                                 |
| <code>DSO_VITALS_SKIP_UNCHANGED</code>            | With <code>1</code>, identical health/mana pairs are not resent; <code>0</code> resends them.                                                                                                                 |
| <code>DSO_HIT_TRACE</code>                        | Logs every Hit command received by the player.                                                                                                                                                                |
| <code>DSO_PLAYER_FEEDBACK_DAMAGE</code>           | Changes damage-number display in heal/mana popups for A/B testing.                                                                                                                                            |
| <code>DSO_NPC_TRACE</code>                        | Logs NPC catalog and proximity resolution.                                                                                                                                                                    |
| <code>DSO_SEND_TRACE</code>                       | Logs outgoing reliable packets with their labels and sizes.                                                                                                                                                   |
| <code>DSO_MAP_ENTRY_STAGGER_MS</code>             | Adds a delay in milliseconds after <code>PlayerReady</code> during map entry.                                                                                                                                 |
| <code>DSO_EQUIPMENT_SKIN_REFRESH</code>           | Changes the ItemInfo sends that refresh equipped item appearances on map entry.                                                                                                                               |
| <code>DSO_TRACE_STATUS_EFFECT_CAUSER_LEVEL</code> | Enables detailed logs for status-effect level corrections.                                                                                                                                                    |
| <code>DSO_INIT_COMMAND_TRACE</code>               | Logs player initialization commands with their indexes.                                                                                                                                                       |
| <code>DSO_INIT_SKIP_COMMANDS</code>               | Filters initialization commands by name, opcode (such as <code>0x0050</code>), or index range (such as <code>#12-40</code>); separate values with commas.                                                     |
| <code>DSO_FOLLOWUP_SKIP_COMMANDS</code>           | Filters snapshot commands sent after <code>PlayerReady</code>.                                                                                                                                                |
| <code>DSO_INIT_SKIP_FOLLOWUPS</code>              | Set to <code>1</code> to skip the entire post-initialization snapshot.                                                                                                                                        |
| <code>DSO_CURRENCY_TRACE</code>                   | Logs the currency wallet snapshot on map entry.                                                                                                                                                               |
| <code>DSO_CURRENCY_SNAPSHOT_NOTIFY</code>         | Set to <code>0</code> to clear the currency snapshot notification flag; for A/B testing.                                                                                                                      |
| <code>DSO_CURRENCY_SNAPSHOT</code>                | Set to <code>0</code> to disable currency snapshot replay on map entry.                                                                                                                                       |
| <code>DSO_CURRENCY_WALLET_SITE</code>             | Selects the wallet snapshot point: <code>init</code>, <code>followup</code>, or <code>off</code>.                                                                                                             |

## Data, privacy, and licensing

The server code is licensed under the <strong>MIT License</strong>; see <code>LICENSE</code>. The copyright notice is <code>Copyright (c) 2024 - 2026 DSO Reconstruction</code>.

This is an independent, unofficial research project. It is not affiliated with, endorsed by, or sponsored by Bigpoint GmbH or the owners of Drakensang Online. “Drakensang Online,” related names, logos, characters, artwork, music, client software, and game content remain the property of their respective rights holders. This repository does not claim ownership of or grant rights to that material.

Client files listed above are not distributed here. Do not commit or redistribute game client files, database dumps, maps, language files, account data, captures, or other third-party material unless you have the necessary rights and permission. Keep local-only assets out of Git. Repository privacy does not grant rights to third-party material.
