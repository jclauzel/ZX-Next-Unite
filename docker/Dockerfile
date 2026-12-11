# ZX Next Unite as a container image: the app's servers with no window (the
# HTTP bridge, the NextSync listener, the MCP server), or the app in a web
# browser. How to run it: docker/README.md.
#
# Build from the repository root:
#   docker build -f docker/Dockerfile -t jclauzel/zx-next-unite .
#
# What the build can see is the allow-list in /.dockerignore.

# --- noVNC's static pages -------------------------------------------------
# Unpacked rather than installed: the Debian package depends on Node.js and
# a second Python with numpy, for a folder of HTML and JavaScript.
FROM python:3.13-slim-trixie AS novnc
WORKDIR /tmp/novnc
RUN apt-get update \
    && apt-get download novnc \
    && dpkg -x novnc_*.deb /novnc

# --- the image ------------------------------------------------------------
# 3.13: the version the release binaries bundle and CI tests.
FROM python:3.13-slim-trixie

# The Qt libraries are test.yml's list; the rest is the browser display.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libegl1 libgl1 libglib2.0-0t64 libdbus-1-3 libxkbcommon0 fontconfig \
        libxcb-icccm4 libxcb-image0 libxcb-keysyms1 libxcb-randr0 \
        libxcb-render-util0 libxcb-shape0 libxcb-xinerama0 libxcb-xkb1 \
        libxkbcommon-x11-0 libxcb-cursor0 \
        fonts-dejavu-core fonts-noto-color-emoji \
        tigervnc-standalone-server tigervnc-tools openbox tini \
    && rm -rf /var/lib/apt/lists/*

# The app's window opens maximised, and has no minimise button: there is no
# taskbar to bring a minimised window back from.
RUN sed -i \
        -e 's#<titleLayout>NLIMC</titleLayout>#<titleLayout>NLMC</titleLayout>#' \
        -e 's#</applications>#<application title="zx-next-unite *" type="normal"><maximized>yes</maximized></application></applications>#' \
        /etc/xdg/openbox/rc.xml \
    && grep -q '<titleLayout>NLMC<' /etc/xdg/openbox/rc.xml \
    && grep -q 'title="zx-next-unite ' /etc/xdg/openbox/rc.xml

COPY --from=novnc /novnc/usr/share/novnc /usr/share/novnc
COPY --from=novnc /novnc/usr/share/doc/novnc /usr/share/doc/novnc
COPY docker/novnc-index.html /usr/share/novnc/index.html

# REQUIREMENTS.txt stays the one list of dependencies, in the form update.py
# gives it for this image (it installs those of a newer release the same way).
# websockify without its dependencies: they serve features unused here.
COPY docker/update.py /usr/local/lib/zxnu-update.py
COPY REQUIREMENTS.txt /tmp/
RUN python /usr/local/lib/zxnu-update.py --requirements /tmp/REQUIREMENTS.txt \
        > /tmp/requirements-image.txt \
    && grep -q '^PySide6_Essentials' /tmp/requirements-image.txt \
    && pip install --no-cache-dir -r /tmp/requirements-image.txt \
    && pip install --no-cache-dir --no-deps 'websockify==0.13.0' \
    && rm /tmp/REQUIREMENTS.txt /tmp/requirements-image.txt

# The plain file layout of the Flatpak: the app runs from its own folder and
# keeps everything it writes under ZX_NEXT_UNITE_HOME.
COPY *.py *.png LICENSE THIRD-PARTY-NOTICES.md /opt/zx-next-unite/
COPY nextsync/LICENSE /opt/zx-next-unite/nextsync/
COPY nextsync/sync/server /opt/zx-next-unite/nextsync/sync/server
COPY docker/entrypoint.sh /usr/local/bin/zxnu-entrypoint
COPY docker/bin/ /usr/local/bin/

# World-writable so that "docker run --user" works with any uid.
RUN chmod 755 /usr/local/bin/zxnu-entrypoint /usr/local/bin/zx-next-unite \
        /usr/local/bin/zx-next-unite-mcp /usr/local/bin/nextsync5 \
    && useradd --uid 1000 --home-dir /data --no-create-home --shell /bin/bash zxnu \
    && mkdir -p /data /sync /tmp/.X11-unix \
    && chmod 1777 /data /sync /tmp/.X11-unix

ENV HOME=/data \
    ZX_NEXT_UNITE_HOME=/data \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    QT_X11_NO_MITSHM=1 \
    SDL_AUDIODRIVER=dummy

USER zxnu
VOLUME /data
# The folder the app is started from is its first NextSync sync root.
WORKDIR /sync

# 80 the HTTP bridge, 2048 NextSync, 6080 the app in a browser.
EXPOSE 80 2048 6080

ENTRYPOINT ["tini", "-g", "--", "zxnu-entrypoint"]

LABEL org.opencontainers.image.title="ZX Next Unite" \
      org.opencontainers.image.description="NextSync HTTP bridge for the ZX Spectrum Next: a proxy to the GetIt, ZXDB and zxArt catalogues and to the files of another Next. The whole ZX Next Unite app is in it too, in a web browser" \
      org.opencontainers.image.source="https://github.com/jclauzel/ZX-Next-Unite" \
      org.opencontainers.image.documentation="https://github.com/jclauzel/ZX-Next-Unite/blob/main/docker/README.md" \
      org.opencontainers.image.licenses="MIT"
