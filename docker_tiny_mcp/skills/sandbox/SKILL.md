---
name: sandbox
description: Use Docker MCP for sandbox work. Share files between containers and sessions with named volumes, give the user a file through a link, and combine calls in one program.
---

# Sandbox

Use Docker MCP for all sandbox work.

## Select a work volume and images

1. Start each session with `volumes({})`. Read all names and descriptions.
   Reuse a volume when its purpose matches this work. Check `used_by` before
   writing to it. Other containers can still be using its files.
2. If you need a new volume, call `create_volume`. Give it a name for this
   project and a description that states its purpose and expected files.
   For example, use "Store source CSV files and monthly sales reports for
   the finance team". If the name belongs to different work, choose another.
3. Call `images` with `reference: "localhost/*"`. Select a tag that starts
   with `localhost/` and read the image description. For a prepared image,
   read `/AGENTS.md` from a container before running its tool. You can create
   it with `start: false` to read the guide first. For a missing capability
   that will be useful again, follow `skill://toolbox/SKILL.md`.

## Share files between containers

Several containers on the same Docker daemon can mount one named volume at
the same time, even when they use different images. Use the mount path in
each tool's guide. If you control both tools, use `/work` in both. A file
written to `/out/report.csv` by a producer that mounts the volume at `/out`
is visible as `/work/report.csv` to a reader that mounts it at `/work`.

For example, two selected images that support `sleep infinity` can use the
following `create` calls. Replace the image tags and volume name with the ones
you selected. Docker assigns a container name to each call.

```json
{"image":"WRITER_IMAGE","command":["sleep","infinity"],"volumes":["report-work:/work:rw"],"workdir":"/work"}
```

```json
{"image":"READER_IMAGE","command":["sleep","infinity"],"volumes":["report-work:/work:ro"],"workdir":"/work"}
```

Keep the returned container IDs. Before `exec`, check that `create.state` is
`running`. If the command exited, check its logs and select a startup command
supported by that image. Write inputs and outputs on the volume. Use a fresh
output path for each run unless the user wants to replace a file.

For example, call `write` on the writer ID with a fresh path such as
`/work/report-RUN_ID.csv` and content `month,total\nJune,42\n`. Replace
`RUN_ID` with an identifier for this run. Call `read` on the reader ID with
the same path to get the CSV. Give concurrent writers separate output paths
and wait for each writer to finish its file before reading it.

Stop running temporary containers and remove the containers you created by
ID. Keep the named volume. Record its name and the output paths so a later
session can mount it and use the files again.

## Give the user a file

If the server offers `share`, use it to give the user an artifact such as a
report, an image or a web page. The file must be in a named volume. A file
that exists only in the file system of a container cannot be shared, so write
the result to the work volume first.

Call `share` with the volume name and the path from the volume root, not the
path inside a container. For a volume mounted at `/work`, the file
`/work/report-RUN_ID.html` has the path `report-RUN_ID.html`:

```json
{"volume":"report-work","path":"report-RUN_ID.html"}
```

Give the returned `url` to the user. The link needs no authentication, so
share only what the user may show to others. It works for one hour by default.
Set `ttl_seconds` up to 86400 for a longer time. The link sends the current
content of the file, so do not replace a file that the user still reads.
Removing the volume removes its links.

## Combine calls in one program

If the server offers `code_mode`, use it when you need several calls or only a
part of a large result. One program can list, filter and read in one request.
Read `code-mode://guide` first, or run `import sandbox; sandbox.guide()` in
`code_mode`. Here `sandbox` is the catalogue module of the program, not this
skill.

For example, this program finds the unused volumes and the stopped containers:

```python
import asyncio
import tools

volumes, containers = await asyncio.gather(tools.volumes(), tools.containers(all=True))
{
    "unused": [row["name"] for row in volumes["volumes"] if not row["used_by"]],
    "stopped": [row["name"] for row in containers["containers"] if row["state"] != "running"],
}
```

A tool that asks for confirmation also asks inside a program. The program
continues after the user answers. A refusal stops only that call, so check each
result before the next step. A timeout or an error does not undo the changes
that the program already made, so check the state before you retry.
