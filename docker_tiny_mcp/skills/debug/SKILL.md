---
name: debug
description: Use Docker MCP to reproduce a container failure, test its cause, and verify a fix.
---

# Debug with Docker MCP

Identify the action that fails and the result that should follow. Use that
result as the success criterion. Collect evidence before a restart or change.

## Find the failure

1. Call `containers` with `all: true`. Use `name` to narrow the list when
   you know the name. Select the target by its exact name or ID.
2. Read `docker://containers/{name}`. Use `mcp_resources_read` if the client
   uses resource tools. Record the state, health, exit code, and restart count.
3. Call `logs` with the target and `lines: 50`. Save its `cursor` if one is
   present. If the failure involves a stop or restart, call `events` for the
   same container ID. A replacement container can have the same name and a
   different ID. If the result omits the failure, increase `seconds` or `limit`. Match the event time to the log entries.

## Test the likely cause

Use a check that can give a different result for each likely cause.

- **The container stops.** Compare `command` and `error` with the last log
  lines. Use `read` with an absolute path to inspect a known entrypoint,
  configuration file, or log file in a stopped container. For exit code 137,
  look for an `oom` event. If the failure is reproducible on a running
  container, use `stats` during the failing action to compare memory use with
  its limit.
- **A connection fails.** Use `exec` on the receiving container with
  `["ss", "-lnt"]` to check the address and port. A missing listener points
  to service startup. A listener on loopback accepts connections only from
  inside that container. If the listener is correct, compare the containers'
  `networks` and use `["getent", "hosts", "<service>"]` in the caller.
  For a request from outside Docker, check the host address and port in a
  binding such as `127.0.0.1:8080->80/tcp`. A bare `80/tcp` has no host binding.
  Repeat the failing request from the same caller to distinguish a connection
  failure from an application error.
- **A file is missing or access is denied.** Compare the failing path with
  the destinations in `mounts`. Use `volumes` to check which containers use
  the selected volume. In a running container, use `exec` as the application
  user. Compare the output of `["id"]` with the owner and permissions from
  `["ls", "-ld", "<path>"]`. For a missing file, inspect the parent directory.
  For a write failure, check the mount options for the path in
  `/proc/self/mountinfo`. A read-only mount rejects writes even if the file
  permissions allow them.

Check `exit_code` and `stderr` for each `exec` call. If a diagnostic command
is missing, use another available check or report which observation is missing.

## Verify the result

Apply one change at a time within the user's request. If you need a temporary
container to reproduce the failure, follow `skill://sandbox/SKILL.md`.
Mount original inputs read-only. If the reproduction changes data, use a
separate work volume and copy only the required inputs. For a running database,
use a consistent export from the database.

Repeat the original check with the same inputs. Use `wait` with
`state: "healthy"` and a time limit when the container has a health check.
If you have a log cursor, pass it as `since` to check for new errors. If the
result is truncated, increase `lines` to cover the check.

Report the failing observation, the evidence for the cause, and the result of
the repeated check. Mark any cause that still needs evidence as unconfirmed.
