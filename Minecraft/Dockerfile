ARG VERSION="1.19.3"

#============================
#       Builder image
#============================
FROM hub.aiursoft.com/aiursoft/internalimages/anduinos-internal AS minecraft-builder
ARG VERSION
WORKDIR /app

RUN apt-get update && \
    apt-get install -y --no-install-recommends aria2 curl jq unzip && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/*

# aria2 does not retry every TLS failure internally; also bound whole-download retries.
COPY --chmod=755 <<'EOF' /usr/local/bin/download
#!/bin/sh
for attempt in 1 2 3; do
    aria2c --continue=true --max-connection-per-server=8 --split=8 --min-split-size=1M \
        --max-tries=5 --retry-wait=5 --connect-timeout=20 --timeout=60 \
        --lowest-speed-limit=16K --auto-file-renaming=false "$@" && exit 0
    status=$?
    [ "$attempt" -eq 3 ] && exit "$status"
    sleep 5
done
EOF

COPY --chmod=755 <<'EOF' /usr/local/bin/download-verified
#!/bin/sh
set -eu
dir="$1"
out="$2"
expected_sha256="$3"
url="$4"
target="${dir%/}/${out}"
rm -f "$target" "${target}.aria2"
download --dir="$dir" --out="$out" "$url"
printf '%s  %s\n' "$expected_sha256" "$target" | sha256sum -c -
EOF

RUN mkdir -p /app/plugins && \
    mkdir -p /app/world && \
    mkdir -p /app/world/datapacks && \
    mkdir -p /app/world_nether && \
    mkdir -p /app/world_the_end && \
    mkdir -p /app/logs

# Accept the EULA
RUN echo "eula=true" > /app/eula.txt

# Config files
COPY ./bukkit.yml /app/bukkit.yml
COPY ./server.properties /app/server.properties
COPY ./ops.json /app/ops.json

# PaperMC 1.19.3 build 448 (official PaperMC Fill v3 object store)
RUN download-verified /app papermc.jar \
    3007f2c638d5f04ed32b6adaa33053fe3634ccfa74345c83d3ea4982d38db5dc \
    "https://fill-data.papermc.io/v1/objects/3007f2c638d5f04ed32b6adaa33053fe3634ccfa74345c83d3ea4982d38db5dc/paper-1.19.3-448.jar"

# Plugins
# ================
# Geyser-Spigot
RUN download --dir=/app/plugins --out=Geyser-Spigot.jar "https://download.geysermc.org/v2/projects/geyser/versions/latest/builds/latest/downloads/spigot"

# floodgate-spigot
RUN download --dir=/app/plugins --out=floodgate-spigot.jar "https://download.geysermc.org/v2/projects/floodgate/versions/latest/builds/latest/downloads/spigot"

# ViaBackwards
RUN release=$(curl --fail --silent --show-error --location --retry 5 --connect-timeout 20 --max-time 60 https://api.github.com/repos/ViaVersion/ViaBackwards/releases/latest) && \
    viabUrl=$(printf '%s' "$release" | jq -er '(.assets[] | select(.browser_download_url | contains(".jar"))).browser_download_url') && \
    download --dir=/app/plugins --out=ViaBackwards.jar "$viabUrl"

# ViaVersion
RUN release=$(curl --fail --silent --show-error --location --retry 5 --connect-timeout 20 --max-time 60 https://api.github.com/repos/ViaVersion/ViaVersion/releases/latest) && \
    viavUrl=$(printf '%s' "$release" | jq -er '(.assets[] | select(.browser_download_url | contains(".jar"))).browser_download_url') && \
    download --dir=/app/plugins --out=ViaVersion.jar "$viavUrl"

# Dynmap 3.6-899 for Spigot/Paper (official dynmap.us release)
RUN download-verified /app/plugins Dynmap.jar \
    b8c352f52ac551096c6015f010840787957b5e7371d6c057fe08f67d9aea2735 \
    "https://dynmap.us/releases/Dynmap-3.6-spigot.jar"

# NoEndermanGrief2 1.14_1.0.9 (official CurseForge/Bukkit CDN, project 344926 file 5509574)
RUN download-verified /app/plugins NoEndermanGrief.jar \
    1d72e362e9e16396806c376b7f5bc3a8ec4713c7eb27ffb6f085ff2ed6c56ba1 \
    "https://mediafilez.forgecdn.net/files/5509/574/NoEndermanGrief-1.14_1.0.9.jar"

# NoBoom 1.2 (Spiget resource 73776, pinned by exact SHA-256)
RUN download-verified /app/plugins NoBoom.jar \
    e6060622a48cdf7a0db4c9771b38acf940ac86879e026059363419ab87160f14 \
    "https://api.spiget.org/v2/resources/73776/download"

# Datapacks
# ================
RUN mkdir /datapacks
RUN touch /datapacks/README.md

# DungeonNowLoading 18.2% for 1.19.3 (official CurseForge CDN, project 638535 file 4485581; extract datapack files only)
RUN download-verified /tmp dnl.zip \
    b834a6f83aebedfdea1137bf8807e7b8e694d14174091c821a2c16fef9320d81 \
    "https://mediafilez.forgecdn.net/files/4485/581/dungeonnowloading-18.2-1.19.3.jar" && \
    unzip /tmp/dnl.zip pack.mcmeta pack.png 'data/*' -d /datapacks/dungeon-now-loading && \
    rm -f /tmp/dnl.zip

# BlazeandCave's Advancements Pack
RUN download --dir=/tmp --out=bap.zip "https://mediafilez.forgecdn.net/files/4366/827/BlazeandCave%27s Advancements Pack 1.15.3.zip"
RUN unzip /tmp/bap.zip -d /datapacks/BlazeandCavesAdvancementsPack

# Keepin
#RUN wget -O /tmp/kpin.zip "https://www.planetminecraft.com/data-pack/keepin-keep-inventory-but-lose-all-xp-upon-death/download/file/15192932/"
#RUN unzip /tmp/kpin.zip -d /datapacks/kpin

# Incendium
RUN download --dir=/tmp --out=inc.zip "https://www.stardustlabs.net/s/Incendium_1193_v516.zip"
RUN unzip /tmp/inc.zip -d /datapacks/incendium

# Nullscape
RUN download --dir=/tmp --out=nsp.zip "https://www.stardustlabs.net/s/Nullscape_1193_v122.zip"
RUN unzip /tmp/nsp.zip -d /datapacks/nullscape

# Terralith
RUN download --dir=/tmp --out=tra.zip "https://www.stardustlabs.net/s/Terralith_1193_v2312.zip"
RUN unzip /tmp/tra.zip -d /datapacks/terralith

# Structory_1193_v131a
RUN download --dir=/tmp --out=sty.zip "https://www.stardustlabs.net/s/Structory_1193_v131a.zip"
RUN unzip /tmp/sty.zip -d /datapacks/structory

# Ships out of the ocean
#RUN wget -O /tmp/soo.zip -L "https://www.planetminecraft.com/data-pack/ships-out-on-the-oceans/download/file/13598682/"
#RUN unzip /tmp/soo.zip -d /datapacks/soo

# Tree capitator
#RUN wget -O /tmp/tcr.zip -L "https://www.planetminecraft.com/data-pack/treecapitator-datapack-1-13/download/file/16542907/"
#RUN unzip /tmp/tcr.zip -d /datapacks/tcr

#============================
#       Final image
#============================
FROM hub.aiursoft.com/aiursoft/internalimages/anduinos-internal
WORKDIR /app

COPY --from=minecraft-builder /app /app
COPY --from=minecraft-builder /datapacks /datapacks
COPY init-commands.sh /app/init-commands.sh
COPY entrypoint.sh /entrypoint.sh

RUN apt-get update && \
    apt-get install -y --no-install-recommends curl wget jq unzip openjdk-25-jre-headless tmux && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/*

RUN chmod +x /app/init-commands.sh /entrypoint.sh && \
    mkdir -p /var/log/mc && \
    touch /var/log/mc/mc.log

VOLUME /app/world
VOLUME /app/world_nether
VOLUME /app/world_the_end
VOLUME /app/plugins/dynmap
VOLUME /var/log/mc

EXPOSE 25565
EXPOSE 8123

# Run paper once to download the latest version
RUN java -jar /app/papermc.jar --nojline --nogui --version

ENTRYPOINT ["/entrypoint.sh"]
