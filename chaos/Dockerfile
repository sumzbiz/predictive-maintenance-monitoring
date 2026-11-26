# PMIMS chaos runner: the chaos tooling (stdlib Python) + the Docker CLI it drives.
# Long runs (`make data-gen`) execute in this container on the Docker engine, so they keep
# going when the terminal or the developer's session closes.
FROM docker:29-cli

# Alpine's python3 package tracks the distro release; pinning its exact revision would break
# the build at every Alpine update, and this is a local tool image.
# hadolint ignore=DL3018
RUN apk add --no-cache python3

WORKDIR /work
ENTRYPOINT ["python3", "-u"]
CMD ["chaos/generate_dataset.py", "--help"]
