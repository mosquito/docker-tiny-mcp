---
name: sandbox
description: Use Docker MCP for sandbox work. Share files between containers and sessions with named volumes, give the user a file through a link, and combine calls in one program.
---

# Sandbox

Use Docker MCP for all sandbox work.

## Select a work volume and images

1. Start each session with `volumes({})`. Read all names and descriptions.
   If the result has `nextCursor`, pass it as `cursor` to read the next page.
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

## Run a long command

`exec` waits for the command and permits at most 600 seconds. A `code_mode`
program also has a time limit. For a build, a test run or other long work, use
`run`. It starts a new container for one command and returns a task at once.
Docker runs the command, so the task continues when your call ended.

`run` takes the arguments of `create` and a required `command`. Mount the work
volume and write the artifacts to it, because the file system of the container
is not shared. Set `seconds` to stop the container after that time. Without
`seconds`, the command has no time limit.

```json
{"image":"BUILD_IMAGE","command":["make","test"],"volumes":["report-work:/work:rw"],"workdir":"/work","seconds":3600}
```

The status message of the returned task names the container and its ID. Keep
the task ID and the container name.

Read the result through the task. If your client has no task support, call
`mcp_task_get`. It waits up to `wait` seconds and tells you when the task is
still working:

```json
{"task_id":"TASK_ID","wait":60}
```

The result gives `container`, `id`, `exit_code` and `timed_out`. It holds no
output. A command that failed is a result with its exit code, not an error.
`timed_out` is true when the server stopped the container at `seconds`.

Read the output with `logs` and the container name. This also works while the
task is working. The newest line is first. Use `contains` to keep only the
lines you need. If the result has `nextCursor`, pass it as `cursor` with the
same arguments to read older lines:

```json
{"container":"CONTAINER_NAME","stream":"stderr","contains":"error"}
```

Each line starts with its time. To read only what is new, pass the time of the
newest line as `since`. To read the output from its start, set `reverse` to
false:

```json
{"container":"CONTAINER_NAME","since":"TIME_OF_NEWEST_LINE","reverse":false}
```

To stop the work, cancel the task: use the task support of your client or
`mcp_task_cancel` with the task ID. The server then stops the container.

In a `code_mode` program, `run` returns a `Job`. Its `id` is the task ID. A
wait uses the time of the program, and a program that ends or reaches its time
limit leaves the container running. So start the work in one program and
return `job.id`. Give the container a `name`, so you can read its logs before
the result:

```python
import tools

job = await tools.run(image="BUILD_IMAGE", name="build-RUN_ID", command=["make", "test"])
job.id
```

In a later program, make the `Job` again from the task ID and wait. If the
program reaches its time limit, run it again:

```python
import tools
from tasks import Job

job = Job(id="TASK_ID")
result = await job.wait()
output = await tools.logs(container=result["container"], contains="error")
{"exit_code": result["exit_code"], "errors": await output.next()}
```

In a program, a tool that returns pages gives a cursor. `await output.next()`
reads one page, newest line first, and returns `None` after the last page.

`await job.cancel()` cancels the task, and the server stops the container.

The container stays after the task ends or is cancelled, so its output is
still readable. Remove it by ID when you have what you need. Keep the named
volume.

## Take a file from the user

If the server offers `upload_start`, use it to bring a file from your
environment into a named volume. Do not pass a large or binary file through
`write` or through the text of a program.

Call `upload_start` with the volume name, the path from the volume root, the
size in bytes and, if you can, the SHA-256 digest:

```json
{"volume":"report-work","path":"input/photo.jpg","size_bytes":678073}
```

Send the bytes of the file as the body of one `POST` request to the returned
`url`, with the returned `headers`, from the environment that has the file.
The returned `hint` is this command with the link; replace `FILE` in it:

```bash
curl --fail --data-binary @photo.jpg -H 'Content-Type: application/octet-stream' "$URL"
```

Status 200 with `"state":"ready"` means that the file is in the volume. The
file replaces a file that is at the path. The link works for 15 minutes and
accepts one request. If the request fails or gives no response, call
`upload_status` with `upload_id`, then call `upload_start` again.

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

volumes = await tools.volumes()
containers = await tools.containers(all=True)
volumes, containers = await asyncio.gather(volumes.fetch_all(), containers.fetch_all())
{
    "unused": [row["name"] for row in volumes if not row["used_by"]],
    "stopped": [row["name"] for row in containers if row["state"] != "running"],
}
```

`fetch_all()` reads all pages and returns one list. Use it for short lists.
For a long log, read one page at a time with `next()` and keep only what you
need.

A tool that asks for confirmation also asks inside a program. The program
continues after the user answers. A refusal stops only that call, so check each
result before the next step. A timeout or an error does not undo the changes
that the program already made, so check the state before you retry.
