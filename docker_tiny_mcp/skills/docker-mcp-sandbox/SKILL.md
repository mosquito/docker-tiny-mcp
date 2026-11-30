---
name: docker-mcp-sandbox
description: Use Docker MCP for sandbox work. Use prepared images, keep files on named volumes, and remove temporary containers.
---

# Docker MCP sandbox

Use Docker MCP for all sandbox work.

1. Call `images` with `reference` set to `localhost/*` before you select an image. Check the descriptions for tools that earlier sessions installed. Use a prepared image when it has the tools you need. Read `/AGENTS.md` in the container if the image provides it.
2. Call `volumes` before you create a container. Reuse the named volume for the same work. If you need a new volume, use `create_volume` and describe what it holds.
3. Mount the volume in `create`, for example with `work-files:/work`. Set `workdir` to the mount path. Keep work files on the named volume so that you can use them in another session.
4. When the work is complete, stop and remove the temporary containers that you created for the work. Keep the named volumes for the next session.
