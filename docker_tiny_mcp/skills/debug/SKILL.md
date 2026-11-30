---
name: debug
description: Diagnose container failures, restarts, network connections, and volume permissions with Docker MCP.
---

# Debug containers

Collect evidence before you change the container.

1. Read `docker://info` to identify the Docker daemon. Call `containers` with `all` set to `true` to find running and stopped containers.
2. Read `docker://containers/{name}` for the target. Check its state, exit code, health, restart count, and error.
3. Call `logs` for the last 50 lines. Use `stream` or `contains` to find relevant entries. Pass the returned `cursor` as `since` to read new lines.
4. Call `events` with the same container name. Compare the times of start, stop, and failure events with the times in the logs.

## Check the symptom

- **Startup or restart.** Check the command and restart policy. If the command failed to start, check the executable path and permissions. If the logs are empty, use `read` for a known application log file, even if the container is stopped.
- **Health or high resource use.** Use `stats` while the container is running. Compare memory use with its limit before you attribute exit code 137 to memory pressure. Use `wait` with `state` set to `healthy` when a health check is configured. Set a time limit.
- **Network connection.** Compare the published ports with the service port. Check whether the service listens on the container interface or on loopback. For a connection between containers, check their networks and the expected service name. Use `exec` with read-only checks such as `ss -lnt` or `getent hosts NAME` if these commands are available.
- **Volume or permissions.** Compare the mount destination with the path the application uses. Use `volumes` to identify the volume and its users. On a running container, use `id` and `ls -ld PATH` to compare the process user with the directory owner and permissions.
- **Compose service.** Use the `compose` field to identify the project and service. Check each dependency's health and logs before you change the service.

Report the target, the evidence, and the most likely cause. State which evidence is missing. After an approved change, repeat the check that showed the failure.

See [Developing with Docker](https://github.com/SpillwaveSolutions/developing-with-docker-agentic-skill/blob/1b6088196f16257ce6c70db6052c655b1ffb0e2e/skills/developing-with-docker/SKILL.md) for the source workflow.
