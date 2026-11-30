---
name: sandbox
description: Use Docker MCP for sandbox work. Share files between containers and sessions with named volumes.
---

# Sandbox

Use Docker MCP for all sandbox work.

## Select a work volume and images

1. Start each session with `volumes({})` to list all volumes. Read their names
   and descriptions. Reuse the volume for the same work when you find it.
2. Use one named volume for the work. Keep inputs and outputs there so that
   other containers and later sessions can use them. If you need a new
   volume, call `create_volume`. In `description`, state the purpose of the
   volume and which files it will hold.
3. Call `images` with `reference` set to `localhost/*` before you select an
   image. Check the descriptions for prepared tools. Read `/AGENTS.md` in the
   container if the image provides it.

## Share files between containers

Several containers on the same Docker daemon can mount the same named volume
at the same time. Each container can use a different image. They see the same
files under the mount path.

In each `create` call, use the same volume name in `volumes`. Mount it at
`/work` and set `workdir` to `/work` so that the paths stay the same in
each container. Use `:rw` for a container that writes files. Use `:ro`
for a container that only reads these files.

For example, use `report-work` as the volume. If it does not exist, call
`create_volume` with
`{"name": "report-work", "description": "Store CSV inputs and outputs for the monthly sales report"}`.
Replace `WRITER_IMAGE` and `READER_IMAGE` with the image tags you selected.
Create the writer with these arguments.

```json
{
  "image": "WRITER_IMAGE",
  "name": "report-build",
  "volumes": ["report-work:/work:rw"],
  "workdir": "/work"
}
```

Create the reader with these arguments. It can run while the writer runs.

```json
{
  "image": "READER_IMAGE",
  "name": "report-check",
  "volumes": ["report-work:/work:ro"],
  "workdir": "/work"
}
```

Call `write` with
`{"container": "report-build", "path": "/work/result.txt", "content": "ready"}`.
Then call `read` with
`{"container": "report-check", "path": "/work/result.txt"}`.
The reader gets `ready` from the same file. For real work, run the required
tools with `exec` in running containers. Write their outputs under `/work`.

When containers write at the same time, give each writer a separate output
path. Wait for the writer to finish the file before you read it. If a file
is missing, check the volume name and mount path in both containers. If
access fails, use `skill://debug/SKILL.md` to check permissions.

## Keep the files and remove the containers

Stop and remove the temporary containers that you created. Keep the named
volume. Record its name and the paths to the outputs. In a later session,
mount the same volume in a new container to use the files again.
