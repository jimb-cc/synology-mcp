# Image for running the MCP server on the NAS with the container-services tools.
# Build from the repository root:  docker build -f deploy/nas/Dockerfile .

# Docker CLI 27 still negotiates down to the older API that Synology's Docker
# daemon (24.x on DSM 7.2) speaks. Check the daemon's API version before bumping.
FROM docker:27-cli AS dockercli

FROM python:3.12-slim
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=dockercli /usr/local/libexec/docker/cli-plugins /usr/local/libexec/docker/cli-plugins

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY synology_mcp ./synology_mcp
RUN pip install --no-cache-dir .

ENV MCP_TRANSPORT=http \
    MCP_HOST=0.0.0.0 \
    MCP_PORT=8080 \
    MCP_TOOL_MODULES=container_services \
    PYTHONUNBUFFERED=1
EXPOSE 8080
CMD ["python", "-m", "synology_mcp"]
