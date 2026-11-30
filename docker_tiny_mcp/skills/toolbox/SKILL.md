---
name: toolbox
description: Solve a task with a reusable command-line tool in Docker. Find an existing tool, or build, document, and save one for future sessions.
---

# Give the next session a tool

Use this skill when the available tools cannot do a user task directly and the
same operation will be useful again. Define the command by the result the
user needs. For example, a conversion command can take one input file and an
output path. Use the tool to produce the requested result in this session.

## Look for the capability first

Follow `skill://sandbox/SKILL.md` to select a work volume and list
`localhost/*` images. Read the descriptions and tags. Search for the operation
and its inputs as well as the name of a package that could do it.
To inspect a candidate, use `create` with its full tag, `pull: "never"` and
`start: false`. Use the returned container ID with `read` to open
`/AGENTS.md`. Follow the guide's command, mount paths, and runtime settings.
If the tool meets the need, create a work container with those settings, run
the CLI with `exec`, and return its output. Remove the inspection container.

## Build the missing capability

1. Select a base image with the dependencies you can reuse. Create a
   temporary container with a named work volume. Use a command supported by
   the image that keeps the container running while you install and test.
2. Install the CLI and its dependencies in the container filesystem, outside
   mounted paths. Give the command a stable name, a help command, and a clear
   exit status. Accept the input and output paths as arguments. Write reusable
   inputs and results to the work volume.
3. Run the command on the user's input. Check its exit status and the actual
   output. For example, open a generated image or read a converted file.
4. Write `/AGENTS.md` in the container root. Give the next agent one complete
   example from container creation to output retrieval. Include the command,
   expected result, required mounts, runtime settings, and cleanup. Record the
   base image, installed packages, and steps to rebuild the tool. Document
   observed limits and the conditions that cause them.
5. Keep private inputs, credentials, and session state out of the saved
   filesystem and image configuration. Use a clean build container if the
   work container contains private data. Stop the build container and call
   `commit` with a new version tag and a description of what the tool does.
   Include terms that another agent would use to find it. For example, pass
   `image: "converter:v1"` to save `localhost/converter:v1`.

## Test reuse and publish the name

Create a fresh container from the saved version with `pull: "never"`. Follow
only its `/AGENTS.md` and run the example on a known input. Use a new output
path and read the result. This catches a CLI or a dependency left on a volume
or in the original process. Fix the build or guide if the check fails.

When a stable name is needed, call
`tag({"image":"converter:v1","target":"converter:latest"})` after this check.
Use `overwrite: true` when the task calls for moving an existing tag. Both
names refer to the same image ID. To retire an alias, call
`untag({"image":"converter:latest"})`. Keep a version tag for later use.

Remove the temporary containers you created. Give the user the requested
result and tell the next session the full image tag, the CLI command, and
the volume and path of any saved output.
