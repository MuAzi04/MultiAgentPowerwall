# Display server (Rust): connects to the backend's event stream and serves the browser UI on :3000.
FROM rust:1-slim AS build
WORKDIR /src
# Build dependencies first so code changes don't re-download/recompile every crate.
COPY Cargo.toml Cargo.lock* ./
RUN mkdir src && echo "fn main() {}" > src/main.rs && cargo build --release && rm -rf src
COPY src ./src
RUN touch src/main.rs && cargo build --release

FROM debian:bookworm-slim
WORKDIR /app
COPY --from=build /src/target/release/PowerWallApp /usr/local/bin/powerwall-display
# Static files are served from ./static relative to the working directory.
COPY static ./static
ENV BIND_ADDR=0.0.0.0:3000
EXPOSE 3000
ENTRYPOINT ["powerwall-display"]
CMD ["ws://backend:8765/ws"]
