# base stage
FROM container-registry.dev.futurefab.cn/kca-medlinkai/ubuntu:69cecf4-20260920 AS base
USER root
SHELL ["/bin/bash", "-c"]

ARG NEED_MIRROR=0

WORKDIR /ragflow

# copy models downloaded via download_deps.py
RUN mkdir -p /ragflow/rag/res/deepdoc /root/.ragflow
RUN --mount=type=bind,from=container-registry.dev.futurefab.cn/kca-medlinkai/ragflow-deps:e69762c-20260920,source=/huggingface.co,target=/huggingface.co \
    tar --exclude='.*' -cf - \
        /huggingface.co/InfiniFlow/text_concat_xgb_v1.0 \
        /huggingface.co/InfiniFlow/deepdoc \
        | tar -xf - --strip-components=3 -C /ragflow/rag/res/deepdoc

# https://github.com/chrismattmann/tika-python
# This is the only way to run python-tika without internet access. Without this set, the default is to check the tika version and pull latest every time from Apache.
RUN --mount=type=bind,from=container-registry.dev.futurefab.cn/kca-medlinkai/ragflow-deps:e69762c-20260920,source=/,target=/deps \
    cp -r /deps/nltk_data /root/ && \
    TIKA_JAR="$(find /deps -maxdepth 1 -name 'tika-server-standard-*.jar' | sort | tail -n 1)" && \
    TIKA_MD5="${TIKA_JAR}.md5" && \
    test -n "$TIKA_JAR" && test -f "$TIKA_MD5" && \
    cp "$TIKA_JAR" /ragflow/tika-server-standard.jar && \
    cp "$TIKA_MD5" /ragflow/tika-server-standard.jar.md5 && \
    cp /deps/cl100k_base.tiktoken /ragflow/9b5ad71b2ce5302211f9c61530b329a4922fc6a4

ENV TIKA_SERVER_JAR="file:///ragflow/tika-server-standard.jar"
ENV DEBIAN_FRONTEND=noninteractive

# Setup apt
# Python package and implicit dependencies:
# opencv-python: libglib2.0-0 libglx-mesa0 libgl1
# python-pptx:   default-jdk                              tika-server-standard.jar
# selenium:      libatk-bridge2.0-0                       chrome-linux64-121-0-6167-85
# Building C extensions: libpython3-dev libgtk-4-1 libnss3 xdg-utils libgbm-dev
RUN --mount=type=cache,id=ragflow_apt,target=/var/cache/apt,sharing=locked \
    if [ "$NEED_MIRROR" == "1" ]; then \
        sed -i 's|http://archive.ubuntu.com/ubuntu|http://mirrors.tuna.tsinghua.edu.cn/ubuntu|g' /etc/apt/sources.list.d/ubuntu.sources; \
        sed -i 's|http://security.ubuntu.com/ubuntu|http://mirrors.tuna.tsinghua.edu.cn/ubuntu|g' /etc/apt/sources.list.d/ubuntu.sources; \
    fi; \
    apt update && \
    apt --no-install-recommends install -y ca-certificates; \
    if [ "$NEED_MIRROR" == "1" ]; then \
        sed -i 's|http://mirrors.tuna.tsinghua.edu.cn/ubuntu|https://mirrors.tuna.tsinghua.edu.cn/ubuntu|g' /etc/apt/sources.list.d/ubuntu.sources; \
    fi; \
    rm -f /etc/apt/apt.conf.d/docker-clean && \
    echo 'Binary::apt::APT::Keep-Downloaded-Packages "true";' > /etc/apt/apt.conf.d/keep-cache && \
    chmod 1777 /tmp && \
    apt update && \
    apt install -y build-essential libglib2.0-0 libglx-mesa0 libgl1 && \
    apt install -y pkg-config libicu-dev libgdiplus && \
    apt install -y default-jdk && \
    apt install -y libatk-bridge2.0-0 && \
    apt install -y libpython3-dev libgtk-4-1 libnss3 xdg-utils libgbm-dev && \
    apt install -y libjemalloc-dev && \
    apt install -y gnupg unzip curl wget git vim less && \
    apt install -y ghostscript && \
    apt install -y pandoc && \
    apt install -y texlive && \
    apt install -y fonts-freefont-ttf fonts-noto-cjk && \
    apt install -y postgresql-client

# resource 改为私服预烘快照离线解包（预烘件3；commit 与 sha256 见 deploy/deps-manifest.sha256）
RUN --mount=type=bind,from=container-registry.dev.futurefab.cn/kca-medlinkai/ragflow-deps:a79928c-20260923,source=/deps-extra,target=/depsx \
    echo "fef749ed41770642f8ee9993e57dd40d8f7bf61dafdcaf826f4e483b51ae36d2  /depsx/resource/resource-snapshot.tar.gz" | sha256sum -c - && \
    mkdir -p /usr/share/infinity/resource /tmp/resource && \
    tar -xzf /depsx/resource/resource-snapshot.tar.gz -C /tmp/resource && \
    git -C /tmp/resource rev-parse HEAD > /usr/share/infinity/resource/.baked-commit && \
    (cd /tmp/resource && tar -cf - --exclude=.git .) | tar -xf - -C /usr/share/infinity/resource && \
    rm -rf /tmp/resource

# nginx 改为私服预烘件离线安装（预烘件1；sha256 见 deploy/deps-manifest.sha256；依赖缺口由国内 apt 源补齐）
ARG NGINX_VERSION=1.29.5-1~noble
RUN --mount=type=bind,from=container-registry.dev.futurefab.cn/kca-medlinkai/ragflow-deps:a79928c-20260923,source=/deps-extra,target=/depsx \
    echo "048c9170c5ac529c8d0e0b65944c233569a5c4de2e08434cb9eb9f06e7a9c4d4  /depsx/nginx/nginx_1.29.5-1~noble_amd64.deb" | sha256sum -c - && \
    dpkg -i /depsx/nginx/nginx_1.29.5-1~noble_amd64.deb && \
    apt -o Acquire::Retries=5 -f install -y && \
    apt-mark hold nginx

# Install uv
RUN --mount=type=bind,from=container-registry.dev.futurefab.cn/kca-medlinkai/ragflow-deps:e69762c-20260920,source=/,target=/deps \
    if [ "$NEED_MIRROR" == "1" ]; then \
        mkdir -p /etc/uv && \
        echo 'python-install-mirror = "https://registry.npmmirror.com/-/binary/python-build-standalone/"' > /etc/uv/uv.toml && \
        echo '[[index]]' >> /etc/uv/uv.toml && \
        echo 'url = "https://mirrors.aliyun.com/pypi/simple"' >> /etc/uv/uv.toml && \
        echo 'default = true' >> /etc/uv/uv.toml; \
    fi; \
    arch="$(uname -m)"; \
    if [ "$arch" = "x86_64" ]; then uv_arch="x86_64"; else uv_arch="aarch64"; fi; \
    tar xzf "/deps/uv-${uv_arch}-unknown-linux-gnu.tar.gz" \
    && cp "uv-${uv_arch}-unknown-linux-gnu/"* /usr/local/bin/ \
    && rm -rf "uv-${uv_arch}-unknown-linux-gnu" \
    && uv python install 3.12

ENV PYTHONDONTWRITEBYTECODE=1 DOTNET_SYSTEM_GLOBALIZATION_INVARIANT=1 \
    UV_HTTP_TIMEOUT=200 \
    UV_HTTP_RETRIES=3
ENV PATH=/root/.local/bin:$PATH

# nodejs 20 from npmmirror binary mirror (nodesource is overseas-only; reachability verified 2026-09-22)
RUN curl -fsSL https://registry.npmmirror.com/-/binary/node/v20.19.0/node-v20.19.0-linux-x64.tar.xz -o /tmp/node.tar.xz && \
    tar -xJf /tmp/node.tar.xz -C /usr/local --strip-components=1 && \
    rm -f /tmp/node.tar.xz && \
    node --version && npm --version

# 微软 ODBC 驱动改为私服预烘件离线安装（预烘件2；仅 x86_64，钉 msodbcsql17=17.11.1.1-1；sha256 见 deploy/deps-manifest.sha256）
# unixodbc-dev 仍走国内 ubuntu 源；arm64 构建需另行预烘 msodbcsql18（当前发布仅 x86_64）
RUN --mount=type=bind,from=container-registry.dev.futurefab.cn/kca-medlinkai/ragflow-deps:a79928c-20260923,source=/deps-extra,target=/depsx \
    { [ "$(uname -m)" = "x86_64" ] || { echo "预烘 msodbcsql17 仅支持 x86_64"; exit 1; }; } && \
    echo "11cbdc0bc3f67eb9c1932f98dd1eab19d487efa772a53c3b2e73c192147da5c0  /depsx/mssql/msodbcsql17_17.11.1.1-1_amd64.deb" | sha256sum -c - && \
    apt -o Acquire::Retries=5 install -y unixodbc-dev && \
    ACCEPT_EULA=Y dpkg -i /depsx/mssql/msodbcsql17_17.11.1.1-1_amd64.deb && \
    apt -o Acquire::Retries=5 -f install -y || \
    { echo "Failed to install ODBC driver"; exit 1; }



# Add dependencies of selenium
RUN --mount=type=bind,from=container-registry.dev.futurefab.cn/kca-medlinkai/ragflow-deps:e69762c-20260920,source=/chrome-linux64-121-0-6167-85,target=/chrome-linux64.zip \
    unzip /chrome-linux64.zip && \
    mv chrome-linux64 /opt/chrome && \
    ln -s /opt/chrome/chrome /usr/local/bin/
RUN --mount=type=bind,from=container-registry.dev.futurefab.cn/kca-medlinkai/ragflow-deps:e69762c-20260920,source=/chromedriver-linux64-121-0-6167-85,target=/chromedriver-linux64.zip \
    unzip -j /chromedriver-linux64.zip chromedriver-linux64/chromedriver && \
    mv chromedriver /usr/local/bin/ && \
    rm -f /usr/bin/google-chrome

RUN --mount=type=bind,from=container-registry.dev.futurefab.cn/kca-medlinkai/ragflow-deps:e69762c-20260920,source=/,target=/deps \
    if [ "$(uname -m)" = "x86_64" ]; then \
        dpkg -i /deps/libssl1.1_1.1.1f-1ubuntu2_amd64.deb; \
    elif [ "$(uname -m)" = "aarch64" ]; then \
        dpkg -i /deps/libssl1.1_1.1.1f-1ubuntu2_arm64.deb; \
    fi


# builder stage
FROM base AS builder
USER root

WORKDIR /ragflow

# install dependencies from uv.lock file
COPY pyproject.toml uv.lock ./

# https://github.com/astral-sh/uv/issues/10462
# uv records index url into uv.lock but doesn't failover among multiple indexes
RUN --mount=type=cache,id=ragflow_uv,target=/root/.cache/uv,sharing=locked \
    if [ "$NEED_MIRROR" == "1" ]; then \
        sed -i 's|pypi.org|mirrors.aliyun.com/pypi|g' uv.lock; \
    else \
        sed -i 's|mirrors.aliyun.com/pypi|pypi.org|g' uv.lock; \
    fi; \
    uv sync --python 3.12 --frozen && \
    # Ensure pip is available in the venv for runtime package installation (fixes #12651)
    .venv/bin/python3 -m ensurepip --upgrade

COPY web web
COPY docs docs
RUN --mount=type=cache,id=ragflow_npm,target=/root/.npm,sharing=locked \
    cd web && npm install --registry=https://registry.npmmirror.com

RUN cd web && NODE_OPTIONS="--max-old-space-size=4096" npm run build

COPY .git /ragflow/.git

RUN version_info=$(git describe --tags --match=v* --first-parent --always); \
    version_info="$version_info"; \
    echo "RAGFlow version: $version_info"; \
    echo $version_info > /ragflow/VERSION

# production stage
FROM base AS production
USER root

WORKDIR /ragflow

# Copy Python environment and packages
ENV VIRTUAL_ENV=/ragflow/.venv
COPY --from=builder ${VIRTUAL_ENV} ${VIRTUAL_ENV}
ENV PATH="${VIRTUAL_ENV}/bin:${PATH}"

ENV PYTHONPATH=/ragflow/

COPY web web
COPY admin admin
COPY api api
COPY conf conf
COPY deepdoc deepdoc
COPY rag rag
COPY graphrag graphrag
COPY agent agent
COPY pyproject.toml uv.lock ./
COPY mcp mcp
COPY common common
COPY memory memory
COPY bin bin

COPY docker/service_conf.yaml.template ./conf/service_conf.yaml.template
COPY docker/entrypoint.sh ./
RUN chmod +x ./entrypoint*.sh

# Copy nginx configuration for frontend serving
COPY docker/nginx/ragflow.conf.golang docker/nginx/ragflow.conf.python docker/nginx/ragflow.conf.hybrid docker/nginx/nginx.conf docker/nginx/proxy.conf /etc/nginx/
RUN mv /etc/nginx/ragflow.conf.golang /etc/nginx/conf.d/ragflow.conf.golang && \
    mv /etc/nginx/ragflow.conf.python /etc/nginx/conf.d/ragflow.conf.python && \
    mv /etc/nginx/ragflow.conf.hybrid /etc/nginx/conf.d/ragflow.conf.hybrid && \
    rm -f /etc/nginx/sites-enabled/default

# Copy compiled web pages
COPY --from=builder /ragflow/web/dist /ragflow/web/dist

COPY --from=builder /ragflow/VERSION /ragflow/VERSION
ENTRYPOINT ["./entrypoint.sh"]