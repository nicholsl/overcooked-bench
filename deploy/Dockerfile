FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive

# Headless Unity / Xvfb / Mesa software OpenGL + minimal runtime deps for Overcooked! 2 Linux x86_64
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    xvfb \
    xauth \
    libgl1 \
    libgl1-mesa-dri \
    libglx-mesa0 \
    libglu1-mesa \
    libxcursor1 \
    libxrandr2 \
    libxi6 \
    libxinerama1 \
    libxss1 \
    libasound2 \
    libpulse0 \
    libgtk-3-0 \
    libstdc++6 \
    libgcc-s1 \
    zlib1g \
    && rm -rf /var/lib/apt/lists/*

# Software rendering defaults (automatically bypassed if host GPU is passed through)
ENV DISPLAY=:99 \
    LIBGL_ALWAYS_SOFTWARE=1 \
    GALLIUM_DRIVER=llvmpipe \
    MESA_GL_VERSION_OVERRIDE=4.5 \
    SDL_AUDIODRIVER=dummy \
    OVERCOOKED_BRIDGE_HOST=+ \
    OVERCOOKED_BRIDGE_PORT=17420

COPY worker_entrypoint.sh /usr/local/bin/worker_entrypoint.sh
RUN chmod +x /usr/local/bin/worker_entrypoint.sh

EXPOSE 17420

HEALTHCHECK --interval=15s --timeout=5s --start-period=45s --retries=4 \
    CMD curl -sf http://127.0.0.1:${OVERCOOKED_BRIDGE_PORT}/health || exit 1

ENTRYPOINT ["/usr/local/bin/worker_entrypoint.sh"]
